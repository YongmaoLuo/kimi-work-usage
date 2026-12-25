#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Kimi Work 本地 token 用量统计（纯本地只读、零第三方依赖、不联网）。

数据口径说明：
- 读取 Kimi Work 本地会话事件日志 wire.jsonl 中的 usage.record 记录。
- usageScope == "turn"：对话循环中的模型调用。
- usageScope == "session"：上下文压缩（compaction）产生的模型调用，单独列出后计入总计。
- token 构成：inputOther（未命中缓存输入）+ output（输出）+ inputCacheRead（缓存读取）+ inputCacheCreation（缓存写入）。
- 本脚本统计的是本地日志记录的模型处理 token 量，不等同于官方账单或订阅额度扣减。

Usage:
  python3 usage_stats.py [--days N] [--today] [--json] [--out report.html] [--home PATH]
"""

import argparse
import calendar
import datetime as dt
import html
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

USAGE_MARK = b'"usage.record"'
DEFAULT_KW_HOME = (
    Path.home()
    / "Library/Application Support/kimi-desktop/daimon-share/daimon/runtime/kimi-code/home"
)
DEFAULT_STATE_FILE = Path.home() / ".cache" / "kimi-work-usage" / "cycle_state.json"
# 首次无轮询状态时的引导锚点（与看板小组件共享状态文件后，后续周期均自动检测更新）
BOOTSTRAP_ANCHOR = "2026-12-25T17:25:00+08:00"

# 官方 API 参考价（人民币元 / 1,000,000 tokens），来源：Kimi 开放平台模型推理价格说明
# input = 缓存未命中输入，cacheRead = 缓存命中输入，cacheCreation = 缓存写入（默认按 5min TTL 档）
PRICE_SOURCE_URL = "https://platform.kimi.com/docs/pricing/chat"
PRICE_AS_OF = "2026-12-22"
MODEL_PRICES_CNY = {
    "kimi-k3.2-flash": {"input": 2.0, "output": 8.0, "cacheRead": 0.04, "cacheCreation": 2.0},
    "kimi-k3.1-pro": {"input": 13.0, "output": 68.0, "cacheRead": 1.3, "cacheCreation": 13.0},
    "kimi-k3.1-pro-highspeed": {"input": 26.0, "output": 136.0, "cacheRead": 1.3, "cacheCreation": 26.0},
    "kimi-k3": {"input": 20.0, "output": 100.0, "cacheRead": 2.0, "cacheCreation": 20.0},
    "kimi-k2.7-code": {"input": 6.5, "output": 27.0, "cacheRead": 1.3, "cacheCreation": 6.5},
    "kimi-k2.7-code-highspeed": {"input": 13.0, "output": 54.0, "cacheRead": 2.6, "cacheCreation": 13.0},
    "kimi-k2.6": {"input": 6.5, "output": 27.0, "cacheRead": 1.1, "cacheCreation": 6.5},
}
# Kimi Work 日志中的内部模型代号 -> 官方定价型号
MODEL_ALIASES = {
    "k3d2-flash": "kimi-k3.2-flash",
    "k3d1-agent": "kimi-k3.1-pro",
    "k3d1": "kimi-k3.1-pro",
    "k3-agent": "kimi-k3",
    "k3": "kimi-k3",
    "k2d6-agent": "kimi-k2.6",
    "k2d6-agent-swarm": "kimi-k2.6",
    "k2p6-agent": "kimi-k2.6",
    "daimon-kimi-code": "kimi-k2.6",
    "daimon-kimi-messages": "kimi-k2.6",
    "k2d8-preview": "kimi-k2.7-code",
}
MODEL_PREFIX_PRICES = {
    "k3d2": "kimi-k3.2-flash",
    "k3d1": "kimi-k3.1-pro",
    "k2d6": "kimi-k2.6",
    "k2p6": "kimi-k2.6",
}
# 未知内部代号按主力默认型号 K3.1 Pro 估算，并在汇报中说明为估算参考值
DEFAULT_PRICE_MODEL = "kimi-k3.1-pro"


def build_price_config(price_table_path=None):
    """构建价格表与内部代号映射，可用 JSON 文件覆盖价格或别名（单位：元/百万 tokens）。"""
    prices = {k: dict(v) for k, v in MODEL_PRICES_CNY.items()}
    aliases = dict(MODEL_ALIASES)
    if price_table_path:
        with open(Path(price_table_path).expanduser(), "r", encoding="utf-8") as f:
            custom = json.load(f)
        if not isinstance(custom, dict):
            raise ValueError("价格表 JSON 顶层必须是对象")
        for name, p in (custom.get("models") or {}).items():
            if not isinstance(p, dict):
                raise ValueError(f"模型 {name} 的价格配置必须是对象")
            base = dict(prices.get(name) or {"input": 0.0, "output": 0.0, "cacheRead": 0.0, "cacheCreation": 0.0})
            for key in ("input", "output", "cacheRead", "cacheCreation"):
                if key in p:
                    val = float(p[key])
                    if val < 0:
                        raise ValueError(f"模型 {name} 的价格不能为负数: {key}")
                    base[key] = val
            prices[str(name)] = base
        for k, v in (custom.get("aliases") or {}).items():
            aliases[str(k)] = str(v)
    return prices, aliases


def resolve_price_key(model, prices, aliases):
    """把日志里的 model 字段映射到官方定价表中的型号名。"""
    raw = str(model or "").strip()
    if raw.startswith("未标明型号(") and raw.endswith(")"):
        raw = raw[len("未标明型号("):-1]
    if raw in prices:
        return raw
    if raw in aliases and aliases[raw] in prices:
        return aliases[raw]
    for prefix, target in MODEL_PREFIX_PRICES.items():
        if raw.startswith(prefix) and target in prices:
            return target
    if raw.startswith("k3") and "kimi-k3" in prices:
        return "kimi-k3"
    return DEFAULT_PRICE_MODEL if DEFAULT_PRICE_MODEL in prices else sorted(prices)[0]


def calc_cost_cny(model, inp, out, cr, cc, prices, aliases):
    """按官方 API 单价计算单次调用的人民币参考费用。"""
    key = resolve_price_key(model, prices, aliases)
    p = prices[key]
    cost = (inp * p["input"] + out * p["output"] + cr * p["cacheRead"] + cc * p["cacheCreation"]) / 1_000_000
    return cost, key


def fetch_quota(home, timeout=10):
    """查询 Kimi 官方剩余额度（读取本地 config.toml 的 api_key 调用官方接口，key 不外传也不输出）。"""
    cfg_path = home / "config.toml"
    if not cfg_path.is_file():
        return {"ok": False, "error": f"未找到 {cfg_path}"}
    try:
        import tomllib
        import urllib.request

        with open(cfg_path, "rb") as f:
            cfg = tomllib.load(f)
        prov = (cfg.get("providers") or {}).get("daimon-kimi-code") or {}
        key = prov.get("api_key")
        base = (prov.get("base_url") or "https://agent-gw.kimi.com/coding/v1").rstrip("/")
        if not key:
            return {"ok": False, "error": "config.toml 中未配置 daimon-kimi-code.api_key"}
        req = urllib.request.Request(f"{base}/usages", headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        q = data.get("totalQuota") or {}
        limit = float(q.get("limit") or 0)
        used = float(q.get("used") or 0)
        remaining = float(q.get("remaining") or 0)
        remaining_pct = round(remaining / limit * 100, 1) if limit else remaining
        membership = ((data.get("user") or {}).get("membership") or {}).get("level") or ""
        return {
            "ok": True,
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "remainingPct": remaining_pct,
            "usedPct": round(used / limit * 100, 1) if limit else 0.0,
            "resetTime": q.get("resetTime") or "",
            "membership": membership,
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"额度查询失败：{type(e).__name__}"}


def resolve_home(cli_home=None):
    if cli_home:
        return Path(cli_home).expanduser()
    env = os.environ.get("KIMI_WORK_HOME") or os.environ.get("KIMI_CODE_HOME")
    if env:
        return Path(env).expanduser()
    if DEFAULT_KW_HOME.is_dir():
        return DEFAULT_KW_HOME
    return Path.home() / ".kimi-code"


def load_session_index(home):
    """sessionId -> workDir"""
    mapping = {}
    p = home / "session_index.jsonl"
    if not p.is_file():
        return mapping
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid, wd = rec.get("sessionId"), rec.get("workDir")
            if sid and wd:
                mapping[sid] = wd
    return mapping


def session_id_from_path(path):
    parts = Path(path).parts
    for i, p in enumerate(parts):
        if p == "agents" and i >= 1:
            return parts[i - 1]
    for p in parts:
        if p.startswith("session_"):
            return p
    return "(unknown)"


def scan(home, start_ms):
    sessions_root = home / "sessions"
    session_index = load_session_index(home)
    # 每条: (time_ms, scope, model, inp, out, cr, cc, sid)
    rows = []
    wire_count = 0
    if sessions_root.is_dir():
        for root, _dirs, names in os.walk(sessions_root):
            if "wire.jsonl" not in names:
                continue
            wire_count += 1
            path = os.path.join(root, "wire.jsonl")
            sid = session_id_from_path(path)
            try:
                with open(path, "rb") as f:
                    for line in f:
                        if USAGE_MARK not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        if rec.get("type") != "usage.record":
                            continue
                        scope = rec.get("usageScope")
                        if scope not in ("turn", "session"):
                            continue
                        t = rec.get("time")
                        if not isinstance(t, (int, float)):
                            continue
                        t_ms = int(t if t >= 1e12 else t * 1000)
                        if t_ms < start_ms:
                            continue
                        u = rec.get("usage") or {}
                        model = rec.get("model") or "(unknown)"
                        rows.append((
                            t_ms, scope, model,
                            int(u.get("inputOther") or 0),
                            int(u.get("output") or 0),
                            int(u.get("inputCacheRead") or 0),
                            int(u.get("inputCacheCreation") or 0),
                            sid,
                        ))
            except OSError:
                continue
    return rows, session_index, wire_count


def empty_bucket():
    return {"calls": 0, "input": 0, "output": 0, "cacheRead": 0, "cacheCreation": 0, "total": 0, "costCny": 0.0}


def add_to_bucket(b, inp, out, cr, cc, cost_cny=0.0):
    b["calls"] += 1
    b["input"] += inp
    b["output"] += out
    b["cacheRead"] += cr
    b["cacheCreation"] += cc
    b["total"] += inp + out + cr + cc
    b["costCny"] += cost_cny


def pub_bucket(b):
    return {**b, "costCny": round(b["costCny"], 4), "cacheHitRate": cache_hit_rate(b)}


def cache_hit_rate(b):
    denom = b["input"] + b["cacheRead"] + b["cacheCreation"]
    return round(b["cacheRead"] / denom * 100, 1) if denom else 0.0


def _add_one_month(d):
    m = d.month + 1 if d.month < 12 else 1
    y = d.year if d.month < 12 else d.year + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return d.replace(year=y, month=m, day=day)


def _parse_iso_ms(raw):
    try:
        d = dt.datetime.fromisoformat(raw)
        if d.tzinfo is None:
            d = d.astimezone()
        return int(d.timestamp() * 1000)
    except (ValueError, OSError):
        return None


def _load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(path, st):
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(path).with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def resolve_cycle_anchor(q, now_ms=None, state_file=DEFAULT_STATE_FILE, override=None, offline=False):
    """确定当前周期起点（毫秒时间戳）与来源说明。

    优先级：--cycle-start / 环境变量 KIMI_WORK_CYCLE_START > 状态文件自动检测 > 已有锚点 > 引导锚点。
    - 非 offline 且允许写状态时，若检测到官方 resetTime 跳变或剩余额度百分比回升 >=5 个百分点，
      将周期起点更新为「上次检查～本次检查」区间中点；其余轮次沿用既有锚点不漂移。
    - offline 模式下绝不写状态文件。
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    state_file = Path(state_file)
    raw_override = override or os.environ.get("KIMI_WORK_CYCLE_START")
    if raw_override:
        ms = _parse_iso_ms(raw_override)
        if ms is not None and ms <= now_ms + 3600_000:
            return ms, "manual-override"

    st = _load_state(state_file)
    prev_anchor = st.get("anchorMs")
    prev_checked = st.get("lastCheckedMs")

    if isinstance(prev_anchor, (int, float)) and isinstance(prev_checked, (int, float)):
        prev_anchor = int(prev_anchor)
        prev_checked = int(prev_checked)
        cur_reset = (q or {}).get("resetTime") or "" if (q or {}).get("ok") else ""
        prev_reset = st.get("lastResetTime") or ""
        reset_changed = bool(cur_reset and prev_reset and cur_reset != prev_reset)
        quota_rebounded = bool(
            (q or {}).get("ok")
            and isinstance(st.get("lastRemainingPct"), (int, float))
            and q["remainingPct"] - st["lastRemainingPct"] >= 5.0
        )
        fresh_bracket = 0 <= (now_ms - prev_checked) <= 48 * 3600 * 1000
        if (reset_changed or quota_rebounded) and fresh_bracket and prev_checked >= prev_anchor - 3600_000:
            cand = (prev_checked + now_ms) // 2
            if cand > prev_anchor:
                anchor_ms, source = cand, "auto-detected"
            else:
                anchor_ms, source = prev_anchor, "tracked"
        elif 0 <= (now_ms - prev_anchor) <= 40 * 86400 * 1000:
            anchor_ms, source = prev_anchor, "tracked"
        else:
            anchor_ms, source = None, ""
        if anchor_ms is not None:
            if not offline:
                _save_state(state_file, {
                    "lastResetTime": cur_reset or prev_reset,
                    "lastRemainingPct": (q or {}).get("remainingPct") if (q or {}).get("ok") else st.get("lastRemainingPct"),
                    "lastCheckedMs": now_ms,
                    "anchorMs": anchor_ms,
                    "source": source,
                })
            return anchor_ms, source

    b_ms = _parse_iso_ms(BOOTSTRAP_ANCHOR)
    if b_ms is not None and 0 <= (now_ms - b_ms) <= 40 * 86400 * 1000:
        anchor_ms = b_ms
    else:
        anchor_ms = int(dt.datetime.combine(dt.datetime.fromtimestamp(now_ms / 1000).date(), dt.time.min).timestamp() * 1000)
    source = "bootstrap"
    if not offline:
        _save_state(state_file, {
            "lastResetTime": ((q or {}).get("resetTime") or "") if (q or {}).get("ok") else "",
            "lastRemainingPct": (q or {}).get("remainingPct") if (q or {}).get("ok") else None,
            "lastCheckedMs": now_ms,
            "anchorMs": anchor_ms,
            "source": source,
        })
    return anchor_ms, source


