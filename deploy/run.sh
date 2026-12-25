#!/usr/bin/env bash
# systemd 单元的统一入口：加载私密环境，强制纸面模式，再运行项目命令。
set -eo pipefail
cd "$(dirname "$0")/.."
env_file="${HERMES_ENV_FILE:-$HOME/.hermes/.env}"
if [ -f "$env_file" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$env_file"
  set +a
fi
export BROKER_MODE=paper PYTHONUNBUFFERED=1 ALPHAPILOT_ENV="${ALPHAPILOT_ENV:-production}"
exec .venv/bin/python "$@"
