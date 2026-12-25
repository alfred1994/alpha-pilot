# Security Policy

AlphaPilot is a research and paper-trading project. Treat every deployment as a
financial automation system and keep the public web surface read-only by default.

## Supported Versions

Security fixes are currently handled on the default branch after the repository is
public. Until formal releases exist, use the latest `main` commit.

## Reporting a Vulnerability

Please open a private security advisory on GitHub or contact the maintainer through
the repository owner profile. Do not disclose exploitable issues publicly before a
fix is available.

Useful reports include:

- affected commit or version
- reproduction steps
- whether credentials, trading control, or account data can be exposed
- logs with secrets redacted
- suggested fix, if available

## Secret Handling

Never commit real credentials or runtime state. In particular, keep these out of
Git:

- `.env` and `.env.*`
- market-data API keys
- LLM API keys
- Telegram bot tokens and chat IDs
- GitHub tokens
- SSH keys
- broker credentials
- `data/*.db`
- `data/*.json`
- `logs/`

The repository includes `env.example` only as a blank template.

Before making a private fork public, scan history with tools such as `gitleaks`,
`trufflehog`, or GitHub secret scanning.

## Web Dashboard Safety

Production web mode is expected to use:

```bash
ALPHAPILOT_ENV=production
ALPHAPILOT_CORS_ORIGINS=https://your-dashboard-domain.example
BROKER_MODE=paper
```

In production mode, AlphaPilot:

- disables `/docs` and `/openapi.json`
- serves only GET endpoints on the public dashboard, redacted before they are returned
- has no control API; pausing the trader is a server-side command
- adds basic browser security headers
- redacts token-like strings, internal paths, shell commands, and tracebacks

The optional customer workspace (`ALPHAPILOT_WORKSPACE_ENABLED=1`) has its own login, CSRF
protection and ledger. It cannot reach the AI trader's account.

## Trading Safety

AlphaPilot defaults to paper trading. The project does not ship a production-ready
real-money broker adapter. Any real-money extension is outside the default safety
boundary and must be reviewed independently.

Use `BROKER_MODE=paper` for demos, public dashboards, and unattended experiments.
