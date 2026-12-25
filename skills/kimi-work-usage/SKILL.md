---
name: kimi-work-usage
description: 查看和统计 Kimi Work 的 token 用量、按官方 API 单价折算的费用价值、模型消耗分布、缓存命中率、上下文压缩（compaction）消耗与官方剩余额度百分比，并可导出离线 HTML 图表报告。当用户问“今天/最近用了多少 token”“值多少钱/折算费用”“还剩多少额度”“哪个模型/项目最耗 token”“Kimi Work 用量统计”或要求生成用量报告时使用。
---

# Kimi Work 用量统计

## 能力边界与口径（如实告知用户）
- 数据来自本机 Kimi Work 运行时目录下的会话日志 `wire.jsonl`（`usage.record` 记录），**纯本地只读，不联网、不上传任何数据**。
- 统计的是**模型实际处理的 token 量**（含缓存读取 `inputCacheRead`），**不等同于官方账单金额或会员额度百分比**。Kimi 官方接口只返回额度百分比，不返回 token 数。
- 剩余额度（`quota` 字段）来自 Kimi 官方接口 `agent-gw.kimi.com/coding/v1/usages`，返回的是**额度点数百分比**（如剩余 99%），不是 token 数；脚本只在本机内存中读取 `config.toml` 的 api_key 作鉴权，绝不打印或写入报告。传 `--offline` 可完全跳过该网络请求。
- 脚本把消耗拆成两类，汇报时建议都提到：
  - **对话调用**（`usageScope == "turn"`）：正常对话循环的模型请求。
  - **上下文压缩**（`usageScope == "session"`）：长对话触发压缩摘要时的模型请求，普通工具常会漏掉这部分。
- 折算费用（`costCny`，单位人民币元）按 Kimi 官方开放平台公开 API 单价（见结果 `pricing.source`）逐模型估算：未命中输入、输出、缓存命中（`inputCacheRead`）与缓存写入（`inputCacheCreation`，按 5 分钟 TTL 档）分别计价；内部代号如 `k3d2-flash` 映射 `kimi-k3.2-flash`、`k3d1-agent` 映射 `kimi-k3.1-pro`、`k3-agent` 映射 `kimi-k3`、`k2d6*`/`daimon-kimi-code` 映射 `kimi-k2.6`。**汇报时必须说明这是 API 按量价估算的参考价值，会员实际按订阅额度扣减，不是账单扣款**。可用 `--price-table <json文件>` 覆盖单价或代号映射。

## 如何调用脚本
脚本位置：**本 `SKILL.md` 所在目录下的 `scripts/usage_stats.py`**（先用本文件的绝对路径推出目录，例如 `<skill_dir>/scripts/usage_stats.py`，再用 `python3` 运行；不要运行其他副本，也不要修改脚本）。

常用方式（`python3 "<skill_dir>/scripts/usage_stats.py" ...`）：
- 今日用量：`--today`（输出可读中文摘要，默认附带剩余额度；用户只问额度时也可直接用 `--today`）
- 最近 N 个自然日（含今天）：`--days N`（默认 30）
- 当前计费周期至今（自动检测周期重置时间，返回精确起止时间 `start`/`until` 与周期 token、缓存命中率）：加 `--cycle`（结果含 `cycle` 字段；手动指定起点用 `--cycle-start <ISO时间>`；`--offline` 不写状态文件）
- 给模型做表格/二次分析：`--days N --json`（紧凑 JSON，包含 `today`、`turn`、`compaction`、`total`（含 `costCny`）、`byModel`、`byProject`、`daily`、`pricing`；加 `--cycle` 时另含 `cycle.costCny`）
- 生成离线 HTML 图表报告：加 `--out <当前工作区绝对路径>/kimi-work-usage-report.html`（零外部 CDN 依赖，可直接在浏览器打开；生成后把文件链接发给用户）

## 汇报建议
1. 优先用 Markdown 表格给出：总 Token、API 折算参考费用（¥，注明估算口径）、对话调用次数与 Token、上下文压缩 Token、缓存命中率，并附模型分布 Top 几项。
2. 若 `days > 1` 但数据只集中在少数日期，说明“用量集中在哪些日期”，避免用户误以为每天都这么多。
3. 提醒一句：Token 总量里大头通常是缓存命中（cacheRead），重复计入但成本/额度权重不同，因此数字看着很大不一定代表额度消耗同比例增长。
