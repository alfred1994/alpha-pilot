"""
Linux/Hermes无人值守任务脚本生成器
====================================================================
为Ubuntu上的Hermes Agent生成一组 systemd --user 脚本和单元：
  - run_auto.sh: 启动自动盯盘长驻循环
  - restart_auto.sh: Watchdog发现运行态故障时重启Auto service
  - run_doctor.sh: 执行Watchdog巡检、自愈和闭环修复
  - run_report.sh: 生成最近N天试运行报告
  - run_status.sh: 生成一页式运维状态
  - run_research_sync.sh: 盘后宽股票池研究数据增量同步
  - run_pooled_ml.sh: 盘后训练 pooled ML 影子模型
  - run_db_maintenance.sh: 每日数据库维护（备份/巡检/清理）
  - run_laya_text.sh: 盘后 Laya 财经文本情绪评分（须当天跑）
  - run_style_shadow.sh: 盘后等比复权日线同步 + 风格池/因子分影子记录
  - run_lottery_picks.sh / run_lottery_capture.sh: 体彩 NBA 纸面出单 / 收盘线与比分采集结算
  - run_ai_agent.sh: AI 自主交易员（独立纸面账户，需 AGENT_ENABLED=1；单元默认只安装不启用，见 docs/ai-agent.md）
  - install_systemd_user.sh: 安装并启用用户级systemd服务/定时器
  - uninstall_systemd_user.sh: 停用并删除用户级systemd服务/定时器

脚本默认 source ~/.hermes/.env，并强制 BROKER_MODE=paper。
====================================================================
"""
import os
import posixpath
import re
import stat
import subprocess
from dataclasses import dataclass
from typing import Callable, Dict, List

from config import BASE_DIR, DATA_DIR
from scheduler.windows_tasks import UnattendedItem


DEFAULT_OUTPUT_DIR = os.path.join(DATA_DIR, "linux_tasks")
DEFAULT_SERVICE_PREFIX = "alpha-pilot"
SCRIPT_KEYS = [
    "run_auto",
    "restart_auto",
    "run_doctor",
    "run_report",
    "run_status",
    "run_closure_repair",
    "run_research_sync",
    "run_pooled_ml",
    "run_db_maintenance",
    "run_laya_text",
    "run_style_shadow",
    "run_lottery_picks",
    "run_lottery_capture",
    "install",
    "uninstall",
]
SERVICE_KEYS = [
    "auto_service",
    "auto_restart_service",
    "auto_restart_timer",
    "doctor_service",
    "doctor_timer",
    "report_service",
    "report_timer",
    "status_service",
    "status_timer",
    "research_service",
    "research_timer",
    "pooled_ml_service",
    "pooled_ml_timer",
    "maintenance_service",
    "maintenance_timer",
    "laya_text_service",
    "laya_text_timer",
    "style_shadow_service",
    "style_shadow_timer",
    "lottery_picks_service",
    "lottery_picks_timer",
    "lottery_capture_service",
    "lottery_capture_timer",
]
LOG_NAMES = {
    "Auto": "auto.log",
    "Auto-Restart": "auto_restart.log",
    "Doctor": "doctor.log",
    "Report": "ai_report.log",
    "Status": "ops_status.log",
    "Research": "research_sync.log",
    "PooledML": "pooled_ml.log",
    "Maintenance": "db_maintenance.log",
    "LayaText": "laya_text.log",
    "StyleShadow": "style_shadow.log",
    "LotteryPicks": "lottery_picks.log",
    "LotteryCapture": "lottery_capture.log",
}


@dataclass
class LinuxTaskConfig:
    """Linux systemd用户级任务配置"""
    project_dir: str
    output_dir: str = DEFAULT_OUTPUT_DIR
    python_cmd: str = "python3"
    service_prefix: str = DEFAULT_SERVICE_PREFIX
    report_days: int = 5
    hermes_env_file: str = "$HOME/.hermes/.env"
    report_time: str = "15:40"
    status_time: str = "15:50"
    laya_text_time: str = "16:05"


def _sh_quote(value: str) -> str:
    """Shell单引号转义"""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _is_posix_abs_path(value: str) -> bool:
    """判断是否为Linux绝对路径，避免Windows本地生成时改写为D盘路径"""
    text = str(value or "")
    return text.startswith("/") and not re.match(r"^[A-Za-z]:", text)


def _normalize_project_dir(project_dir: str) -> str:
    """规范项目目录，保留传入的Linux目标路径"""
    if not project_dir:
        return os.path.abspath(os.getcwd())
    if _is_posix_abs_path(project_dir):
        return posixpath.normpath(project_dir)
    return os.path.abspath(project_dir)


def _join_target_path(base: str, *parts: str) -> str:
    """按目标平台拼接脚本内路径"""
    if _is_posix_abs_path(base):
        return posixpath.join(base, *parts)
    return os.path.join(base, *parts)


def _resolve_target_output_dir(project_dir: str, output_dir: str) -> str:
    """计算脚本安装到Linux服务器后的目标目录"""
    if not _is_posix_abs_path(project_dir):
        return output_dir
    if _is_posix_abs_path(output_dir):
        return posixpath.normpath(output_dir)
    try:
        rel = os.path.relpath(output_dir, BASE_DIR)
    except ValueError:
        rel = os.path.basename(output_dir)
    if rel.startswith("..") or os.path.isabs(rel):
        rel = os.path.basename(output_dir)
    rel_parts = [part for part in re.split(r"[\\/]+", rel) if part and part != "."]
    return posixpath.join(project_dir, *rel_parts)


