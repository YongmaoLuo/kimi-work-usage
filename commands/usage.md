---
name: usage
description: 统计 Kimi Work 的 token 用量（可选天数，或要求生成 HTML 报告）
---

请使用 `kimi-work-usage` 技能，运行该技能目录（SKILL.md 所在目录）下的 `scripts/usage_stats.py` 来统计 Kimi Work 的 token 用量，并用简洁的中文表格向我汇报结果（区分对话调用与上下文压缩，给出缓存命中率，以及按官方 API 单价估算的折算参考费用 ¥，并按需列出模型分布）。

用户参数：$ARGUMENTS

参数处理规则：
- 参数为空：默认统计最近 7 个自然日（`--days 7 --json`），并顺带说明今天的用量。
- 参数里包含天数（如 `1`、`今天`、`7`、`30`、`本月` 取 30）：对应传 `--days N`（“今天”用 `--today`）。
- 参数里包含“报告 / html / 图表 / dashboard”：额外加 `--out` 输出到当前工作区下的 `kimi-work-usage-report.html`，完成后把报告文件链接发给我。
- 提醒：统计的是本地日志里模型处理的 token 量（含缓存读取）；折算费用是按官方 API 公开单价的估算价值，会员实际按订阅额度扣减，不等同于账单金额。
