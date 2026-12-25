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


if __name__ == "__main__":
    test_plugin_structure()
    test_stats_script()
    print("ALL SMOKE TESTS PASSED")