def _unit_name(prefix: str, name: str, suffix: str = "service") -> str:
    """生成systemd unit名称"""
    safe_prefix = re.sub(r"[^A-Za-z0-9_.@-]+", "-", prefix.strip() or DEFAULT_SERVICE_PREFIX)
    return f"{safe_prefix}-{name}.{suffix}"


def _venv_activation_block() -> str:
    """生成兼容服务器历史venv和README推荐.venv的激活逻辑"""
    return """# 激活虚拟环境（兼容历史venv和README推荐.venv）
if [ -f "venv/bin/activate" ]; then
  source venv/bin/activate
elif [ -f ".venv/bin/activate" ]; then
  source .venv/bin/activate
fi
"""


def _stale_lock_cleanup_block() -> str:
    """生成自动盘残留锁清理逻辑"""
    return """# 清理残留锁文件（pid不存在则删除）
LOCK_FILE="$PROJECT_DIR/data/auto_trader.lock"
if [ -f "$LOCK_FILE" ]; then
  lock_pid=$($PYTHON_CMD -c "import json,sys; d=json.load(open(sys.argv[1])); print(d.get('pid',''))" "$LOCK_FILE" 2>/dev/null || true)
  if [ -n "$lock_pid" ] && ! kill -0 "$lock_pid" 2>/dev/null; then
    echo "清理残留锁文件 (pid=$lock_pid 已不存在)" >> "$LOG_FILE"
    rm -f "$LOCK_FILE"
  fi
fi
"""


def _runner_script(project_dir: str, python_cmd: str, args: str,
                   log_name: str, hermes_env_file: str = "$HOME/.hermes/.env",
                   timeout_seconds: int = 0,
                   tolerate_failure: bool = False,
                   cleanup_stale_lock: bool = False,
                   then_args: str = "",
                   then_timeout_seconds: int = 0) -> str:
    """生成Linux运行脚本；then_args 非空时在首个命令成功后串行执行第二个命令"""
    log_path = _join_target_path(project_dir, "logs", log_name)

    def _command(cmd_args: str, seconds: int) -> str:
        if seconds:
            return (f"timeout --kill-after=15s {int(seconds)}s "
                    f"$PYTHON_CMD main.py {cmd_args} >> \"$LOG_FILE\" 2>&1")
        return f"$PYTHON_CMD main.py {cmd_args} >> \"$LOG_FILE\" 2>&1"

    command = _command(args, timeout_seconds)
    if then_args:
        command = (f"{command}\nexit_code=$?\nif [ \"$exit_code\" -eq 0 ]; then\n"
                   f"  {_command(then_args, then_timeout_seconds)}\n  exit_code=$?\nfi\n(exit \"$exit_code\")")
    final_exit = "0" if tolerate_failure else "$exit_code"
    cleanup_block = _stale_lock_cleanup_block() if cleanup_stale_lock else ""
    return f"""#!/usr/bin/env bash
set -uo pipefail

PROJECT_DIR={_sh_quote(project_dir)}
PYTHON_CMD={_sh_quote(python_cmd)}
LOG_FILE={_sh_quote(log_path)}
HERMES_ENV_FILE="${{HERMES_ENV_FILE:-{hermes_env_file}}}"

mkdir -p "$(dirname "$LOG_FILE")"
cd "$PROJECT_DIR"

# 日志轮转：单文件超过20MB时保留一个历史副本，避免 auto.log 无限增长。
if [ -f "$LOG_FILE" ]; then
  log_size=$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)
  if [ "$log_size" -gt 20971520 ]; then
    mv -f "$LOG_FILE" "${{LOG_FILE}}.1"
  fi
fi

{_venv_activation_block()}
if [ -f "$HERMES_ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  source "$HERMES_ENV_FILE"
  set +a
fi

export BROKER_MODE=paper
export PYTHONUNBUFFERED=1

{cleanup_block}
stamp="$(date '+%Y-%m-%d %H:%M:%S')"
echo "===== $stamp START {args} =====" >> "$LOG_FILE"
{command}
exit_code=$?
stamp="$(date '+%Y-%m-%d %H:%M:%S')"
echo "===== $stamp END exit=$exit_code =====" >> "$LOG_FILE"
exit {final_exit}
"""


