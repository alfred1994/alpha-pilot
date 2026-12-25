#!/usr/bin/env bash
# 在服务器上更新代码、依赖与 systemd 单元，重启服务并做健康检查。由 deploy-hermes.yml 通过 SSH 执行。
set -Eeuo pipefail

PROJECT_DIR="${1:-/home/ubuntu/projects/alpha-pilot}"
BRANCH="${2:-main}"
PYTHON_CMD="${3:-python3}"
REPO_URL="${4:-}"
REPO_TOKEN="${5:-}"
WEB_HOST="${6:-127.0.0.1}"
WEB_PORT="${7:-8000}"
PUBLIC_ORIGIN="${8:-https://alphapilot.pp.ua}"
DEPLOY_SHA="${9:-}"
HERMES_ENV_FILE="${HERMES_ENV_FILE:-$HOME/.hermes/.env}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICES="agent web workspace-runner workspace-observer"
# 旧规则交易线与旧实验的单元；仍留在服务器上会被各自的定时器重新拉起，必须逐个停用并删除文件
RETIRED_UNITS="auto auto-restart doctor report status research pooled-ml style-shadow evidence-input laya laya-text"

log() {
  printf '[deploy-hermes] %s\n' "$*"
}

on_error() {
  status="$?"
  log "ERROR line=${BASH_LINENO[0]:-unknown} status=$status command=${BASH_COMMAND:-unknown}"
  exit "$status"
}

trap on_error ERR

git_auth() {
  if [ -n "$REPO_TOKEN" ] && [ -n "$REPO_URL" ]; then
    auth="$(printf 'x-access-token:%s' "$REPO_TOKEN" | base64 | tr -d '\n')"
    git -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" "$@"
  else
    git "$@"
  fi
}

ensure_swap() {
  # 4GiB swap 仅作为内存尖峰的OOM安全垫（模型训练/浏览器/批量回测），
  # 不作为正常计算内存：swappiness 压低到 10。
  local swap_total_mb
  swap_total_mb="$(awk '/^SwapTotal:/ {print int($2/1024)}' /proc/meminfo)"
  if [ "${swap_total_mb:-0}" -ge 4096 ]; then
    log "swap sufficient: ${swap_total_mb}MiB"
    return 0
  fi
  log "ensuring 4GiB swapfile (current ${swap_total_mb:-0}MiB)"
  local swapfile_bytes
  swapfile_bytes="$(sudo -n stat -c '%s' /swapfile 2>/dev/null || echo 0)"
  if [ ! -f /swapfile ] || [ "${swapfile_bytes:-0}" -lt 4294967296 ]; then
    sudo -n rm -f /swapfile
    sudo -n fallocate -l 4G /swapfile || sudo -n dd if=/dev/zero of=/swapfile bs=1M count=4096 status=none
    sudo -n chmod 600 /swapfile
    sudo -n mkswap /swapfile >/dev/null
  fi
  sudo -n swapon /swapfile 2>/dev/null || true
  if ! sudo -n grep -q '^/swapfile ' /etc/fstab; then
    printf '/swapfile none swap sw 0 0\n' | sudo -n tee -a /etc/fstab >/dev/null
  fi
  sudo -n sysctl -w vm.swappiness=10 >/dev/null
  if ! sudo -n grep -q '^vm.swappiness=' /etc/sysctl.conf; then
    printf 'vm.swappiness=10\n' | sudo -n tee -a /etc/sysctl.conf >/dev/null
  fi
  log "swap active: $(awk '/^SwapTotal:/ {print int($2/1024)}' /proc/meminfo)MiB, swappiness=10"
}

prepare_git_repository() {
  [ -d "$PROJECT_DIR/.git" ] && return 0
  if [ -z "$REPO_URL" ] || [ -e "$PROJECT_DIR" ]; then
    log "not a git repository (or repo url is empty): $PROJECT_DIR"
    exit 20
  fi
  mkdir -p "$(dirname "$PROJECT_DIR")"
  git_auth clone --branch "$BRANCH" --single-branch "$REPO_URL" "$PROJECT_DIR"
}

ensure_web_env() {
  mkdir -p "$(dirname "$HERMES_ENV_FILE")"
  touch "$HERMES_ENV_FILE"
  chmod 600 "$HERMES_ENV_FILE"
  for line in ALPHAPILOT_ENV=production PRODUCTION=true "ALPHAPILOT_CORS_ORIGINS=$PUBLIC_ORIGIN"; do
    grep -q "^${line%%=*}=" "$HERMES_ENV_FILE" || printf '%s\n' "$line" >> "$HERMES_ENV_FILE"
  done
}

retire_old_units() {
  for name in $RETIRED_UNITS; do
    for unit in "alpha-pilot-$name.timer" "alpha-pilot-$name.service"; do
      if [ -e "$UNIT_DIR/$unit" ]; then
        log "retire $unit"
        systemctl --user disable --now "$unit" || log "could not stop $unit"
        rm -f "$UNIT_DIR/$unit"
      fi
    done
  done
}

install_units() {
  mkdir -p "$UNIT_DIR"
  for source in deploy/systemd/alpha-pilot-*; do
    sed -e "s|@PROJECT_DIR@|$PROJECT_DIR|g" -e "s|@WEB_HOST@|$WEB_HOST|g" -e "s|@WEB_PORT@|$WEB_PORT|g" "$source" > "$UNIT_DIR/$(basename "$source")"
  done
  systemctl --user daemon-reload
  for timer in deploy/systemd/*.timer; do
    systemctl --user enable --now "$(basename "$timer")"
  done
}

restart_services() {
  systemctl --user stop alpha-pilot-web.service 2>/dev/null || true   # 旧版看板是 systemd-run 临时单元，停掉后才会加载正式单元文件
  systemctl --user daemon-reload
  for name in $SERVICES; do
    log "restart alpha-pilot-$name.service"
    systemctl --user enable "alpha-pilot-$name.service"
    systemctl --user restart "alpha-pilot-$name.service"
  done
}

wait_for_web() {
  for attempt in $(seq 1 20); do
    if curl -fsS --max-time 5 "http://127.0.0.1:$WEB_PORT/api/status" >/dev/null; then
      log "web dashboard is accepting requests"
      return 0
    fi
    log "waiting for web dashboard ($attempt/20)"
    sleep 2
  done
  log "web dashboard did not become ready"
  return 30
}

ensure_swap
prepare_git_repository
cd "$PROJECT_DIR"

log "deploy branch $BRANCH in $PROJECT_DIR${DEPLOY_SHA:+ at $DEPLOY_SHA}"
[ -z "$REPO_URL" ] || git remote set-url origin "$REPO_URL"
if [ -n "$DEPLOY_SHA" ]; then
  git_auth fetch --prune origin "$DEPLOY_SHA"
  git checkout -f --detach "$DEPLOY_SHA"
else
  git_auth fetch --prune origin "$BRANCH"
  git checkout -f -B "$BRANCH" "origin/$BRANCH"
fi

[ -x .venv/bin/python ] || "$PYTHON_CMD" -m venv .venv
log "install python dependencies"
.venv/bin/python -m pip install --disable-pip-version-check --no-input --retries 3 --timeout 30 -r requirements.txt
log "compile python modules"
.venv/bin/python -m compileall -q main.py config.py agent data execution lottery scheduler services web

ensure_web_env
retire_old_units
install_units
restart_services
wait_for_web

log "health report (informational)"
bash deploy/run.sh main.py --health || log "health check reported problems, see above"
log "deployment complete"
