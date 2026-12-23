#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR="${1:-/home/ubuntu/projects/alpha-pilot}"
BRANCH="${2:-main}"
USER_UNITS="${3:-alpha-pilot-auto.service alpha-pilot-auto-restart.timer alpha-pilot-doctor.timer alpha-pilot-report.timer alpha-pilot-status.timer}"
SYSTEM_UNITS="${4:-}"
PYTHON_CMD="${5:-python3}"
RUN_INSTALL_SYSTEMD="${6:-true}"
REPO_URL="${7:-}"
REPO_TOKEN="${8:-}"
RESTART_WEB="${9:-true}"
WEB_HOST="${10:-0.0.0.0}"
WEB_PORT="${11:-8000}"
PUBLIC_ORIGIN="${12:-${HERMES_PUBLIC_ORIGIN:-https://alphapilot.pp.ua}}"
DEPLOY_SHA="${13:-}"
HERMES_ENV_FILE="${HERMES_ENV_FILE:-$HOME/.hermes/.env}"
LEGACY_PROJECT_DIR="${LEGACY_PROJECT_DIR:-$HOME/projects/quant-pilot}"
LEGACY_USER_UNITS="${LEGACY_USER_UNITS:-quant-pilot-auto.service quant-pilot-auto-restart.service quant-pilot-auto-restart.timer quant-pilot-doctor.service quant-pilot-doctor.timer quant-pilot-report.service quant-pilot-report.timer quant-pilot-status.service quant-pilot-status.timer quant-pilot-web.service}"
LEGACY_SYSTEM_UNITS="${LEGACY_SYSTEM_UNITS:-alphapilot-web.service quant-auto.service quant-pilot-web.service}"

log() {
  printf '[deploy-hermes] %s\n' "$*"
}

on_error() {
  status="$?"
  log "ERROR line=${BASH_LINENO[0]:-unknown} status=$status command=${BASH_COMMAND:-unknown}"
  exit "$status"
}

trap on_error ERR

QUIESCED_UNITS=()
DEPLOY_HOLD_OWNED=false
restore_quiesced_units() {
  if [ "$DEPLOY_HOLD_OWNED" = true ]; then
    rm -f "$PROJECT_DIR/data/auto_deploy_hold.json" "$PROJECT_DIR/data/auto_deploy_hold.json.ready"
  fi
  if [ "${#QUIESCED_UNITS[@]}" -gt 0 ]; then
    systemctl --user start "${QUIESCED_UNITS[@]}" || log "failed to restore quiesced units"
  fi
}
trap restore_quiesced_units EXIT

quiesce_auto_before_deploy() {
  [ -d "$PROJECT_DIR/.git" ] || return 0
  for unit in alpha-pilot-doctor.timer alpha-pilot-auto-restart.timer; do
    if systemctl --user is-active --quiet "$unit"; then
      QUIESCED_UNITS+=("$unit")
      systemctl --user stop "$unit"
    fi
  done
  for unit in alpha-pilot-doctor.service alpha-pilot-auto-restart.service; do
    for attempt in $(seq 1 330); do
      state="$(systemctl --user show "$unit" -p ActiveState --value)"
      case "$state" in active|activating|deactivating) sleep 2 ;; *) break ;; esac
    done
    case "$state" in active|activating|deactivating) log "operational job still running; abort deploy"; return 41 ;; esac
  done
  if ! systemctl --user is-active --quiet alpha-pilot-auto.service; then
    return 0
  fi
  # 创建有时限的停靠请求。新版循环只有整个复盘结束后才确认，超时就取消部署。
  hold="$PROJECT_DIR/data/auto_deploy_hold.json"
  if [ -e "$hold" ]; then
    log "another deployment hold exists; abort deploy"
    return 42
  fi
  DEPLOY_HOLD_OWNED=true
  "$PYTHON_CMD" - "$PROJECT_DIR" <<'PY'
import json, os, pathlib, secrets, sys, time
p = pathlib.Path(sys.argv[1])
hold = p / "data/auto_deploy_hold.json"
nonce = secrets.token_hex(16)
with hold.open("x") as f:
    json.dump({"nonce": nonce, "expires_at": time.time() + 720}, f)