def _restart_auto_script(project_dir: str, python_cmd: str, service_prefix: str,
                         hermes_env_file: str = "$HOME/.hermes/.env") -> str:
    """生成Linux自动盘重启脚本"""
    log_path = _join_target_path(project_dir, "logs", "auto_restart.log")
    auto_unit = _unit_name(service_prefix, "auto")
    return f"""#!/usr/bin/env bash
set -uo pipefail

PROJECT_DIR={_sh_quote(project_dir)}
PYTHON_CMD={_sh_quote(python_cmd)}
AUTO_UNIT={_sh_quote(auto_unit)}
LOG_FILE={_sh_quote(log_path)}
HERMES_ENV_FILE="${{HERMES_ENV_FILE:-{hermes_env_file}}}"

mkdir -p "$(dirname "$LOG_FILE")"
cd "$PROJECT_DIR"

{_venv_activation_block()}
if [ -f "$HERMES_ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  source "$HERMES_ENV_FILE"
  set +a
fi

export BROKER_MODE=paper
export PYTHONUNBUFFERED=1

stamp="$(date '+%Y-%m-%d %H:%M:%S')"
echo "===== $stamp START restart-auto =====" >> "$LOG_FILE"

watchdog_output="$(timeout --kill-after=15s 180s $PYTHON_CMD main.py --watchdog 2>&1)"
watchdog_exit=$?
printf '%s\\n' "$watchdog_output" >> "$LOG_FILE"

if [ "$watchdog_exit" -eq 0 ]; then
  echo "Watchdog OK, no restart needed." >> "$LOG_FILE"
  stamp="$(date '+%Y-%m-%d %H:%M:%S')"
  echo "===== $stamp END exit=0 =====" >> "$LOG_FILE"
  exit 0
fi

if ! printf '%s\\n' "$watchdog_output" | grep -Eq '^[[](CRITICAL|WARN)[]] (自动盘锁|自动循环新鲜度|自动盯盘状态) -'; then
  echo "Watchdog failed but no auto-runtime fault, skip restart." >> "$LOG_FILE"
  stamp="$(date '+%Y-%m-%d %H:%M:%S')"
  echo "===== $stamp END exit=$watchdog_exit =====" >> "$LOG_FILE"
  exit "$watchdog_exit"
fi

echo "Watchdog exit=$watchdog_exit, restarting $AUTO_UNIT" >> "$LOG_FILE"
systemctl --user restart "$AUTO_UNIT" >> "$LOG_FILE" 2>&1
restart_exit=$?
stamp="$(date '+%Y-%m-%d %H:%M:%S')"
echo "===== $stamp END exit=$restart_exit =====" >> "$LOG_FILE"
exit "$restart_exit"
"""


def _service_unit(description: str, script_path: str,
                  restart: bool = False, restart_policy: str = "always") -> str:
    """生成systemd service unit"""
    restart_block = f"\nRestart={restart_policy}\nRestartSec=10" if restart else ""
    return f"""[Unit]
Description={description}
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/env bash {script_path}
Environment=BROKER_MODE=paper
Environment=PYTHONUNBUFFERED=1{restart_block}

[Install]
WantedBy=default.target
"""


def _oneshot_service_unit(description: str, script_path: str,
                          timeout_start_sec: int = 0,
                          resource_limits: bool = False) -> str:
    """生成oneshot systemd service unit"""
    timeout_block = f"TimeoutStartSec={int(timeout_start_sec)}\n" if timeout_start_sec else ""
    resource_block = """
Nice=10
CPUQuota=300%
MemoryMax=8G
IOWeight=50
Environment=OMP_NUM_THREADS=3
Environment=OPENBLAS_NUM_THREADS=3
Environment=MKL_NUM_THREADS=3
""" if resource_limits else ""
    return f"""[Unit]
Description={description}
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash {script_path}
Environment=BROKER_MODE=paper
Environment=PYTHONUNBUFFERED=1
{timeout_block}{resource_block}"""


def _interval_timer_unit(description: str, service_unit: str,
                         boot_sec: str, active_sec: str) -> str:
    """生成间隔触发timer"""
    return f"""[Unit]
Description={description}

[Timer]
OnBootSec={boot_sec}
OnUnitActiveSec={active_sec}
Unit={service_unit}
Persistent=true

[Install]
WantedBy=timers.target
"""


def _calendar_timer_unit(description: str, service_unit: str,
                         calendar: str) -> str:
    """生成日历触发timer"""
    return f"""[Unit]
Description={description}

[Timer]
OnCalendar={calendar}
Unit={service_unit}
Persistent=true

[Install]
WantedBy=timers.target
"""


def _expected_paths(output_dir: str, service_prefix: str = DEFAULT_SERVICE_PREFIX) -> Dict[str, str]:
    """根据输出目录生成路径字典"""
    join = _join_target_path if _is_posix_abs_path(output_dir) else os.path.join
    units_dir = join(output_dir, "systemd_user")
    paths = {
        "run_auto": join(output_dir, "run_auto.sh"),
        "restart_auto": join(output_dir, "restart_auto.sh"),
        "run_doctor": join(output_dir, "run_doctor.sh"),
        "run_report": join(output_dir, "run_report.sh"),
        "run_status": join(output_dir, "run_status.sh"),
        "run_closure_repair": join(output_dir, "run_closure_repair.sh"),
        "run_research_sync": join(output_dir, "run_research_sync.sh"),
        "run_pooled_ml": join(output_dir, "run_pooled_ml.sh"),
        "run_db_maintenance": join(output_dir, "run_db_maintenance.sh"),
        "run_laya_text": join(output_dir, "run_laya_text.sh"),
        "run_style_shadow": join(output_dir, "run_style_shadow.sh"),
        "run_lottery_picks": join(output_dir, "run_lottery_picks.sh"),
        "run_lottery_capture": join(output_dir, "run_lottery_capture.sh"),
        "run_ai_agent": join(output_dir, "run_ai_agent.sh"),
        "install": join(output_dir, "install_systemd_user.sh"),
        "uninstall": join(output_dir, "uninstall_systemd_user.sh"),
        "units_dir": units_dir,
    }
    paths.update({
        "auto_service": join(units_dir, _unit_name(service_prefix, "auto")),
        "auto_restart_service": join(units_dir, _unit_name(service_prefix, "auto-restart")),
        "auto_restart_timer": join(units_dir, _unit_name(service_prefix, "auto-restart", "timer")),
        "doctor_service": join(units_dir, _unit_name(service_prefix, "doctor")),
        "doctor_timer": join(units_dir, _unit_name(service_prefix, "doctor", "timer")),
        "report_service": join(units_dir, _unit_name(service_prefix, "report")),
        "report_timer": join(units_dir, _unit_name(service_prefix, "report", "timer")),
        "status_service": join(units_dir, _unit_name(service_prefix, "status")),
        "status_timer": join(units_dir, _unit_name(service_prefix, "status", "timer")),
        "research_service": join(units_dir, _unit_name(service_prefix, "research")),
        "research_timer": join(units_dir, _unit_name(service_prefix, "research", "timer")),
        "pooled_ml_service": join(units_dir, _unit_name(service_prefix, "pooled-ml")),
        "pooled_ml_timer": join(units_dir, _unit_name(service_prefix, "pooled-ml", "timer")),
        "maintenance_service": join(units_dir, _unit_name(service_prefix, "db-maintenance")),
        "maintenance_timer": join(units_dir, _unit_name(service_prefix, "db-maintenance", "timer")),
        "laya_text_service": join(units_dir, _unit_name(service_prefix, "laya-text")),
        "laya_text_timer": join(units_dir, _unit_name(service_prefix, "laya-text", "timer")),
        "style_shadow_service": join(units_dir, _unit_name(service_prefix, "style-shadow")),
        "style_shadow_timer": join(units_dir, _unit_name(service_prefix, "style-shadow", "timer")),
        "lottery_picks_service": join(units_dir, _unit_name(service_prefix, "lottery-picks")),
        "lottery_picks_timer": join(units_dir, _unit_name(service_prefix, "lottery-picks", "timer")),
        "lottery_capture_service": join(units_dir, _unit_name(service_prefix, "lottery-capture")),
        "lottery_capture_timer": join(units_dir, _unit_name(service_prefix, "lottery-capture", "timer")),
        "agent_service": join(units_dir, _unit_name(service_prefix, "agent")),
    })
    return paths


