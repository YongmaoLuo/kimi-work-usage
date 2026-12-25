# Kimi Work 用量统计（kimi-work-usage）

[![CI](https://github.com/YongmaoLuo/kimi-work-usage/actions/workflows/ci.yml/badge.svg)](https://github.com/YongmaoLuo/kimi-work-usage/actions/workflows/ci.yml)

一个原生的 **Kimi Work 插件**，用来回答三个问题：

- 我今天 / 最近到底消耗了多少 token？（把**对话调用**和常被漏掉的**上下文压缩**分开算）
- 我的缓存命中率是多少？哪个模型、哪个项目最耗 token？
- 我的官方剩余额度还剩多少？（查询官方接口返回的额度百分比）

支持在对话里用自然语言或斜杠命令唤起，也可以导出**零外部依赖的离线 HTML 图表报告**（不加载任何公网 CDN，断网可看）。

> 灵感参考了社区开源项目 [coconilu/kimi-usage-dashboard](https://github.com/coconilu/kimi-usage-dashboard)（面向 Kimi Code CLI）。本项目针对 **Kimi Work 桌面版** 重新编写：适配 Kimi Work 的会话目录与 `session_index.jsonl`、补上上下文压缩（`usageScope == "session"`）消耗、改为按本地自然日统计、增加官方剩余额度查询，并原生支持 Skill 与斜杠命令。

---

## 功能特性

| 指标 / 功能 | 数据来源 | 是否联网 | 说明 |
| --- | --- | --- | --- |
| 今日 / 近 N 天 Token 消耗 | 本地 `sessions/**/wire.jsonl` 的 `usage.record` | 否 | 含普通输入、输出、缓存读取、缓存写入 |
| 上下文压缩（compaction）消耗 | `usageScope == "session"` 记录 | 否 | 单独列出并计入总计 |
| 缓存命中率 | 本地日志 `inputCacheRead / 输入总量` | 否 | 反映缓存复用情况 |
| 按模型 / 按项目分布 | 本地日志 + `session_index.jsonl` | 否 | 子 agent 调用归并到主会话 |
| 剩余额度百分比 | Kimi 官方接口 `agent-gw.kimi.com/coding/v1/usages` | **是**（仅官方域名） | 返回额度点数（如剩 98%），非 token 数；加 `--offline` 可关闭 |
| 离线 HTML 图表报告 | 上述结果本地渲染 | 否 | 内联 SVG 柱状图，不引用任何外部脚本/样式 |

## 安装方式

### 方式一：注册到个人市场（推荐，安装后热加载免重启）

适用于 macOS 桌面版 Kimi Work。先克隆仓库到本地：

```bash
git clone https://github.com/YongmaoLuo/kimi-work-usage.git
cd kimi-work-usage
```

然后调用 Kimi Work 自带的 CLI 将本目录登记到 `personal` 市场（`<daimon-share>` 在 macOS 上通常是 `~/Library/Application Support/kimi-desktop/daimon-share`）：

```bash
# 也可直接使用 Kimi 应用包内的 kimi-daimon 二进制
kimi-daimon kimi-plugin register-personal "$(pwd)"   --share-dir "$HOME/Library/Application Support/kimi-desktop/daimon-share"   --market personal --json
```

注册完成后，打开 Kimi Work 客户端的「**插件 → 个人**」标签页，找到 **Kimi Work 用量统计**，点击 **＋ 安装** 即可（守护进程热加载，无需重启）。

> 如果本机安装了 `plugin-builder` 技能，也可以直接让 Kimi Work 帮你运行 `register_personal.sh` 完成注册。

### 方式二：直接让 Kimi Work 帮你安装

在 Kimi Work 对话里发一句：

> 帮我从这个 GitHub 仓库安装插件：https://github.com/YongmaoLuo/kimi-work-usage

Kimi Work 自带的插件构建能力会克隆仓库、校验并注册到个人市场，你再去「插件 → 个人」点一下 ＋ 安装即可。

## 使用方法

安装后直接在对话里用自然语言提问，或者输入斜杠命令：

- 自然语言示例：
  - “我今天 Kimi Work 用了多少 token？还剩多少额度？”
  - “按模型统计最近 7 天的用量和缓存命中率”
  - “哪个项目最费 token？”
  - “生成本月用量 HTML 图表报告”
- 斜杠命令：
  - `/kimi-work-usage:usage`（默认统计近 7 天）
  - `/kimi-work-usage:usage 1`（只看今天）
  - `/kimi-work-usage:usage 30 并生成 html 报告`

也可以脱离对话，直接在终端运行核心脚本（Python 3.11+，零第三方依赖）：

```bash
python3 skills/kimi-work-usage/scripts/usage_stats.py --today
python3 skills/kimi-work-usage/scripts/usage_stats.py --days 7 --json
python3 skills/kimi-work-usage/scripts/usage_stats.py --days 30 --out report.html
python3 skills/kimi-work-usage/scripts/usage_stats.py --today --offline   # 完全不发起网络请求
python3 skills/kimi-work-usage/scripts/usage_stats.py --cycle              # 额外统计当前计费周期至今（含起止时间与周期缓存命中率）
```

### 当前周期与自动重置检测

官方 `/usages` 接口返回的 `totalQuota.resetTime` 只精确到日期零点，不能代表每次真实额度重置的时刻。使用 `--cycle` 时，脚本采用以下策略自动跟踪周期起点：

- 优先使用 `--cycle-start`（或环境变量 `KIMI_WORK_CYCLE_START`）指定的精确起点（ISO 时间格式，如 `2026-12-25T17:25:00+08:00`）。
- 否则读取并更新共享状态文件 `~/.cache/kimi-work-usage/cycle_state.json`（与本地用量看板小组件共用，保持两边口径一致）：
  - 每次联网查询记录最新的 `resetTime`、剩余额度百分比与检查时间；一旦发现 `resetTime` 跳变或剩余额度百分比回升 ≥5 个百分点，就把周期起点自动更新为「上次检查～本次检查」的时间区间中点（按 10 分钟轮询误差约 ±5 分钟，平时不漂移）。
  - 周期结束时间按起点加一个日历月推算，展示为 `起点 ～ 终点`（精确到分钟）。
  - 加 `--offline` 时不发起任何网络请求，也绝不写入状态文件；只读取 `--cycle-start`、环境变量或已有状态文件。

## 口径说明（重要）

1. **Token 数 ≠ 账单扣费**：Token 数据来自本地 `wire.jsonl` 记录的模型处理量，其中大头通常是缓存命中（`inputCacheRead`）。缓存读取的计费权重远低于新输入 token，因此“今日消耗 5500 万 token”不等于扣了 5500 万计费额度。
2. **剩余额度是官方额度点数**：`totalQuota` 返回的是 Kimi 会员/订阅的额度窗口百分比（例如 100 点里剩 98 点），与 token 数不是线性换算关系。
3. **数据隐私**：所有 token 统计均在本地完成，不会上传会话日志；查询剩余额度时仅在内存中读取本机 `config.toml` 里的 `api_key` 作为请求头调用 Kimi 官方接口，不会把 key 打印到终端、写进 HTML 或传给任何第三方。

## 目录结构

```text
kimi-work-usage/
├── kimi.plugin.json                      # 插件清单
├── icon.png                              # 插件图标
├── locales/en-US.json                    # 英文文案
├── commands/usage.md                     # 斜杠命令 /kimi-work-usage:usage
└── skills/kimi-work-usage/
    ├── SKILL.md                          # 技能说明与触发规则
    └── scripts/usage_stats.py            # 核心统计脚本（纯标准库）
```

## 开发与贡献

所有代码改动请通过分支与 Pull Request 提交，不要直接推送到 `main`。PR 会自动运行 CI（插件结构自检与离线冒烟测试，测试不访问外网、不读取真实会话数据）。本地也可直接运行：

```bash
python3 tests/smoke_test.py
```

## License

MIT License
