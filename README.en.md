# AlphaPilot

[中文](README.md) | English

A large language model runs its own paper account in China A-shares: it writes its own stock screens, decides what to buy and sell and how much, sets its own stop-loss and take-profit, and reviews itself after the close. The system supplies real quotes, fills orders under market rules, blocks instructions that break the limits, and records every step in public.

> Paper trading only. There is no real-money order path. Not investment advice, see [DISCLAIMER.md](DISCLAIMER.md).

Public read-only dashboard: <https://alphapilot.pp.ua>

## How it works

| When (Beijing time) | What |
| --- | --- |
| 18:30 / 20:30 | `data-sync`: daily bars, valuations, financials and industries for the whole market |
| 09:35 to 14:35 | Eight scheduled rounds a day, plus rounds triggered by sharp index or holding moves. Each round: look at the account and market, write screens, read the matches, decide, pass the guardrails, fill at system quotes |
| Every minute | Check each holding against its own stop-loss and take-profit |
| 15:05 / 15:30 | Closing snapshot, then a review. A lesson reaches the next day's prompt only if it held up in both 2018-2021 and 2022-2024 |
| Every 10 minutes | `health`: stale data, a dead trader, repeated rejections or unusual token use go to Telegram |
| 23:40 | Backups of the three ledgers, seven copies each |

Default limits: 5 names, 20% per name, 40% per industry. Buying stops for the day after a 6% loss; total exposure is capped at 50% after a 15% drawdown.
Rules, prompt structure and troubleshooting are in [docs/ai-agent.md](docs/ai-agent.md) (Chinese).

## Layout

| Path | Contents |
| --- | --- |
| `agent/` | The AI trader: observation, screening, decisions, guardrails, execution, review, lesson checks, health |
| `data/` | Quotes, daily bars, valuations, industries, post-close sync, ledger backups |
| `execution/` | Paper account (cash, positions, T+1, fees, trades) |
| `scheduler/` | Trading calendar, pause switch, Telegram, state-file locks |
| `web/` | Read-only dashboard and API; optional customer workspace |
| `services/` | Multi-market paper accounts behind the workspace |
| `lottery/` | NBA sports-lottery paper validation |
| `deploy/` | systemd units and the launcher script |

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp env.example .env        # set DEEPSEEK_API_KEY; the HiThink key enables daily-bar updates
set -a; . ./.env; set +a

python main.py --data-sync --full       # first full build of the daily-bar database, slow
python main.py --ai-agent-dry-run       # one round without fills
AGENT_ENABLED=1 python main.py --ai-agent
python main.py --web                    # http://127.0.0.1:8000
```

`python main.py --help` lists the other commands (pause and resume, health, backups, review re-runs, lottery jobs).

## Tests

```bash
python3 -m compileall -q agent data execution lottery scheduler services web main.py config.py tests
python3 scripts/run_tests.py
```

All tests are offline.

## Deployment

Pushing `main` runs CI and then deploys over SSH. See [docs/hermes-github-actions-deploy.md](docs/hermes-github-actions-deploy.md) for steps, checks and rollback.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Apache-2.0, see [LICENSE](LICENSE).