def _install_script(config: LinuxTaskConfig, paths: Dict[str, str]) -> str:
    """生成systemd用户级安装脚本"""
    units = [
        os.path.basename(paths["auto_service"]),
        os.path.basename(paths["auto_restart_service"]),
        os.path.basename(paths["auto_restart_timer"]),
        os.path.basename(paths["doctor_service"]),
        os.path.basename(paths["doctor_timer"]),
        os.path.basename(paths["report_service"]),
        os.path.basename(paths["report_timer"]),
        os.path.basename(paths["status_service"]),
        os.path.basename(paths["status_timer"]),
        os.path.basename(paths["research_service"]),
        os.path.basename(paths["research_timer"]),
        os.path.basename(paths["pooled_ml_service"]),
        os.path.basename(paths["pooled_ml_timer"]),
        os.path.basename(paths["maintenance_service"]),
        os.path.basename(paths["maintenance_timer"]),
        os.path.basename(paths["laya_text_service"]),
        os.path.basename(paths["laya_text_timer"]),
        os.path.basename(paths["style_shadow_service"]),
        os.path.basename(paths["style_shadow_timer"]),
        os.path.basename(paths["lottery_picks_service"]),
        os.path.basename(paths["lottery_picks_timer"]),
        os.path.basename(paths["lottery_capture_service"]),
        os.path.basename(paths["lottery_capture_timer"]),
        os.path.basename(paths["agent_service"]),
    ]
    unit_lines = "\n".join(
        f"install -m 0644 { _sh_quote(_join_target_path(paths['units_dir'], unit)) } \"$SYSTEMD_USER_DIR/{unit}\""
        for unit in units
    )
    return f"""#!/usr/bin/env bash
set -euo pipefail

SYSTEMD_USER_DIR="${{XDG_CONFIG_HOME:-$HOME/.config}}/systemd/user"
mkdir -p "$SYSTEMD_USER_DIR"

chmod +x {_sh_quote(paths['run_auto'])} {_sh_quote(paths['restart_auto'])} {_sh_quote(paths['run_doctor'])} {_sh_quote(paths['run_report'])} {_sh_quote(paths['run_status'])} {_sh_quote(paths['run_closure_repair'])} {_sh_quote(paths['run_research_sync'])} {_sh_quote(paths['run_pooled_ml'])} {_sh_quote(paths['run_db_maintenance'])} {_sh_quote(paths['run_laya_text'])} {_sh_quote(paths['run_style_shadow'])} {_sh_quote(paths['run_lottery_picks'])} {_sh_quote(paths['run_lottery_capture'])} {_sh_quote(paths['run_ai_agent'])}
{unit_lines}

systemctl --user daemon-reload
systemctl --user enable --now {os.path.basename(paths['auto_service'])}
systemctl --user enable --now {os.path.basename(paths['auto_restart_timer'])}
systemctl --user enable --now {os.path.basename(paths['doctor_timer'])}
systemctl --user enable --now {os.path.basename(paths['report_timer'])}
systemctl --user enable --now {os.path.basename(paths['status_timer'])}
systemctl --user enable --now {os.path.basename(paths['research_timer'])}
systemctl --user enable --now {os.path.basename(paths['pooled_ml_timer'])}
systemctl --user enable --now {os.path.basename(paths['maintenance_timer'])}
systemctl --user enable --now {os.path.basename(paths['laya_text_timer'])}
systemctl --user enable --now {os.path.basename(paths['style_shadow_timer'])}
systemctl --user enable --now {os.path.basename(paths['lottery_picks_timer'])}
systemctl --user enable --now {os.path.basename(paths['lottery_capture_timer'])}
# AI 自主交易员单元只安装不启用；启用见 docs/ai-agent.md（需 AGENT_ENABLED=1 并显式 enable）

cat <<'EOF'
AlphaPilot systemd --user tasks installed.

建议在服务器上启用用户 lingering，保证Hermes用户退出后仍可运行：
  sudo loginctl enable-linger "$USER"

查看状态：
  systemctl --user status {os.path.basename(paths['auto_service'])}
  systemctl --user list-timers '{config.service_prefix}-*'
  python3 main.py --linux-unattended-status
EOF
"""


