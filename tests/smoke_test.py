#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线冒烟测试与插件结构自检（纯标准库，可在 GitHub Actions Linux 环境运行）。"""

import datetime as dt
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "kimi-work-usage" / "scripts" / "usage_stats.py"


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def test_plugin_structure():
    m = json.loads((ROOT / "kimi.plugin.json").read_text(encoding="utf-8"))
    for field in ("name", "version", "description", "interface", "skills", "commands"):
        check(field in m, f"manifest missing {field}")
    check(m["name"] == "kimi-work-usage", "unexpected plugin name")

    sk = (ROOT / "skills/kimi-work-usage/SKILL.md").read_text(encoding="utf-8")
    check(sk.startswith("---"), "SKILL.md missing frontmatter")
    check("description:" in sk and "TODO" not in sk, "SKILL.md incomplete or contains TODO")

    cmd = (ROOT / "commands/usage.md").read_text(encoding="utf-8")
    check("usage_stats.py" in cmd and "$ARGUMENTS" in cmd, "command stub invalid")

    en = json.loads((ROOT / "locales/en-US.json").read_text(encoding="utf-8"))
    for k in ("displayName", "shortDescription", "longDescription", "tryPrompts", "skillOverrides"):
        check(k in en and en[k], f"locales/en-US.json missing {k}")

    icon = ROOT / "icon.png"
    check(icon.is_file() and 0 < icon.stat().st_size <= 256 * 1024, "icon.png missing or too large")


def make_usage_record(ts_ms, scope, model, inp, out, cr, cc):
    return {
        "type": "usage.record",
        "usageScope": scope,
        "time": ts_ms,
        "model": model,
        "usage": {
            "inputOther": inp,
            "output": out,
            "inputCacheRead": cr,
            "inputCacheCreation": cc,
        },
    }


