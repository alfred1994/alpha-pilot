# AlphaPilot

中文 | [English](README.en.md)

让大模型自己管理一个 A 股模拟账户：自己写选股条件、自己决定买卖和仓位、自己定止损止盈，收盘后自己复盘。系统只负责提供真实行情、按规则撮合、拦下违规指令，并把每一步公开记录下来。

> 只有模拟盘，没有任何真实下单路径。不构成投资建议，见 [DISCLAIMER.md](DISCLAIMER.md)。

公开只读看板：<https://alphapilot.pp.ua>

## 它怎么工作

```text
18:30 / 20:30  data-sync     全市场日线、估值、财报、行业
      │
09:35 → 14:35  AI 交易员      每天 8 个定时时段，加上行情异动触发
      │          1. 看账户、持仓、大盘、行业
      │          2. 自己写筛选条件，系统在约 4,600 只股票上执行
      │          3. 看命中股票的明细，决定买 / 卖 / 持有与退出计划
      │          4. 护栏检查 → 按系统行情撮合到模拟账户
      │        每分钟检查一次止损 / 止盈
15:05          收盘快照
15:30          复盘：写经验；经验通过两段历史验证才会进入第二天的提示词
每 10 分钟      health        数据过期、AI 掉线、连续拒单、token 异常 → Telegram
23:40          db-maintenance 三个账本备份，各留 7 份
```

默认约束：最多 5 只股票、每只不超过 20%、同一行业不超过 40%；当天亏 6% 停止买入；从最高点回撤 15% 后总仓位上限降到 50%。
详细规则、提示词结构和排查方法见 [docs/ai-agent.md](docs/ai-agent.md)。

## 目录

| 目录 | 内容 |
| --- | --- |
| `agent/` | AI 交易员：观察、筛选、决策、护栏、成交、复盘、经验验证、健康检查 |
| `data/` | 行情与日线、估值、行业数据，盘后同步，账本备份 |
| `execution/` | 模拟账户（现金、持仓、T+1、费用、成交记录） |
| `scheduler/` | 交易日历、暂停开关、Telegram、状态文件锁 |
| `web/` | 只读看板与接口；可选的用户工作台 |
| `services/` | 用户工作台的多市场模拟账户（见 [docs/customer-workspace.md](docs/customer-workspace.md)） |
| `lottery/` | 体彩 NBA 纸面验证（见 [docs/lottery-nba.md](docs/lottery-nba.md)） |
| `deploy/` | systemd 单元与启动脚本 |

整体结构与数据流见 [docs/architecture.md](docs/architecture.md)。

## 快速开始

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp env.example .env        # 填 DEEPSEEK_API_KEY；想自动更新日线还要填同花顺 key
set -a; . ./.env; set +a

python main.py --data-sync --full       # 首次建立全市场日线库，较慢
python main.py --ai-agent-dry-run       # 跑一轮决策，不成交
AGENT_ENABLED=1 python main.py --ai-agent
python main.py --web                    # http://127.0.0.1:8000
```

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `--ai-agent` / `--ai-agent-once` / `--ai-agent-dry-run` | 长驻运行 / 单轮 / 只演练不成交 |
| `--ai-agent-reflect [--date YYYY-MM-DD]` | 补跑某天的复盘 |
| `--pause --reason "原因"` / `--resume` | 暂停 / 恢复 AI 交易（暂停期间不调模型，也不执行退出计划） |
| `--data-sync [--full]` | 盘后更新数据 |
| `--health [--notify]` | 健康检查；`--notify` 会发 Telegram |
| `--db-maintenance` | 备份账本 |
| `--web --host --port` | 看板 |
| `--lottery-picks` / `--lottery-capture` / `--lottery-train` | 体彩纸面任务 |

## 测试

```bash
python3 -m compileall -q agent data execution lottery scheduler services web main.py config.py tests
python3 scripts/run_tests.py
```

测试全部离线：假行情、假模型输出，成交走临时目录里的真实模拟账户。

## 部署

推送 `main` → CI → 通过 SSH 部署到服务器。步骤、验证和回滚见 [docs/hermes-github-actions-deploy.md](docs/hermes-github-actions-deploy.md)。

## 贡献与许可

见 [CONTRIBUTING.md](CONTRIBUTING.md)、[SECURITY.md](SECURITY.md)。Apache-2.0，见 [LICENSE](LICENSE)。