def _uninstall_script(service_prefix: str) -> str:
    """生成systemd用户级卸载脚本"""
    units = [
        _unit_name(service_prefix, "auto"),
        _unit_name(service_prefix, "auto-restart"),
        _unit_name(service_prefix, "auto-restart", "timer"),
        _unit_name(service_prefix, "doctor"),
        _unit_name(service_prefix, "doctor", "timer"),
        _unit_name(service_prefix, "report"),
        _unit_name(service_prefix, "report", "timer"),
        _unit_name(service_prefix, "status"),
        _unit_name(service_prefix, "status", "timer"),
        _unit_name(service_prefix, "research"),
        _unit_name(service_prefix, "research", "timer"),
        _unit_name(service_prefix, "pooled-ml"),
        _unit_name(service_prefix, "pooled-ml", "timer"),
        _unit_name(service_prefix, "db-maintenance"),
        _unit_name(service_prefix, "db-maintenance", "timer"),
        _unit_name(service_prefix, "laya-text"),
        _unit_name(service_prefix, "laya-text", "timer"),
        _unit_name(service_prefix, "style-shadow"),
        _unit_name(service_prefix, "style-shadow", "timer"),
        _unit_name(service_prefix, "lottery-picks"),
        _unit_name(service_prefix, "lottery-picks", "timer"),
        _unit_name(service_prefix, "lottery-capture"),
        _unit_name(service_prefix, "lottery-capture", "timer"),
        _unit_name(service_prefix, "agent"),
    ]
    units_text = " ".join(units)
    return f"""#!/usr/bin/env bash
set -euo pipefail

SYSTEMD_USER_DIR="${{XDG_CONFIG_HOME:-$HOME/.config}}/systemd/user"
systemctl --user disable --now {units_text} 2>/dev/null || true
for unit in {units_text}; do
  rm -f "$SYSTEMD_USER_DIR/$unit"
done
systemctl --user daemon-reload
echo "AlphaPilot systemd --user tasks removed."
"""