modern = "AUTO_DEPLOY_HOLD_FILE" in (p / "scheduler/auto_trader.py").read_text()
deadline = time.monotonic() + 660
while time.monotonic() < deadline:
    try:
        if modern:
            ready = json.loads(pathlib.Path(str(hold) + ".ready").read_text())
            safe = ready.get("nonce") == nonce
        else:
            # 首次升级旧循环：仅在状态明确显示没有执行中的阶段时停止。
            state = json.loads((p / "data/auto_trader_state.json").read_text())
            safe = "active_stage" in state and not state["active_stage"]
        if safe:
            print("[deploy-hermes] auto reached safe cycle boundary", flush=True)
            break
    except (OSError, ValueError):
        pass
    time.sleep(2)
else:
    raise SystemExit("Auto did not reach a safe boundary; deployment cancelled")
PY
  QUIESCED_UNITS+=("alpha-pilot-auto.service")
  systemctl --user stop alpha-pilot-auto.service
}

git_auth() {
  if [ -n "$REPO_TOKEN" ] && [ -n "$REPO_URL" ]; then
    auth="$(printf 'x-access-token:%s' "$REPO_TOKEN" | base64 | tr -d '\n')"
    git -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" "$@"
  else
    git "$@"
  fi
}

copy_if_exists() {
  src="$1"
  dst="$2"
  if [ -e "$src" ]; then
    mkdir -p "$(dirname "$dst")"
    rm -rf "$dst"
    cp -a "$src" "$dst"
    log "preserved runtime path: ${dst#$PROJECT_DIR/}"
  fi
}

restore_runtime_state() {
  backup_dir="$1"
  [ -d "$backup_dir" ] || return 0

  copy_if_exists "$backup_dir/.venv" "$PROJECT_DIR/.venv"
  copy_if_exists "$backup_dir/venv" "$PROJECT_DIR/venv"
  copy_if_exists "$backup_dir/logs" "$PROJECT_DIR/logs"
  copy_if_exists "$backup_dir/data/reviews" "$PROJECT_DIR/data/reviews"

  for runtime_file in \
    data/quant.db \
    data/quant.db-shm \
    data/quant.db-wal \
    data/paper_account.json \
    data/signal_cache.json \
    data/adaptive_state.json \
    data/latest_crash.json \
    data/auto_control.json \
    data/auto_state.json; do
    copy_if_exists "$backup_dir/$runtime_file" "$PROJECT_DIR/$runtime_file"
  done
}

ensure_hermes_web_env() {
  mkdir -p "$(dirname "$HERMES_ENV_FILE")"
  touch "$HERMES_ENV_FILE"
  chmod 600 "$HERMES_ENV_FILE"

  if ! grep -q '^ALPHAPILOT_CONTROL_TOKEN=' "$HERMES_ENV_FILE"; then
    token="$("$VENV_PY" - <<'PY'
import secrets
print(secrets.token_urlsafe(32))
PY
)"
    {
      printf '\n'
      printf 'ALPHAPILOT_CONTROL_TOKEN=%s\n' "$token"
    } >> "$HERMES_ENV_FILE"
    log "generated ALPHAPILOT_CONTROL_TOKEN in $HERMES_ENV_FILE"
  fi

  if ! grep -q '^ALPHAPILOT_ENV=' "$HERMES_ENV_FILE"; then
    printf 'ALPHAPILOT_ENV=production\n' >> "$HERMES_ENV_FILE"
  fi
  if ! grep -q '^PRODUCTION=' "$HERMES_ENV_FILE"; then
    printf 'PRODUCTION=true\n' >> "$HERMES_ENV_FILE"
  fi
  if ! grep -q '^ALPHAPILOT_CORS_ORIGINS=' "$HERMES_ENV_FILE"; then
    printf 'ALPHAPILOT_CORS_ORIGINS=%s\n' "$PUBLIC_ORIGIN" >> "$HERMES_ENV_FILE"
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
  if [ -d "$PROJECT_DIR/.git" ]; then
    return 0
  fi

  if [ -z "$REPO_URL" ]; then
    log "project is not a git repository and repo url is empty: $PROJECT_DIR"
    exit 20
  fi

  parent_dir="$(dirname "$PROJECT_DIR")"
  mkdir -p "$parent_dir"
  backup_dir=""

  if [ -e "$PROJECT_DIR" ]; then
    backup_dir="${PROJECT_DIR}.pre-git.$(date '+%Y%m%d%H%M%S')"
    log "move existing non-git project to $backup_dir"
    mv "$PROJECT_DIR" "$backup_dir"
  elif [ "$LEGACY_PROJECT_DIR" != "$PROJECT_DIR" ] && [ -d "$LEGACY_PROJECT_DIR" ]; then
    backup_dir="$LEGACY_PROJECT_DIR"
    log "preserve runtime state from legacy project dir: $backup_dir"
  fi

  log "clone $REPO_URL to $PROJECT_DIR"
  git_auth clone --branch "$BRANCH" --single-branch "$REPO_URL" "$PROJECT_DIR"
  restore_runtime_state "$backup_dir"
}

