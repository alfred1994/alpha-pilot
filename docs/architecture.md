# 架构

AlphaPilot 由三块互相独立的部分组成，共用一套代码仓库、部署和看板：

| 部分 | 进程 | 账本 |
| --- | --- | --- |
| A 股 AI 交易员 | `alpha-pilot-agent`（长驻） | `data/ai_agent.db`、`data/ai_agent_state/` |
| 用户工作台（多市场模拟账户） | `alpha-pilot-workspace-runner`、`-observer` | `data/workspace.sqlite3` |
| 体彩 NBA 纸面验证 | `alpha-pilot-lottery-*`（定时） | `data/lottery.db` |

2026-12-25 之前还有一条“规则打分 + LLM 否决”的交易线和一批旁路实验（因子、ML、ETF、Laya、Vibe）。它们没有稳定跑赢沪深300，已经整体删除；最后一版在标签 `legacy-final-20261225`。

## A 股数据流

```text
同花顺 Fuyao ──► data/adjusted_daily.py ──► adjusted_daily.db   复权日线（2018 起，全市场）
             └─► data/valuations.py     ──► valuations.db       PE / PB / ROE / 净利同比
Baostock     ──► data/industry_map.py   ──► industry_map.json   行业分类；交易日历
腾讯 / 新浪   ──► data/realtime.py、kt_realtime.py               盘中行情（只在内存里）
                                   │
                                   ▼
              agent/market.py → observation.py → llm.py → guardrails.py → engine.py
                                                                             │
                              execution/paper_account.py ◄───────────────────┘
                                   │
                                   ▼
              ai_agent.db ──► web/routers/agent.py（只读） ──► 看板
                         └─► agent/monitor.py ──► Telegram
```

- 日线与估值只在盘后写入，盘中只读；数据同步失败不影响盘中交易，但健康检查会报警。
- 同花顺需要 `HITHINK_ENABLED=1` 和 `HITHINK_FINANCE_API_KEY`。财报接口约每秒 1 次，所以每次同步最多刷新 400 只，新报告期约两周轮完全市场。
- 一个日线库坏了可以用 `--data-sync --full` 重建。

## 关键约束

- **只有模拟盘**：`BROKER_MODE` 不是 `paper` 时 AI 交易员拒绝启动，`deploy/run.sh` 也会强制设成 `paper`。
- **事实由系统提供**：价格、涨跌、账户数字都由系统计算；模型给出的成交价在解析时就被丢弃。
- **护栏只拒绝或裁剪**：`agent/guardrails.py` 是纯函数，不替模型做决定。
- **不重复下单**：每轮决策有唯一编号，下单前先占位；重启时对账，不重放。
- **看板只读**：公开接口只有 GET，返回前统一脱敏；没有控制接口。暂停和恢复只能在服务器上用命令行。

## 定时任务（北京时间）

| 单元 | 时间 | 命令 |
| --- | --- | --- |
| `alpha-pilot-data-sync.timer` | 工作日 18:30、20:30 | `--data-sync` |
| `alpha-pilot-health.timer` | 8:00–23:50 每 10 分钟 | `--health --notify` |
| `alpha-pilot-db-maintenance.timer` | 每天 23:40 | `--db-maintenance` |
| `alpha-pilot-lottery-picks.timer` | 每天 16:00 | `--lottery-picks` |
| `alpha-pilot-lottery-capture.timer` | 每半小时（15 点档除外） | `--lottery-capture` |

所有单元都通过 `deploy/run.sh` 启动：加载 `~/.hermes/.env`，再执行 `.venv/bin/python main.py …`。日志在 `journalctl --user -u <单元名>`。