def test_stats_script():
    now = dt.datetime.now().replace(microsecond=0)
    today_ms = int(now.timestamp() * 1000)
    # 昨天中午的时间戳（即使按自然日过滤也不应计入今天）
    yesterday = (now.date() - dt.timedelta(days=1))
    y_ms = int(dt.datetime.combine(yesterday, dt.time(12, 0)).timestamp() * 1000)

    with tempfile.TemporaryDirectory(prefix="kwu-test-") as tmp:
        home = Path(tmp) / "home"
        wire_dir = home / "sessions" / "wd_proj_a" / "conv-test-1" / "agents" / "main"
        sub_dir = home / "sessions" / "wd_proj_a" / "conv-test-1" / "agents" / "agent-0"
        other_dir = home / "sessions" / "wd_proj_a" / "conv-test-1" / "agents" / "main"
        for d in (wire_dir, sub_dir):
            d.mkdir(parents=True, exist_ok=True)

        # 主 agent：2 次对话 + 1 次压缩；子 agent：1 次对话（同 sessionId，应归并统计）；另有 1 次昨天的记录
        recs_main = [
            make_usage_record(today_ms, "turn", "m-test", 100, 50, 800, 0),
            make_usage_record(today_ms + 1000, "turn", "m-test", 200, 60, 900, 100),
            make_usage_record(today_ms + 2000, "session", "m-test", 500, 100, 400, 0),
            make_usage_record(y_ms, "turn", "m-old", 99999, 1, 1, 1),  # 昨天，不计入今天
        ]
        recs_sub = [
            make_usage_record(today_ms + 3000, "turn", "m-sub", 50, 20, 150, 0),
        ]
        for d, recs in ((wire_dir, recs_main), (sub_dir, recs_sub)):
            lines = [json.dumps(r) for r in recs]
            lines.append("this is not json")  # 损坏行应被容错跳过
            (d / "wire.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        check(other_dir.is_dir(), "fixture setup failed")

        (home / "session_index.jsonl").write_text(
            json.dumps({"sessionId": "conv-test-1", "sessionDir": str(wire_dir), "workDir": "/tmp/myproj"}) + "\n",
            encoding="utf-8",
        )

        cmd = [sys.executable, str(SCRIPT), "--today", "--offline", "--json", "--home", str(home)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        check(proc.returncode == 0, f"script failed: {proc.stderr}")
        data = json.loads(proc.stdout)

        # 预期今天：turn = (100+50+800) + (200+60+900+100) + (50+20+150) = 950 + 1260 + 220 = 2430
        # comp = 500+100+400 = 1000；合计 3430。昨天那条 99999 绝不能混入。
        check(data["turn"]["total"] == 2430, f"unexpected turn total: {data['turn']['total']}")
        check(data["compaction"]["total"] == 1000, f"unexpected compaction total: {data['compaction']['total']}")
        check(data["today"]["totalTokens"] == 3430, f"unexpected today total: {data['today']['totalTokens']}")
        check(data["turn"]["calls"] == 3, f"unexpected turn calls: {data['turn']['calls']}")
        check(data["compaction"]["calls"] == 1, f"unexpected comp calls: {data['compaction']['calls']}")
        check(len(data["byModel"]) == 2, f"unexpected model count: {data['byModel']}")
        check(data["byProject"][0]["project"].startswith("myproj"), f"unexpected project label: {data['byProject']}")
        # 缓存命中率 = (800+900+400+150) / (input 850 + cacheRead 2250 + cacheCreation 100) = 2250 / 3200 = 70.3%
        check(abs(data["total"]["cacheHitRate"] - 70.3) < 0.15, f"unexpected cache hit rate: {data['total']['cacheHitRate']}")

        out_html = Path(tmp) / "report.html"
        p2 = subprocess.run(
            [sys.executable, str(SCRIPT), "--days", "7", "--offline", "--out", str(out_html), "--home", str(home)],
            capture_output=True, text=True, timeout=60,
        )
        check(p2.returncode == 0 and out_html.is_file(), f"html export failed: {p2.stderr}")
        html_text = out_html.read_text(encoding="utf-8")
        check("Kimi Work 用量 Dashboard" in html_text, "html title missing")
        check("https://cdn." not in html_text and "cdn.jsdelivr" not in html_text, "html must not reference external CDN")


def test_cycle_stats_and_anchor():
    import importlib.util

    spec = importlib.util.spec_from_file_location("usage_stats", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    with tempfile.TemporaryDirectory(prefix="kwu-cycle-") as tmp:
        tmp = Path(tmp)
        state_file = tmp / "state" / "cycle_state.json"
        now = dt.datetime.now().replace(microsecond=0)
        t0 = int((now - dt.timedelta(minutes=30)).timestamp() * 1000)
        step_ms = 10 * 60 * 1000

        # 预置上一轮轮询状态：20 天前的旧锚点
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({
            "lastResetTime": "2026-12-26T00:00:00Z",
            "lastRemainingPct": 99.0,
            "lastCheckedMs": t0,
            "anchorMs": t0 - 20 * 86400 * 1000,
            "source": "tracked",
        }), encoding="utf-8")

        # 1) resetTime 跳变 -> 识别到 (t0, t0+step) 区间内重置，取中点
        q_next = {"ok": True, "resetTime": "2027-01-26T00:00:00Z", "remainingPct": 100.0}
        a1, src1 = mod.resolve_cycle_anchor(q_next, now_ms=t0 + step_ms, state_file=state_file)
        check(a1 == (t0 + t0 + step_ms) // 2 and src1 == "auto-detected", f"reset auto-detect failed: {a1}, {src1}")

        # 2) 下一轮未重置 -> 锚点保持不变，绝不漂移
        q_stable = {"ok": True, "resetTime": "2027-01-26T00:00:00Z", "remainingPct": 98.0}
        a2, src2 = mod.resolve_cycle_anchor(q_stable, now_ms=t0 + 2 * step_ms, state_file=state_file)
        check(a2 == a1 and src2 == "tracked", f"anchor drifted without reset: {a2} != {a1}")

        # 3) resetTime 未变但剩余额度百分比大幅回升 -> 也能捕获重置
        state_file.write_text(json.dumps({
            "lastResetTime": "2027-01-26T00:00:00Z",
            "lastRemainingPct": 50.0,
            "lastCheckedMs": t0,
            "anchorMs": a1 - 10 * 86400 * 1000,
        }), encoding="utf-8")
        q_rebound = {"ok": True, "resetTime": "2027-01-26T00:00:00Z", "remainingPct": 96.0}
        a3, src3 = mod.resolve_cycle_anchor(q_rebound, now_ms=t0 + step_ms, state_file=state_file)
        check(a3 == (t0 + t0 + step_ms) // 2 and src3 == "auto-detected", f"quota rebound detect failed: {a3}")

        # 4) CLI --cycle + --cycle-start + --offline：精确过滤锚点之前记录，且不创建状态文件
        home = tmp / "home"
        wire_dir = home / "sessions" / "wd_c" / "conv-c" / "agents" / "main"
        wire_dir.mkdir(parents=True)
        anchor_dt = now - dt.timedelta(hours=2)
        anchor_ms = int(anchor_dt.timestamp() * 1000)
        pre_ms = int((now - dt.timedelta(hours=3)).timestamp() * 1000)
        recs = [
            make_usage_record(pre_ms, "turn", "m", 99999, 0, 0, 0),
            make_usage_record(anchor_ms + 60000, "turn", "m", 100, 50, 800, 0),
            make_usage_record(anchor_ms + 120000, "session", "m", 200, 60, 900, 100),
        ]
        (wire_dir / "wire.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
        offline_state = tmp / "offline_state.json"
        iso_anchor = anchor_dt.isoformat()
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--days", "7", "--cycle", "--cycle-start", iso_anchor,
             "--state-file", str(offline_state), "--offline", "--json", "--home", str(home)],
            capture_output=True, text=True, timeout=60,
        )
        check(p.returncode == 0, f"--cycle offline failed: {p.stderr}")
        d = json.loads(p.stdout)
        check(d["cycle"]["totalTokens"] == 2210, f"cycle total wrong: {d['cycle']}")
        check(d["cycle"]["turnTokens"] == 950 and d["cycle"]["compactionTokens"] == 1260, "cycle turn/comp split wrong")
        check(d["cycle"]["calls"] == 2 and abs(d["cycle"]["cacheHitRate"] - 81.0) < 0.15, f"cycle hit rate wrong: {d['cycle']}")
        check(d["cycle"]["until"] > d["cycle"]["start"], "cycle until missing")
        check(not offline_state.exists(), "--offline must never write cycle state file")

        # 5) HTML 报告包含周期卡片且无外部 CDN
        html_path = tmp / "cycle.html"
        p2 = subprocess.run(
            [sys.executable, str(SCRIPT), "--days", "7", "--cycle", "--cycle-start", iso_anchor,
             "--state-file", str(offline_state), "--offline", "--out", str(html_path), "--home", str(home)],
            capture_output=True, text=True, timeout=60,
        )
        check(p2.returncode == 0, f"--cycle html failed: {p2.stderr}")
        h = html_path.read_text(encoding="utf-8")
        check("当前周期至今 Token" in h and "当前周期缓存命中率" in h, "cycle cards missing in html")
        check("cdn." not in h and "https://cdn" not in h, "html references external CDN")


def test_cost_estimation():
    import importlib.util

    spec = importlib.util.spec_from_file_location("usage_stats", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    prices, aliases = mod.build_price_config()
    # 各计费维度单价精确核对（元 / 百万 tokens）
    # k3d2-flash -> kimi-k3.2-flash: 输入 2 + 输出 8 + 缓存命中 0.04 + 缓存写入 2 = 12.04
    c_flash, k_flash = mod.calc_cost_cny("k3d2-flash", 1_000_000, 1_000_000, 1_000_000, 1_000_000, prices, aliases)
    check(k_flash == "kimi-k3.2-flash" and abs(c_flash - 12.04) < 1e-6, f"k3.2 flash cost wrong: {k_flash} {c_flash}")
    # k3d1-agent -> kimi-k3.1-pro: 13 + 68 + 1.3 + 13 = 95.3
    c_pro, k_pro = mod.calc_cost_cny("k3d1-agent", 1_000_000, 1_000_000, 1_000_000, 1_000_000, prices, aliases)
    check(k_pro == "kimi-k3.1-pro" and abs(c_pro - 95.3) < 1e-6, f"k3.1 pro cost wrong: {k_pro} {c_pro}")
    # k2d6-agent-swarm -> kimi-k2.6: 6.5 + 27 + 1.1 + 6.5 = 41.1
    c_k26, k_k26 = mod.calc_cost_cny("k2d6-agent-swarm", 1_000_000, 1_000_000, 1_000_000, 1_000_000, prices, aliases)
    check(k_k26 == "kimi-k2.6" and abs(c_k26 - 41.1) < 1e-6, f"k2.6 cost wrong: {k_k26} {c_k26}")
    # daimon-kimi-code -> kimi-k2.6；未知模型兜底 kimi-k3.1-pro
    _, k_dk = mod.calc_cost_cny("daimon-kimi-code", 1, 1, 1, 1, prices, aliases)
    check(k_dk == "kimi-k2.6", f"daimon-kimi-code mapping wrong: {k_dk}")
    _, k_unk = mod.calc_cost_cny("some-future-model", 1, 1, 1, 1, prices, aliases)
    check(k_unk == "kimi-k3.1-pro", f"fallback mapping wrong: {k_unk}")

    with tempfile.TemporaryDirectory(prefix="kwu-price-") as tmp:
        tmp = Path(tmp)
        home = tmp / "home"
        wire_dir = home / "sessions" / "wd_p" / "conv-p" / "agents" / "main"
        wire_dir.mkdir(parents=True)
        now = dt.datetime.now().replace(microsecond=0)
        ts = int(now.timestamp() * 1000)
        anchor = (now - dt.timedelta(minutes=10)).isoformat()
        # 1M 输入(¥2) + 0.1M 输出(¥0.8) + 0.5M 缓存命中(¥0.02) = ¥2.82
        rec = make_usage_record(ts, "turn", "k3d2-flash", 1_000_000, 100_000, 500_000, 0)
        (wire_dir / "wire.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")

        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--today", "--cycle", "--cycle-start", anchor,
             "--state-file", str(tmp / "st.json"), "--offline", "--json", "--home", str(home)],
            capture_output=True, text=True, timeout=60,
        )
        check(proc.returncode == 0, f"cost cli failed: {proc.stderr}")
        d = json.loads(proc.stdout)
        check(abs(d["today"]["costCny"] - 2.82) < 1e-4, f"today costCny wrong: {d['today']}")
        check(abs(d["total"]["costCny"] - 2.82) < 1e-4, f"total costCny wrong: {d['total']}")
        check(abs(d["daily"][-1]["costCny"] - 2.82) < 1e-4, f"daily costCny wrong: {d['daily'][-1]}")
        check(abs(d["cycle"]["costCny"] - 2.82) < 1e-4, f"cycle costCny wrong: {d['cycle']}")
        check(abs(d["byModel"][0]["costCny"] - 2.82) < 1e-4, f"byModel costCny wrong: {d['byModel'][0]}")
        check(d["pricing"]["source"].startswith("https://platform.kimi.com/"), "pricing source missing")

        # 自定义价格表覆盖输入单价为 10 元/百万 -> 10 + 0.8 + 0.02 = 10.82
        pt_file = tmp / "prices.json"
        pt_file.write_text(json.dumps({"models": {"kimi-k3.2-flash": {"input": 10.0}}}), encoding="utf-8")
        p2 = subprocess.run(
            [sys.executable, str(SCRIPT), "--today", "--offline", "--json",
             "--price-table", str(pt_file), "--home", str(home)],
            capture_output=True, text=True, timeout=60,
        )
        check(p2.returncode == 0, f"--price-table failed: {p2.stderr}")
        d2 = json.loads(p2.stdout)
        check(abs(d2["today"]["costCny"] - 10.82) < 1e-4, f"custom price override failed: {d2['today']['costCny']}")

        # 非离线文本输出与 HTML 报告包含折算费用
        p3 = subprocess.run(
            [sys.executable, str(SCRIPT), "--today", "--offline", "--out", str(tmp / "r.html"), "--home", str(home)],
            capture_output=True, text=True, timeout=60,
        )
        check(p3.returncode == 0, f"text/html cost failed: {p3.stderr}")
        check("API 折算参考" in p3.stdout, "text report missing cost line")
        check("区间折算价值" in (tmp / "r.html").read_text(encoding="utf-8"), "html missing cost card")


if __name__ == "__main__":
    test_plugin_structure()
    test_stats_script()
    test_cycle_stats_and_anchor()
    test_cost_estimation()
    print("ALL SMOKE TESTS PASSED")