reset_git_worktree_for_deploy() {
  if [ -n "$REPO_URL" ]; then
    git remote set-url origin "$REPO_URL" || true
  fi

  # Generated task scripts are tracked templates, but deploy regenerates them with
  # server-specific paths. Discard those local template changes before checkout.
  if ! git diff --quiet || ! git diff --cached --quiet; then
    log "discard local tracked changes before deploy checkout"
    git reset --hard HEAD
  fi
}

restart_user_units() {
  systemctl --user daemon-reload
  for unit in $USER_UNITS; do
    if systemctl --user list-unit-files "$unit" --no-pager 2>/dev/null | grep -q "$unit"; then
      log "restart user unit: $unit"
      systemctl --user restart "$unit"
    else
      log "skip missing user unit: $unit"
    fi
  done

  if systemctl --user is-active --quiet alpha-pilot-agent.service 2>/dev/null; then
    log "restart active opt-in unit: alpha-pilot-agent.service"
    systemctl --user restart alpha-pilot-agent.service
  fi
}

restart_system_units() {
  if [ -z "$SYSTEM_UNITS" ]; then
    return 0
  fi

  for unit in $SYSTEM_UNITS; do
    if systemctl list-unit-files "$unit" --no-pager 2>/dev/null | grep -q "$unit"; then
      log "restart system unit: $unit"
      sudo -n systemctl restart "$unit"
    else
      log "skip missing system unit: $unit"
    fi
  done
}

stop_legacy_system_units() {
  if [ -z "$LEGACY_SYSTEM_UNITS" ]; then
    return 0
  fi

  for unit in $LEGACY_SYSTEM_UNITS; do
    if systemctl list-unit-files "$unit" --no-pager 2>/dev/null | grep -q "$unit"; then
      log "disable legacy system unit: $unit"
      sudo -n systemctl disable --now "$unit" 2>/dev/null || true
    fi
  done
}

stop_legacy_user_units() {
  if [ -z "$LEGACY_USER_UNITS" ]; then
    return 0
  fi

  systemctl --user daemon-reload || true
  for unit in $LEGACY_USER_UNITS; do
    if systemctl --user list-unit-files "$unit" --no-pager 2>/dev/null | grep -q "$unit" \
      || systemctl --user status "$unit" >/dev/null 2>&1; then
      log "disable legacy user unit: $unit"
      systemctl --user disable --now "$unit" 2>/dev/null || systemctl --user stop "$unit" 2>/dev/null || true
    fi
  done
}

stop_stale_auto_processes() {
  log "stop stale auto driver processes before systemd restart"
  pkill -u "$(id -u)" -f "main.py --auto" 2>/dev/null || true
  pkill -u "$(id -u)" -f "main.py --web" 2>/dev/null || true
}