def build_cycle_summary(rows, cycle_start_ms, source, price_cfg=None):
    prices, aliases = price_cfg or build_price_config()
    turn_b, comp_b, total_b = empty_bucket(), empty_bucket(), empty_bucket()
    for t_ms, scope, model, inp, out, cr, cc, _sid in rows:
        if t_ms < cycle_start_ms:
            continue
        cost, _key = calc_cost_cny(model, inp, out, cr, cc, prices, aliases)
        add_to_bucket(total_b, inp, out, cr, cc, cost)
        add_to_bucket(turn_b if scope == "turn" else comp_b, inp, out, cr, cc, cost)
    a_local = dt.datetime.fromtimestamp(cycle_start_ms / 1000).astimezone()
    until_local = _add_one_month(a_local)
    return {
        "start": a_local.strftime("%Y-%m-%d %H:%M"),
        "until": until_local.strftime("%Y-%m-%d %H:%M"),
        "startMs": cycle_start_ms,
        "source": source,
        "totalTokens": total_b["total"],
        "turnTokens": turn_b["total"],
        "compactionTokens": comp_b["total"],
        "calls": total_b["calls"],
        "cacheHitRate": cache_hit_rate(total_b),
        "costCny": round(total_b["costCny"], 4),
    }


def build_summary(rows, session_index, wire_count, days, home, price_cfg=None):
    prices, aliases = price_cfg or build_price_config()
    today = dt.datetime.now().date()
    dates = [(today - dt.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    date_set = set(dates)

    turn_b, comp_b, total_b = empty_bucket(), empty_bucket(), empty_bucket()
    by_model = defaultdict(empty_bucket)
    by_project = defaultdict(empty_bucket)
    by_day = {d: {"turn": empty_bucket(), "compaction": empty_bucket()} for d in dates}
    active_sids = set()

    for t_ms, scope, model, inp, out, cr, cc, sid in rows:
        d = dt.datetime.fromtimestamp(t_ms / 1000).date().isoformat()
        if d not in date_set:
            continue
        active_sids.add(sid)
        cost, _price_key = calc_cost_cny(model, inp, out, cr, cc, prices, aliases)
        target = turn_b if scope == "turn" else comp_b
        add_to_bucket(target, inp, out, cr, cc, cost)
        add_to_bucket(total_b, inp, out, cr, cc, cost)
        add_to_bucket(by_model[model], inp, out, cr, cc, cost)
        wd = session_index.get(sid)
        if wd:
            proj_key = f"{os.path.basename(wd.rstrip('/')) or wd} ({wd})"
        else:
            proj_key = f"{sid}（未在 session_index 登记工作目录）"
        add_to_bucket(by_project[proj_key], inp, out, cr, cc, cost)
        add_to_bucket(by_day[d]["turn" if scope == "turn" else "compaction"], inp, out, cr, cc, cost)

    top_models = sorted(
        ({"model": k, **pub_bucket(v)} for k, v in by_model.items()),
        key=lambda x: x["total"], reverse=True,
    )
    top_projects = sorted(
        ({"project": k, "total": v["total"], "calls": v["calls"]} for k, v in by_project.items()),
        key=lambda x: x["total"], reverse=True,
    )
    daily = [
        {
            "date": d,
            "turnTotal": by_day[d]["turn"]["total"],
            "compactionTotal": by_day[d]["compaction"]["total"],
            "total": by_day[d]["turn"]["total"] + by_day[d]["compaction"]["total"],
            "calls": by_day[d]["turn"]["calls"] + by_day[d]["compaction"]["calls"],
            "costCny": round(by_day[d]["turn"]["costCny"] + by_day[d]["compaction"]["costCny"], 4),
        }
        for d in dates
    ]
    today_str = today.isoformat()
    today_turn = by_day.get(today_str, {"turn": empty_bucket()})["turn"]
    today_comp = by_day.get(today_str, {"compaction": empty_bucket()})["compaction"]

    return {
        "home": str(home),
        "days": days,
        "range": {"start": dates[0], "end": today_str},
        "wireFilesScanned": wire_count,
        "activeSessions": len(active_sids),
        "today": {
            "turn": pub_bucket(today_turn),
            "compaction": pub_bucket(today_comp),
            "totalTokens": today_turn["total"] + today_comp["total"],
            "costCny": round(today_turn["costCny"] + today_comp["costCny"], 4),
        },
        "turn": pub_bucket(turn_b),
        "compaction": pub_bucket(comp_b),
        "total": pub_bucket(total_b),
        "byModel": top_models,
        "byProject": top_projects[:10],
        "daily": daily,
        "pricing": {
            "currency": "CNY",
            "unit": "元 / 百万 tokens",
            "source": PRICE_SOURCE_URL,
            "asOf": PRICE_AS_OF,
            "fallbackModel": DEFAULT_PRICE_MODEL,
        },
        "note": "数据来自本地 wire.jsonl 日志；折算费用按官方公开 API 单价估算，仅供价值参考，不等同于会员实际扣费或账单金额。",
    }


def fmt_int(n):
    return f"{n:,}"


def fmt_wan(n):
    if n >= 1e8:
        return f"{n / 1e8:.2f} 亿"
    if n >= 1e4:
        return f"{n / 1e4:.1f} 万"
    return str(n)


def fmt_cny(n):
    return f"¥{n:,.2f}" if isinstance(n, (int, float)) else "—"


def render_text(s):
    lines = []
    r = s["range"]
    lines.append(f"Kimi Work 用量统计（{r['start']} ~ {r['end']}，共 {s['days']} 个自然日）")
    lines.append(f"数据目录：{s['home']}（扫描 {s['wireFilesScanned']} 个日志，活跃会话 {s['activeSessions']} 个）")
    q = s.get("quota") or {}
    if q.get("ok"):
        lines.append(f"【剩余额度】{q['remainingPct']}%（剩余 {q['remaining']:g} / 上限 {q['limit']:g}，重置时间 {q['resetTime'][:10] or '未知'}）—— 官方额度口径，非 token 数")
    elif q and not q.get("ok"):
        lines.append(f"【剩余额度】{q.get('error')}")
    lines.append("")
    t = s["today"]
    lines.append(f"【今天】合计 {fmt_wan(t['totalTokens'])} token（{fmt_int(t['totalTokens'])}），API 折算参考 {fmt_cny(t.get('costCny', 0))}")
    lines.append(f"  对话调用 {t['turn']['calls']} 次：{fmt_int(t['turn']['total'])} token，缓存命中率 {t['turn']['cacheHitRate']}%")
    if t["compaction"]["calls"]:
        lines.append(f"  上下文压缩 {t['compaction']['calls']} 次：{fmt_int(t['compaction']['total'])} token")
    c = s.get("cycle")
    if c:
        lines.append("")
        lines.append(f"【当前周期至今】{c['start']} ～ {c['until']}（起点来源：{c['source']}）")
        lines.append(f"  周期 Token 合计 {fmt_wan(c['totalTokens'])}（{fmt_int(c['totalTokens'])}），调用 {c['calls']} 次，缓存命中率 {c['cacheHitRate']}%")
        lines.append(f"  周期折算参考费用 {fmt_cny(c.get('costCny', 0))}（按官方 API 单价估算，非会员实际扣费）")
        lines.append(f"  其中对话 {fmt_int(c['turnTokens'])} · 上下文压缩 {fmt_int(c['compactionTokens'])}")
    lines.append("")
    lines.append("【区间汇总】")
    for label, b in (("对话调用", s["turn"]), ("上下文压缩", s["compaction"]), ("总计", s["total"])):
        lines.append(
            f"  {label}：{b['calls']} 次，合计 {fmt_int(b['total'])} token"
            f"（普通输入 {fmt_int(b['input'])} / 输出 {fmt_int(b['output'])}"
            f" / 缓存读取 {fmt_int(b['cacheRead'])} / 缓存写入 {fmt_int(b['cacheCreation'])}），缓存命中率 {b['cacheHitRate']}%，折算 {fmt_cny(b.get('costCny', 0))}"
        )
    lines.append("")
    lines.append("【按模型】")
    for m in s["byModel"][:8]:
        lines.append(f"  {m['model']}：{fmt_int(m['total'])} token（{m['calls']} 次，缓存命中率 {m['cacheHitRate']}%，折算 {fmt_cny(m.get('costCny', 0))}）")
    lines.append("")
    lines.append("【按项目 Top】")
    for p in s["byProject"][:5]:
        lines.append(f"  {p['project']}：{fmt_int(p['total'])} token")
    return "\n".join(lines)


def render_html(s):
    """生成零外部依赖的离线 HTML 报告（内联 SVG 图表）。"""
    daily = s["daily"]
    W, H, pad_l, pad_b, pad_t = 960, 300, 64, 44, 24
    plot_w, plot_h = W - pad_l - 24, H - pad_t - pad_b
    max_v = max([d["total"] for d in daily] + [1])
    n = len(daily)
    slot = plot_w / max(n, 1)
    bar_w = max(min(slot * 0.62, 36), 2)
    parts = []
    # 网格线
    for i in range(5):
        y = pad_t + plot_h - plot_h * i / 4
        val = max_v * i / 4
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W-24}" y2="{y:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l-8}" y="{y+4:.1f}" text-anchor="end" font-size="11" fill="#6b7280">{fmt_wan(val)}</text>')
    for i, d in enumerate(daily):
        cx = pad_l + slot * (i + 0.5)
        x = cx - bar_w / 2
        th = plot_h * d["turnTotal"] / max_v
        ch = plot_h * d["compactionTotal"] / max_v
        y_turn = pad_t + plot_h - th
        parts.append(
            f'<rect x="{x:.1f}" y="{y_turn:.1f}" width="{bar_w:.1f}" height="{th:.1f}" fill="#6366f1" rx="2">'
            f'<title>{d["date"]} 对话 {fmt_int(d["turnTotal"])}</title></rect>'
        )
        if ch > 0:
            parts.append(
                f'<rect x="{x:.1f}" y="{y_turn - ch:.1f}" width="{bar_w:.1f}" height="{ch:.1f}" fill="#f59e0b" rx="2">'
                f'<title>{d["date"]} 压缩 {fmt_int(d["compactionTotal"])}</title></rect>'
            )
        if n <= 35 or i % 3 == 0 or i == n - 1:
            parts.append(
                f'<text x="{cx:.1f}" y="{H-14}" text-anchor="middle" font-size="10" fill="#6b7280">{d["date"][5:]}</text>'
            )
    chart_svg = f'<svg viewBox="0 0 {W} {H}" width="100%" height="{H}" role="img" aria-label="每日 token 用量柱状图">{"".join(parts)}</svg>'

    model_rows = "".join(
        f"<tr><td>{html.escape(m['model'])}</td><td>{m['calls']}</td>"
        f"<td>{fmt_int(m['total'])}</td><td>{m['cacheHitRate']}%</td><td>{fmt_cny(m.get('costCny', 0))}</td></tr>"
        for m in s["byModel"]
    )
    proj_rows = "".join(
        f"<tr><td>{html.escape(p['project'])}</td><td>{p['calls']}</td><td>{fmt_int(p['total'])}</td></tr>"
        for p in s["byProject"]
    )
    day_rows = "".join(
        f"<tr><td>{d['date']}</td><td>{fmt_int(d['turnTotal'])}</td><td>{fmt_int(d['compactionTotal'])}</td>"
        f"<td>{fmt_int(d['total'])}</td><td>{d['calls']}</td><td>{fmt_cny(d.get('costCny', 0))}</td></tr>"
        for d in reversed(daily) if d["total"] > 0
    )
    q = s.get("quota") or {}
    quota_card = (
        f'<div class="card"><div class="k">剩余额度（官方口径）</div><div class="v">{q["remainingPct"]}%</div>'
        f'<div class="d">已用 {q["used"]:g} / {q["limit"]:g} · 重置 {html.escape((q["resetTime"] or "")[:10])}</div></div>'
        if q.get("ok") else
        '<div class="card"><div class="k">剩余额度</div><div class="v">—</div><div class="d">额度接口不可用</div></div>'
    )
    c = s.get("cycle")
    cycle_cards = ""
    if c:
        cycle_cards = (
            f'<div class="card"><div class="k">当前周期至今 Token</div><div class="v">{fmt_wan(c["totalTokens"])}</div>'
            f'<div class="d">{html.escape(c["start"])} ～ {html.escape(c["until"])}</div></div>'
            f'<div class="card"><div class="k">当前周期缓存命中率</div><div class="v">{c["cacheHitRate"]}%</div>'
            f'<div class="d">周期内调用 {c["calls"]} 次 · 含对话与压缩</div></div>'
            f'<div class="card"><div class="k">当前周期折算价值</div><div class="v">{fmt_cny(c.get("costCny", 0))}</div>'
            f'<div class="d">按官方 API 单价估算 · 今日折算 {fmt_cny(s["today"].get("costCny", 0))}</div></div>'
        )
    t, comp, tot = s["turn"], s["compaction"], s["total"]
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kimi Work 用量 Dashboard</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Segoe UI",sans-serif;background:#f8fafc;color:#0f172a;margin:0;padding:28px}}
.wrap{{max-width:1040px;margin:0 auto}}
h1{{margin:0 0 4px;font-size:24px}} .sub{{color:#64748b;font-size:13px;margin-bottom:20px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin-bottom:20px}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:16px}}
.card .k{{font-size:13px;color:#64748b}} .card .v{{font-size:24px;font-weight:700;margin:6px 0}} .card .d{{font-size:12px;color:#64748b}}
.panel{{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:18px;margin-bottom:20px}}
.legend{{font-size:12px;color:#475569;margin-bottom:8px}} .dot{{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 6px 0 14px}}
table{{width:100%;border-collapse:collapse;font-size:13px}} th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid #f1f5f9}} th{{color:#475569;background:#f8fafc}}
.note{{font-size:12px;color:#64748b;line-height:1.6}}
</style></head><body><div class="wrap">
<h1>Kimi Work 用量 Dashboard</h1>
<div class="sub">统计区间：{s['range']['start']} ~ {s['range']['end']}（{s['days']} 个自然日） · 生成时间：{now_str} · 本地生成，图表零外部依赖</div>
<div class="cards">
  <div class="card"><div class="k">区间总 Token</div><div class="v">{fmt_wan(tot['total'])}</div><div class="d">{fmt_int(tot['total'])}</div></div>
  <div class="card"><div class="k">对话调用 Token</div><div class="v">{fmt_wan(t['total'])}</div><div class="d">{t['calls']} 次调用 · 缓存命中率 {t['cacheHitRate']}%</div></div>
  <div class="card"><div class="k">上下文压缩 Token</div><div class="v">{fmt_wan(comp['total'])}</div><div class="d">{comp['calls']} 次压缩（原看板常漏掉此项）</div></div>
  <div class="card"><div class="k">今日消耗</div><div class="v">{fmt_wan(s['today']['totalTokens'])}</div><div class="d">活跃会话 {s['activeSessions']} 个</div></div>
  <div class="card"><div class="k">区间折算价值（API 参考价）</div><div class="v">{fmt_cny(tot.get('costCny', 0))}</div><div class="d">今日折算 {fmt_cny(s['today'].get('costCny', 0))}</div></div>
  {cycle_cards}
  {quota_card}
</div>
<div class="panel"><h3>每日 Token 消耗</h3><div class="legend">图例<span class="dot" style="background:#6366f1"></span>对话调用<span class="dot" style="background:#f59e0b"></span>上下文压缩</div>{chart_svg}</div>
<div class="panel"><h3>按模型分布</h3><table><thead><tr><th>模型</th><th>调用次数</th><th>Token 总量</th><th>缓存命中率</th><th>折算费用</th></tr></thead><tbody>{model_rows}</tbody></table></div>
<div class="panel"><h3>按项目分布 Top 10</h3><table><thead><tr><th>项目 / 会话</th><th>调用次数</th><th>Token 总量</th></tr></thead><tbody>{proj_rows}</tbody></table></div>
<div class="panel"><h3>按日明细（仅列有消耗日期）</h3><table><thead><tr><th>日期</th><th>对话 Token</th><th>压缩 Token</th><th>合计</th><th>调用次数</th><th>折算费用</th></tr></thead><tbody>{day_rows}</tbody></table></div>
<p class="note">口径说明：数据来自本地 {html.escape(s['home'])} 下 wire.jsonl 的 usage.record。Token 总量包含缓存读取（cacheRead）。折算费用按 Kimi 官方开放平台公开 API 单价（人民币元/百万 tokens，价格版本 {html.escape(str(s.get('pricing', {}).get('asOf', PRICE_AS_OF)))}，{PRICE_SOURCE_URL}）估算，缓存命中按缓存命中价、缓存写入按 5 分钟 TTL 档计算；Kimi Work 会员实际按订阅额度扣减，因此该金额仅代表「若按 API 按量付费价值多少」的参考值，不是实际账单。本页面不加载任何外部脚本或样式。</p>
</div></body></html>"""


def main():
    ap = argparse.ArgumentParser(description="Kimi Work 本地 token 用量统计")
    ap.add_argument("--days", type=int, default=30, help="统计最近 N 个自然日（含今天），默认 30")
    ap.add_argument("--today", action="store_true", help="只看今天（等价 --days 1）")
    ap.add_argument("--home", default=None, help="Kimi Work 运行时 home 目录（默认自动探测，也可用 KIMI_WORK_HOME）")
    ap.add_argument("--json", action="store_true", help="输出紧凑 JSON，便于程序/模型读取")
    ap.add_argument("--out", default=None, help="导出离线 HTML 图表报告到指定路径")
    ap.add_argument("--offline", action="store_true", help="跳过官方剩余额度查询（完全不发起网络请求，也不写周期状态文件）")
    ap.add_argument("--cycle", action="store_true", help="额外统计当前计费周期至今的 Token 消耗与缓存命中率（自动识别周期重置时间）")
    ap.add_argument("--cycle-start", default=None, help="手动指定当前周期起点（ISO 时间，如 2026-12-25T17:25:00+08:00），优先级高于自动检测")
    ap.add_argument("--state-file", default=str(DEFAULT_STATE_FILE), help="周期轮询状态文件路径（默认与看板共享 ~/.cache/kimi-work-usage/cycle_state.json）")
    ap.add_argument("--price-table", default=None, help="自定义 API 价格 JSON 文件（覆盖单价 models 或别名 aliases，单位：元/百万 tokens）")
    args = ap.parse_args()

    days = 1 if args.today else args.days
    if days < 1 or days > 3650:
        print("--days 需在 1~3650 之间", file=sys.stderr)
        return 2
    home = resolve_home(args.home)
    if not (home / "sessions").is_dir():
        msg = f"未找到 Kimi Work 会话目录：{home / 'sessions'}"
        if args.json:
            print(json.dumps({"error": msg}, ensure_ascii=False))
        else:
            print(msg, file=sys.stderr)
        return 1

    start_date = dt.datetime.now().date() - dt.timedelta(days=days - 1)
    start_ms = int(dt.datetime.combine(start_date, dt.time.min).timestamp() * 1000)
    quota = {"ok": False, "error": "已指定 --offline，跳过查询"} if args.offline else fetch_quota(home)
    cycle_start_ms = None
    cycle_source = ""
    if args.cycle:
        cycle_start_ms, cycle_source = resolve_cycle_anchor(
            quota, state_file=args.state_file, override=args.cycle_start, offline=args.offline
        )
        start_ms = min(start_ms, cycle_start_ms)
    try:
        price_cfg = build_price_config(args.price_table)
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print(f"价格表配置无效：{e}", file=sys.stderr)
        return 2
    rows, session_index, wire_count = scan(home, start_ms)
    summary = build_summary(rows, session_index, wire_count, days, home, price_cfg=price_cfg)
    summary["quota"] = quota
    if args.cycle:
        summary["cycle"] = build_cycle_summary(rows, cycle_start_ms, cycle_source, price_cfg=price_cfg)

    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_html(summary), encoding="utf-8")
        summary["reportPath"] = str(out.resolve())

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    else:
        print(render_text(summary))
        if args.out:
            print(f"\nHTML 报告已生成：{summary['reportPath']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