def _chmod_executable(path: str):
    """添加可执行权限"""
    mode = os.stat(path).st_mode
    os.chmod(path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def generate_linux_task_scripts(
    project_dir: str = None,
    output_dir: str = None,
    python_cmd: str = "python3",
    service_prefix: str = DEFAULT_SERVICE_PREFIX,
    report_days: int = 5,
    hermes_env_file: str = "$HOME/.hermes/.env",
) -> Dict[str, str]:
    """
    生成Ubuntu/Hermes无人值守systemd用户级脚本

    Returns:
        路径字典
    """
    project_dir = _normalize_project_dir(project_dir)
    output_dir = os.path.abspath(output_dir or DEFAULT_OUTPUT_DIR)
    os.makedirs(output_dir, exist_ok=True)
    paths = _expected_paths(output_dir, service_prefix)
    target_output_dir = _resolve_target_output_dir(project_dir, output_dir)
    target_paths = _expected_paths(target_output_dir, service_prefix)
    os.makedirs(paths["units_dir"], exist_ok=True)
    config = LinuxTaskConfig(
        project_dir=project_dir,
        output_dir=target_output_dir,
        python_cmd=python_cmd,
        service_prefix=service_prefix,
        report_days=report_days,
        hermes_env_file=hermes_env_file,
    )

    scripts = {
        paths["run_auto"]: _runner_script(
            project_dir,
            python_cmd,
            "--auto",
            "auto.log",
            hermes_env_file,
            cleanup_stale_lock=True,
        ),
        paths["restart_auto"]: _restart_auto_script(project_dir, python_cmd, service_prefix, hermes_env_file),
        paths["run_doctor"]: _runner_script(project_dir, python_cmd, "--doctor", "doctor.log", hermes_env_file, timeout_seconds=240),
        paths["run_report"]: _runner_script(project_dir, python_cmd, f"--ai-report --report-days {report_days}", "ai_report.log", hermes_env_file),
        paths["run_status"]: _runner_script(project_dir, python_cmd, f"--ops-status --report-days {report_days}", "ops_status.log", hermes_env_file, tolerate_failure=True),
        paths["run_closure_repair"]: _runner_script(project_dir, python_cmd, "--closure-repair", "closure_repair.log", hermes_env_file),
        paths["run_research_sync"]: _runner_script(project_dir, python_cmd, "--research-sync", "research_sync.log", hermes_env_file, timeout_seconds=900),
        paths["run_pooled_ml"]: _runner_script(project_dir, python_cmd, "--train-pooled-model", "pooled_ml.log", hermes_env_file, timeout_seconds=900),
        paths["run_db_maintenance"]: _runner_script(project_dir, python_cmd, "--db-maintenance", "db_maintenance.log", hermes_env_file, timeout_seconds=600),
        paths["run_laya_text"]: _runner_script(project_dir, python_cmd, "--laya-text", "laya_text.log", hermes_env_file, timeout_seconds=600),
        paths["run_style_shadow"]: _runner_script(
            project_dir, python_cmd, "--adjusted-daily-sync", "style_shadow.log", hermes_env_file,
            timeout_seconds=1500, then_args="--style-shadow", then_timeout_seconds=1500,
        ),
        paths["run_lottery_picks"]: _runner_script(project_dir, python_cmd, "--lottery-picks", "lottery_picks.log", hermes_env_file, timeout_seconds=300),
        paths["run_lottery_capture"]: _runner_script(project_dir, python_cmd, "--lottery-capture", "lottery_capture.log", hermes_env_file, timeout_seconds=300),
        paths["run_ai_agent"]: _runner_script(project_dir, python_cmd, "--ai-agent", "ai_agent.log", hermes_env_file),
        paths["install"]: _install_script(config, target_paths),
        paths["uninstall"]: _uninstall_script(service_prefix),
    }
    units = {
        # AGENT_ENABLED 未开启时进程正常退出(0)，on-failure 不会拉起；崩溃才重启
        paths["agent_service"]: _service_unit("AlphaPilot AI自主交易员（独立纸面账户，默认不启用）", target_paths["run_ai_agent"],
                                              restart=True, restart_policy="on-failure"),
        paths["auto_service"]: _service_unit("AlphaPilot 模拟盘自动盯盘长驻循环", target_paths["run_auto"], restart=True),
        paths["auto_restart_service"]: _oneshot_service_unit("AlphaPilot 自动盘Watchdog重启", target_paths["restart_auto"], timeout_start_sec=240),
        paths["auto_restart_timer"]: _interval_timer_unit(
            "AlphaPilot 自动盘每10分钟Watchdog重启保护",
            os.path.basename(paths["auto_restart_service"]),
            "5min",
            "10min",
        ),
        paths["doctor_service"]: _oneshot_service_unit("AlphaPilot Watchdog巡检/自愈/闭环修复", target_paths["run_doctor"], timeout_start_sec=300),
        paths["doctor_timer"]: _interval_timer_unit("AlphaPilot Doctor每5分钟巡检", os.path.basename(paths["doctor_service"]), "2min", "5min"),
        paths["report_service"]: _oneshot_service_unit("AlphaPilot AI交易员模拟盘报告", target_paths["run_report"]),
        paths["report_timer"]: _calendar_timer_unit("AlphaPilot 盘后AI报告", os.path.basename(paths["report_service"]), f"Mon..Fri *-*-* {config.report_time}:00"),
        paths["status_service"]: _oneshot_service_unit("AlphaPilot 自动盯盘运维状态", target_paths["run_status"]),
        paths["status_timer"]: _calendar_timer_unit("AlphaPilot 盘后运维状态", os.path.basename(paths["status_service"]), f"Mon..Fri *-*-* {config.status_time}:00"),
        paths["research_service"]: _oneshot_service_unit("AlphaPilot 盘后研究数据同步", target_paths["run_research_sync"], timeout_start_sec=900, resource_limits=True),
        paths["research_timer"]: _calendar_timer_unit("AlphaPilot 盘后宽股票池研究同步", os.path.basename(paths["research_service"]), "Mon..Fri *-*-* 18,19,20:00,20,40:00"),
        paths["pooled_ml_service"]: _oneshot_service_unit("AlphaPilot 盘后 pooled ML 影子训练", target_paths["run_pooled_ml"], timeout_start_sec=900, resource_limits=True),
        paths["pooled_ml_timer"]: _calendar_timer_unit("AlphaPilot 盘后 pooled ML 影子训练", os.path.basename(paths["pooled_ml_service"]), "Mon..Fri *-*-* 21:10:00"),
        paths["maintenance_service"]: _oneshot_service_unit("AlphaPilot 数据库维护(备份/巡检/清理)", target_paths["run_db_maintenance"], timeout_start_sec=900, resource_limits=True),
        paths["maintenance_timer"]: _calendar_timer_unit("AlphaPilot 每日数据库维护", os.path.basename(paths["maintenance_service"]), "*-*-* 23:40:00"),
        paths["laya_text_service"]: _oneshot_service_unit("AlphaPilot Laya 财经文本情绪盘后评分", target_paths["run_laya_text"], timeout_start_sec=600),
        paths["laya_text_timer"]: _calendar_timer_unit(
            "AlphaPilot Laya 财经文本情绪盘后评分（须盘后当天跑，新闻源不按日期过滤）",
            os.path.basename(paths["laya_text_service"]),
            f"Mon..Fri *-*-* {config.laya_text_time}:00",
        ),
        paths["style_shadow_service"]: _oneshot_service_unit(
            "AlphaPilot 盘后等比复权日线同步与风格池影子记录", target_paths["run_style_shadow"],
            timeout_start_sec=3200, resource_limits=True,
        ),
        paths["style_shadow_timer"]: _calendar_timer_unit(
            "AlphaPilot 盘后风格池影子（18:30，20:30重试；重跑幂等）",
            os.path.basename(paths["style_shadow_service"]),
            "Mon..Fri *-*-* 18,20:30:00",
        ),
        paths["lottery_picks_service"]: _oneshot_service_unit(
            "AlphaPilot 体彩NBA纸面出单（销售截止前，不下单）", target_paths["run_lottery_picks"], timeout_start_sec=360,
        ),
        paths["lottery_picks_timer"]: _calendar_timer_unit(
            "AlphaPilot 体彩NBA纸面出单（每天16:00）", os.path.basename(paths["lottery_picks_service"]), "*-*-* 16:00:00",
        ),
        paths["lottery_capture_service"]: _oneshot_service_unit(
            "AlphaPilot 体彩NBA竞彩跟踪、收盘线与比分采集结算", target_paths["run_lottery_capture"], timeout_start_sec=360,
        ),
        paths["lottery_capture_timer"]: _calendar_timer_unit(
            "AlphaPilot 体彩NBA竞彩跟踪与收盘线（16:00至次日14:30每30分钟）",
            os.path.basename(paths["lottery_capture_service"]), "*-*-* 00..14,16..23:00,30:00",
        ),
    }
    for path, content in {**scripts, **units}.items():
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
    for key in SCRIPT_KEYS + ["run_ai_agent"]:
        _chmod_executable(paths[key])
    return paths


def format_linux_task_summary(paths: Dict[str, str]) -> str:
    """格式化Linux脚本生成结果"""
    lines = [
        "=" * 60,
        "Ubuntu/Hermes无人值守systemd用户任务已生成",
        "=" * 60,
    ]
    for key in SCRIPT_KEYS + SERVICE_KEYS:
        lines.append(f"{key}: {paths.get(key)}")
    lines.extend([
        "-" * 60,
        "安装方式:",
        "  1. 确认 ~/.hermes/.env 已配置 LONGPORT_* 等环境变量",
        "  2. 执行: bash data/linux_tasks/install_systemd_user.sh",
        "  3. 建议执行: sudo loginctl enable-linger \"$USER\"",
        "  4. 复查: python3 main.py --linux-unattended-status",
        "卸载方式:",
        "  执行: bash data/linux_tasks/uninstall_systemd_user.sh",
        "=" * 60,
    ])
    return "\n".join(lines)


def _read_tail(path: str, max_bytes: int = 20000) -> str:
    """读取日志尾部"""
    if not os.path.exists(path):
        return ""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(-max_bytes, os.SEEK_END)
        data = f.read()
    return data.decode("utf-8", errors="ignore")


def _parse_log_tail(text: str) -> Dict:
    """解析运行日志中的最近START/END和退出码"""
    starts = re.findall(r"===== (.*?) START (.*?) =====", text)
    ends = re.findall(r"===== (.*?) END exit=([-\d]+) =====", text)
    return {
        "last_start": starts[-1][0] if starts else "",
        "last_args": starts[-1][1] if starts else "",
        "last_end": ends[-1][0] if ends else "",
        "last_exit": int(ends[-1][1]) if ends else None,
    }


def _query_systemd_units(service_prefix: str) -> Dict[str, Dict]:
    """读取systemd --user unit状态"""
    units = [
        _unit_name(service_prefix, "auto"),
        _unit_name(service_prefix, "auto-restart", "timer"),
        _unit_name(service_prefix, "doctor", "timer"),
        _unit_name(service_prefix, "report", "timer"),
        _unit_name(service_prefix, "status", "timer"),
        _unit_name(service_prefix, "research", "timer"),
        _unit_name(service_prefix, "pooled-ml", "timer"),
        _unit_name(service_prefix, "laya-text", "timer"),
        _unit_name(service_prefix, "style-shadow", "timer"),
        _unit_name(service_prefix, "lottery-picks", "timer"),
        _unit_name(service_prefix, "lottery-capture", "timer"),
    ]
    result = {}
    for unit in units:
        proc = subprocess.run(
            [
                "systemctl", "--user", "show", unit,
                "--property=LoadState,ActiveState,SubState,UnitFileState,Result",
                "--no-page",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        data = {"returncode": proc.returncode}
        for line in (proc.stdout or "").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                data[key] = value
        if proc.stderr:
            data["stderr"] = proc.stderr.strip()
        result[unit] = data
    return result


def _check_script(path: str, key: str) -> UnattendedItem:
    """检查脚本存在、可执行且有Hermes/env/paper保护"""
    if not os.path.exists(path):
        return UnattendedItem(f"脚本:{key}", False, "critical", f"不存在: {path}", "运行 python3 main.py --linux-tasks 重新生成。")
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        executable = os.access(path, os.X_OK)
        if not executable:
            return UnattendedItem(f"脚本:{key}", False, "critical", "脚本不可执行", f"chmod +x {path}")
        if key not in ("install", "uninstall") and "export BROKER_MODE=paper" not in content:
            return UnattendedItem(f"脚本:{key}", False, "critical", "未发现 BROKER_MODE=paper 保护", "重新生成脚本。")
        if key not in ("install", "uninstall") and ".hermes/.env" not in content:
            return UnattendedItem(f"脚本:{key}", False, "warn", "未发现 ~/.hermes/.env 加载逻辑", "重新生成脚本。")
        return UnattendedItem(f"脚本:{key}", True, "ok", path)
    except Exception as e:
        return UnattendedItem(f"脚本:{key}", False, "warn", str(e))


def _agent_check_enabled(project_dir: str) -> bool:
    """仅当 AGENT_ENABLED 开启或存在 ai_agent.log 时才巡检 AI 自主交易员。"""
    flag = os.environ.get("AGENT_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    return flag or os.path.exists(os.path.join(project_dir, "logs", "ai_agent.log"))


def _check_logs(project_dir: str) -> List[UnattendedItem]:
    """检查Linux无人值守日志"""
    items = []
    log_dir = os.path.join(project_dir, "logs")
    log_entries = list(LOG_NAMES.items())
    if _agent_check_enabled(project_dir):
        log_entries.append(("AI-Agent", "ai_agent.log"))
    for name, log_name in log_entries:
        path = os.path.join(log_dir, log_name)
        text = _read_tail(path)
        if not text:
            items.append(UnattendedItem(
                name=f"日志:{name}",
                ok=False,
                severity="warn",
                detail=f"暂无日志: {path}",
                suggestion="安装systemd用户任务后等待触发，或手动运行对应 run_*.sh。",
            ))
            continue
        parsed = _parse_log_tail(text)
        if name in ("Auto", "AI-Agent") and parsed.get("last_start") and not parsed.get("last_end"):
            mode_flag = "--auto" if name == "Auto" else "--ai-agent"
            items.append(UnattendedItem(
                name=f"日志:{name}",
                ok=True,
                severity="ok",
                detail=f"running_since={parsed.get('last_start')} args={parsed.get('last_args')} 尚无END，符合长驻{mode_flag}日志形态",
            ))
            continue
        last_exit = parsed.get("last_exit")
        ok = last_exit == 0
        items.append(UnattendedItem(
            name=f"日志:{name}",
            ok=ok,
            severity="ok" if ok else "warn",
            detail=(
                f"last_start={parsed.get('last_start')} "
                f"last_end={parsed.get('last_end')} "
                f"exit={last_exit} args={parsed.get('last_args')}"
            ),
            suggestion="查看 logs 目录定位最近一次失败。" if not ok else "",
        ))
    return items


def run_linux_unattended_status(
    project_dir: str = None,
    output_dir: str = None,
    service_prefix: str = DEFAULT_SERVICE_PREFIX,
    systemd_query_func: Callable[[str], Dict[str, Dict]] = None,
    check_systemd: bool = True,
) -> List[UnattendedItem]:
    """检查Linux/Hermes无人值守安装和运行痕迹"""
    project_dir = os.path.abspath(project_dir or os.getcwd())
    output_dir = os.path.abspath(output_dir or DEFAULT_OUTPUT_DIR)
    paths = _expected_paths(output_dir, service_prefix)
    items: List[UnattendedItem] = []

    for key in SCRIPT_KEYS:
        items.append(_check_script(paths[key], key))
    for key in SERVICE_KEYS:
        if not os.path.exists(paths[key]):
            items.append(UnattendedItem(f"systemd:{key}", False, "critical", f"不存在: {paths[key]}", "运行 python3 main.py --linux-tasks 重新生成。"))
        else:
            items.append(UnattendedItem(f"systemd:{key}", True, "ok", paths[key]))
    if _agent_check_enabled(project_dir):
        items.append(_check_script(paths["run_ai_agent"], "run_ai_agent"))
        if not os.path.exists(paths["agent_service"]):
            items.append(UnattendedItem("systemd:agent_service", False, "critical", f"不存在: {paths['agent_service']}", "运行 python3 main.py --linux-tasks 重新生成。"))
        else:
            items.append(UnattendedItem("systemd:agent_service", True, "ok", paths["agent_service"]))

    if check_systemd:
        try:
            query = systemd_query_func or _query_systemd_units
            units = query(service_prefix)
            for unit, data in units.items():
                load = data.get("LoadState", "")
                active = data.get("ActiveState", "")
                enabled = data.get("UnitFileState", "")
                ok = load == "loaded" and active in ("active", "activating") and enabled in ("enabled", "linked", "static")
                items.append(UnattendedItem(
                    name=f"systemd状态:{unit}",
                    ok=ok,
                    severity="ok" if ok else "warn",
                    detail=f"load={load} active={active} sub={data.get('SubState', '')} enabled={enabled} result={data.get('Result', '')}",
                    suggestion="执行 bash data/linux_tasks/install_systemd_user.sh，并确认 systemctl --user 可用。" if not ok else "",
                ))
        except Exception as e:
            items.append(UnattendedItem(
                "systemd读取",
                False,
                "warn",
                str(e),
                "在Ubuntu/Hermes用户下执行 systemctl --user status；必要时启用 loginctl linger。",
            ))

    items.extend(_check_logs(project_dir))
    return items


def format_linux_unattended_status(items: List[UnattendedItem]) -> str:
    """格式化Linux无人值守巡检报告"""
    lines = [
        "=" * 60,
        "Ubuntu/Hermes无人值守状态",
        "=" * 60,
    ]
    critical = 0
    warn = 0
    for item in items:
        label = item.severity.upper() if item.severity != "ok" else "OK"
        if item.severity == "critical":
            critical += 1
        elif item.severity == "warn":
            warn += 1
        lines.append(f"[{label}] {item.name} - {item.detail}")
        if not item.ok and item.suggestion:
            lines.append(f"  建议: {item.suggestion}")
    lines.append("-" * 60)
    if critical:
        lines.append(f"结论: Linux/Hermes无人值守未就绪，critical={critical} warn={warn}")
    elif warn:
        lines.append(f"结论: Linux/Hermes无人值守可配置但仍有 warn={warn}")
    else:
        lines.append("结论: Linux/Hermes无人值守脚本、systemd用户任务和最近日志正常")
    lines.append("=" * 60)
    return "\n".join(lines)


if __name__ == "__main__":
    print(format_linux_task_summary(generate_linux_task_scripts()))