restart_web_process() {
  if [ "$RESTART_WEB" != "true" ]; then
    log "skip web dashboard restart"
    return 0
  fi

  log "restart web dashboard on ${WEB_HOST}:${WEB_PORT}"
  systemctl --user stop alpha-pilot-web.service 2>/dev/null || true
  pkill -u "$(id -u)" -f "main.py --web" 2>/dev/null || true
  sleep 1

  if command -v systemd-run >/dev/null 2>&1; then
    web_cmd="cd '$PROJECT_DIR' && set -a && [ -f '$HERMES_ENV_FILE' ] && . '$HERMES_ENV_FILE'; set +a; export BROKER_MODE=paper PYTHONUNBUFFERED=1 ALPHAPILOT_ENV=\"\${ALPHAPILOT_ENV:-production}\" ENV=\"\${ENV:-production}\" PRODUCTION=\"\${PRODUCTION:-true}\"; exec '$VENV_PY' main.py --web --host '$WEB_HOST' --port '$WEB_PORT'"
    systemd-run --user \
      --unit=alpha-pilot-web \
      --collect \
      --working-directory="$PROJECT_DIR" \
      --setenv=BROKER_MODE=paper \
      --setenv=PYTHONUNBUFFERED=1 \
      /usr/bin/env bash -lc "$web_cmd"
  else
    (
      set -a
      [ -f "$HERMES_ENV_FILE" ] && . "$HERMES_ENV_FILE"
      set +a
      export BROKER_MODE=paper PYTHONUNBUFFERED=1
      export ALPHAPILOT_ENV="${ALPHAPILOT_ENV:-production}"
      export ENV="${ENV:-production}"
      export PRODUCTION="${PRODUCTION:-true}"
      nohup "$VENV_PY" main.py --web --host "$WEB_HOST" --port "$WEB_PORT" >> logs/web.log 2>&1 &
    )
  fi

  for attempt in $(seq 1 20); do
    if curl -fsS --max-time 3 "http://127.0.0.1:${WEB_PORT}/" >/dev/null; then
      log "web dashboard is accepting requests"
      return 0
    fi
    log "waiting for web dashboard (${attempt}/20)"
    sleep 1
  done

  log "web dashboard did not become ready"
  return 30
}

ensure_swap
quiesce_auto_before_deploy
prepare_git_repository

cd "$PROJECT_DIR"
mkdir -p logs

log "deploy branch $BRANCH in $PROJECT_DIR${DEPLOY_SHA:+ at $DEPLOY_SHA}"
reset_git_worktree_for_deploy
if [ -n "$DEPLOY_SHA" ]; then
  git_auth fetch --prune origin "$DEPLOY_SHA"
  git checkout -f --detach "$DEPLOY_SHA"
  git reset --hard "$DEPLOY_SHA"
else
  git_auth fetch --prune origin "$BRANCH"
  git checkout -f -B "$BRANCH" "origin/$BRANCH"
  git reset --hard "origin/$BRANCH"
fi

if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
  VENV_PY="$PROJECT_DIR/.venv/bin/python"
elif [ -x "$PROJECT_DIR/venv/bin/python" ]; then
  VENV_PY="$PROJECT_DIR/venv/bin/python"
else
  log "create .venv"
  "$PYTHON_CMD" -m venv "$PROJECT_DIR/.venv"
  VENV_PY="$PROJECT_DIR/.venv/bin/python"
fi

log "install python dependencies"
"$VENV_PY" -m pip install \
  --disable-pip-version-check \
  --no-input \
  --retries 3 \
  --timeout 30 \
  -r requirements.txt

log "compile python modules"
"$VENV_PY" -m compileall -q main.py config.py agent data execution review risk scheduler signals strategy web

if [ "$RUN_INSTALL_SYSTEMD" = "true" ]; then
  log "regenerate linux tasks"
  "$VENV_PY" main.py --linux-tasks --python-cmd "$VENV_PY"
  log "install systemd user units"
  bash data/linux_tasks/install_systemd_user.sh
else
  log "skip linux task regeneration and installer"
fi

ensure_hermes_web_env
stop_legacy_user_units
stop_legacy_system_units
stop_stale_auto_processes
restart_user_units
restart_system_units
restart_web_process

log "write agent status snapshot"
"$VENV_PY" main.py --agent-status > logs/deploy_agent_status.json

log "health check"
"$VENV_PY" main.py --health

log "deployment complete"
