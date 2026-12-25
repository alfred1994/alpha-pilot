# AGENTS.md

Guidance for AI coding agents working on AlphaPilot.

AlphaPilot is a paper-trading system in which an LLM runs its own A-share account.
`agent/` is the only trading engine; see `docs/architecture.md` for the data flow and
`docs/ai-agent.md` for rules and prompts. Keep changes conservative, observable, and
safe by default.

## Core Principles

- Preserve `BROKER_MODE=paper` as the default documented mode.
- Do not introduce real-money execution paths without explicit design review.
- Do not commit secrets, runtime databases, logs, private server details, or account
  snapshots.
- Keep the public dashboard read-only in production.
- Prefer standard SDKs and maintained ecosystem packages over custom infrastructure.
- Keep implementation style consistent with the existing Python modules and tests.
- Add or update tests when changing trading decisions, scheduler behavior, risk,
  persistence, web security, or deployment contracts.

## Useful Local Commands

```bash
python3 -m compileall -q agent data execution lottery scheduler services web main.py config.py tests
python3 scripts/run_tests.py            # every offline test
python3 tests/test_ai_agent.py          # decisions, guardrails, fills
python3 tests/test_web_dashboard.py     # public API is read-only and redacted
```

Some checks require market-data or LLM credentials. If a test cannot run locally,
record the reason and the residual risk.

## Web and Security Notes

Production web mode should use:

```bash
ALPHAPILOT_ENV=production
BROKER_MODE=paper
```

The production dashboard must not expose:

- control buttons
- control tokens
- raw environment variables
- internal file paths
- raw tracebacks
- shell repair commands
- broker credentials

There are no control APIs. Pausing and resuming the trader is a server-side command
(`main.py --pause` / `--resume`); keep it that way.

## Documentation Expectations

User-facing behavior changes should update README or `docs/`. Risky operational
changes should mention rollback and verification steps.

## Git Hygiene

- Pushing `main` deploys to production and restarts the trader: merge after the close.
- Keep commits focused.
- Do not rewrite unrelated user changes.
- Do not remove safety checks or redaction layers to make a test pass.
- Avoid committing generated runtime files under `data/`, `logs/`, or `.codex/`.
