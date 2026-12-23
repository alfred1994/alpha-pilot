#!/usr/bin/env python3
"""
Ubuntu/Hermes无人值守任务脚本测试

验证Linux脚本生成器会输出自动盘、自动重启、Doctor、报告、状态和
systemd --user 安装/卸载脚本，且所有运行脚本默认强制 BROKER_MODE=paper。
"""
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scheduler.linux_tasks import generate_linux_task_scripts, run_linux_unattended_status


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  OK {message}")


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _remove_tree(path: str):
    if not os.path.isdir(path):
        return
    for root, dirs, files in os.walk(path, topdown=False):
        for name in files:
            os.unlink(os.path.join(root, name))
        for name in dirs:
            os.rmdir(os.path.join(root, name))
    os.rmdir(path)


def test_restart_only_for_runtime_fault(script_path: str, temp_dir: str):
    bash = shutil.which("bash")
    if not bash and os.name == "nt":
        candidate = os.path.join(os.environ.get("ProgramFiles", "C:/Program Files"), "Git", "bin", "bash.exe")
        bash = candidate if os.path.isfile(candidate) else None
    if not bash:
        print("  SKIP 自动重启行为演练: 本机未安装bash")
        return
    marker = os.path.join(temp_dir, "restart_marker").replace("\\", "/")
    # 执行生成的真实脚本；拦截Watchdog和systemctl，绝不触碰本机服务。
    harness = '''
timeout() { printf '%s\\n' "$TASK_WATCHDOG_OUTPUT"; return "$TASK_WATCHDOG_EXIT"; }
systemctl() { printf '%s\\n' "$*" >> "$TASK_RESTART_MARKER"; }
source "$1"
'''
    healthy_runtime = "[OK] 自动盘锁 - 心跳正常\n[OK] 自动循环新鲜度 - 正常\n"
    cases = [
        (healthy_runtime + "[CRITICAL] 最近循环错误 - 止损执行跳过", 1, False),
        (healthy_runtime + "[CRITICAL] 最近循环错误 - 自动盘锁历史错误", 1, False),
        ("[CRITICAL] 自动循环新鲜度 - 更新过期", 1, True),
        ("[WARN] 自动盘锁 - 未发现长驻锁\n[CRITICAL] 今日异常事件 - 未恢复", 1, True),
        ("[CRITICAL] 自动盯盘状态 - 状态文件不可读", 1, True),
        (healthy_runtime, 0, False),
    ]
    for output, exit_code, should_restart in cases:
        if os.path.exists(marker):
            os.unlink(marker)
        env = dict(os.environ, TASK_WATCHDOG_OUTPUT=output, TASK_WATCHDOG_EXIT=str(exit_code),
                   TASK_RESTART_MARKER=marker, HERMES_ENV_FILE=marker + ".absent")
        result = subprocess.run(
            [bash, "-c", harness, "restart-test", script_path.replace("\\", "/")],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert_true(os.path.exists(marker) == should_restart, f"真实重启脚本按异常项决策: {output.strip()}")
        assert_true(result.returncode == (0 if should_restart else exit_code),
                    f"重启脚本返回预期状态: {result.stderr}")
        if should_restart:
            assert_true("--user restart alpha-pilot-test-auto.service" in _read(marker), "仅重启指定的Auto服务")


def main():
    temp_dir = tempfile.mkdtemp(prefix="quant_linux_tasks_")
    try:
        paths = generate_linux_task_scripts(
            project_dir=temp_dir.replace("\\", "/"),
            output_dir=temp_dir,
            python_cmd="python3",
            service_prefix="alpha-pilot-test",
            report_days=7,
        )

        for key, path in paths.items():
            assert_true(os.path.exists(path), f"{key}已生成")

        for key in [
            "run_auto",
            "restart_auto",
            "run_doctor",
            "run_report",
            "run_status",
            "run_closure_repair",
            "run_research_sync",
            "run_pooled_ml",
            "run_laya_text",
            "install",
            "uninstall",
        ]:
            assert_true(os.access(paths[key], os.X_OK), f"{key}脚本可执行")

        run_auto = _read(paths["run_auto"])
        restart_auto = _read(paths["restart_auto"])
        run_doctor = _read(paths["run_doctor"])
        run_report = _read(paths["run_report"])
        run_status = _read(paths["run_status"])
        run_closure_repair = _read(paths["run_closure_repair"])
        run_research_sync = _read(paths["run_research_sync"])
        run_pooled_ml = _read(paths["run_pooled_ml"])
        run_laya_text = _read(paths["run_laya_text"])
        install = _read(paths["install"])
        auto_service = _read(paths["auto_service"])
        auto_restart_service = _read(paths["auto_restart_service"])
        auto_restart_timer = _read(paths["auto_restart_timer"])
        doctor_service = _read(paths["doctor_service"])
        doctor_timer = _read(paths["doctor_timer"])
        research_service = _read(paths["research_service"])
        pooled_ml_service = _read(paths["pooled_ml_service"])

        assert_true('source "$HERMES_ENV_FILE"' in run_auto, "自动盘脚本加载Hermes环境")
        assert_true('source venv/bin/activate' in run_auto, "自动盘脚本兼容历史venv")
        assert_true('source .venv/bin/activate' in run_auto, "自动盘脚本兼容README推荐.venv")
        assert_true("export BROKER_MODE=paper" in run_auto, "自动盘脚本默认模拟盘")
        assert_true("main.py --auto" in run_auto, "自动盘脚本执行--auto")
        assert_true("data/auto_trader.lock" in run_auto, "自动盘脚本清理残留锁")
        assert_true("export BROKER_MODE=paper" in restart_auto, "自动盘重启脚本默认模拟盘")
        assert_true('source venv/bin/activate' in restart_auto, "自动盘重启脚本兼容历史venv")
        assert_true('source .venv/bin/activate' in restart_auto, "自动盘重启脚本兼容README推荐.venv")
        assert_true("main.py --watchdog" in restart_auto, "自动盘重启脚本先执行Watchdog")
        assert_true("timeout --kill-after=15s 180s" in restart_auto, "自动盘重启脚本Watchdog带超时保护")
        assert_true("自动盘锁|自动循环新鲜度|自动盯盘状态" in restart_auto, "自动盘重启脚本只匹配运行态故障")
        assert_true('systemctl --user restart "$AUTO_UNIT"' in restart_auto, "自动盘重启脚本重启systemd服务")
        test_restart_only_for_runtime_fault(paths["restart_auto"], temp_dir)
        assert_true("main.py --doctor" in run_doctor, "Doctor脚本执行--doctor")
        assert_true("timeout --kill-after=15s 240s" in run_doctor, "Doctor脚本带超时保护")
        assert_true("main.py --ai-report --report-days 7" in run_report, "报告脚本使用指定回看天数")
        assert_true("main.py --ops-status --report-days 7" in run_status, "状态脚本使用指定回看天数")
        assert_true("exit 0" in run_status, "状态脚本报告critical时不标记systemd失败")
        assert_true("main.py --closure-repair" in run_closure_repair, "闭环修复脚本已生成")
        assert_true("main.py --research-sync" in run_research_sync, "研究数据同步脚本已生成")
        assert_true("main.py --train-pooled-model" in run_pooled_ml, "pooled ML训练脚本已生成")
        assert_true("main.py --laya-text" in run_laya_text, "Laya文本情绪脚本已生成")
        assert_true("export BROKER_MODE=paper" in run_laya_text, "Laya文本情绪脚本默认模拟盘")
        assert_true("systemctl --user enable --now alpha-pilot-test-laya-text.timer" in install, "安装脚本启用Laya文本情绪timer")
        run_style_shadow = _read(paths["run_style_shadow"])
        assert_true(os.access(paths["run_style_shadow"], os.X_OK), "风格影子脚本可执行")
        assert_true("main.py --adjusted-daily-sync" in run_style_shadow
                    and "main.py --style-shadow" in run_style_shadow, "风格影子脚本先同步复权日线再记录影子")
        assert_true(run_style_shadow.index("--adjusted-daily-sync") < run_style_shadow.index("--style-shadow"),
                    "复权同步成功后才运行影子记录")
        assert_true("export BROKER_MODE=paper" in run_style_shadow, "风格影子脚本默认模拟盘")
        assert_true("systemctl --user enable --now alpha-pilot-test-style-shadow.timer" in install, "安装脚本启用风格影子timer")
        assert_true("Mon..Fri *-*-* 18,20:30:00" in _read(paths["style_shadow_timer"]), "风格影子盘后运行并有重试")
        assert_true("main.py --lottery-picks" in _read(paths["run_lottery_picks"]), "体彩出单脚本已生成")
        assert_true("main.py --lottery-capture" in _read(paths["run_lottery_capture"]), "体彩采集脚本已生成")
        assert_true("export BROKER_MODE=paper" in _read(paths["run_lottery_capture"]), "体彩脚本默认模拟盘")
        assert_true("*-*-* 16:00:00" in _read(paths["lottery_picks_timer"]), "体彩出单每天北京时间16:00运行")
        assert_true("*-*-* 00..14,16..23:00,30:00" in _read(paths["lottery_capture_timer"]), "体彩采集覆盖16:00后的竞彩跟踪到次日收盘")
        assert_true("systemctl --user enable --now alpha-pilot-test-lottery-capture.timer" in install, "安装脚本启用体彩采集timer")
        assert_true("systemctl --user enable --now alpha-pilot-test-auto.service" in install, "安装脚本启用Auto服务")
        assert_true("systemctl --user enable --now alpha-pilot-test-auto-restart.timer" in install, "安装脚本启用Auto-Restart timer")
        assert_true("systemctl --user enable --now alpha-pilot-test-research.timer" in install, "安装脚本启用研究同步timer")
        assert_true("systemctl --user enable --now alpha-pilot-test-pooled-ml.timer" in install, "安装脚本启用pooled ML timer")
        assert_true("Restart=always" in auto_service, "Auto服务带常驻重启保护")
        assert_true("TimeoutStartSec=240" in auto_restart_service, "Auto-Restart服务带systemd超时保护")
        assert_true("TimeoutStartSec=300" in doctor_service, "Doctor服务带systemd超时保护")
        assert_true("OnUnitActiveSec=10min" in auto_restart_timer, "Auto-Restart timer每10分钟检查")
        assert_true("OnUnitActiveSec=5min" in doctor_timer, "Doctor timer每5分钟检查")
        for content, label in ((research_service, "研究同步"), (pooled_ml_service, "pooled ML")):
            assert_true("Nice=10" in content, f"{label}任务降低调度优先级")
            assert_true("CPUQuota=300%" in content, f"{label}任务限制CPU")
            assert_true("MemoryMax=8G" in content, f"{label}任务限制内存")
            assert_true("IOWeight=50" in content, f"{label}任务降低磁盘竞争")
            assert_true("OMP_NUM_THREADS=3" in content, f"{label}任务限制计算线程")

        deploy_script = _read(os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "scripts", "deploy_hermes.sh",
        ))
        assert_true("ensure_swap" in deploy_script, "部署脚本包含swap保障函数")
        assert_true("ensure_swap\nquiesce_auto_before_deploy\nprepare_git_repository" in deploy_script, "部署主流程先保障swap并等待安全边界")
        assert_true("vm.swappiness=10" in deploy_script, "swap仅作为OOM安全垫且swappiness压低")
        assert_true("sudo -n grep -q '^/swapfile ' /etc/fstab" in deploy_script, "fstab写入幂等")

        log_dir = os.path.join(temp_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        for log_name, args in [
            ("auto_restart.log", "restart-auto"),
            ("doctor.log", "--doctor"),
            ("ai_report.log", "--ai-report --report-days 7"),
            ("ops_status.log", "--ops-status --report-days 7"),
            ("research_sync.log", "--research-sync"),
            ("pooled_ml.log", "--train-pooled-model"),
        ]:
            with open(os.path.join(log_dir, log_name), "w", encoding="utf-8") as f:
                f.write(f"===== 2026-06-09 09:00:00 START {args} =====\n")
                f.write("运行成功\n")
                f.write("===== 2026-06-09 09:00:01 END exit=0 =====\n")
        with open(os.path.join(log_dir, "auto.log"), "w", encoding="utf-8") as f:
            f.write("===== 2026-06-09 08:45:00 START --auto =====\n")
            f.write("自动盯盘循环运行中\n")

        def fake_systemd_query(prefix):
            return {
                f"{prefix}-auto.service": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "running",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
                f"{prefix}-auto-restart.timer": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "waiting",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
                f"{prefix}-doctor.timer": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "waiting",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
                f"{prefix}-report.timer": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "waiting",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
                f"{prefix}-status.timer": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "waiting",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
                f"{prefix}-research.timer": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "waiting",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
                f"{prefix}-pooled-ml.timer": {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "SubState": "waiting",
                    "UnitFileState": "enabled",
                    "Result": "success",
                },
            }

        status_items = run_linux_unattended_status(
            project_dir=temp_dir,
            output_dir=temp_dir,
            service_prefix="alpha-pilot-test",
            systemd_query_func=fake_systemd_query,
        )
        assert_true(not any(i.severity == "critical" for i in status_items), "Linux无人值守巡检无critical")
        assert_true(not any(i.name == "日志:AI-Agent" for i in status_items), "默认未启用且无ai_agent.log时不额外巡检AI-Agent")
        assert_true(any(i.name == "systemd状态:alpha-pilot-test-auto.service" and i.ok for i in status_items), "巡检识别Auto systemd服务")
        assert_true(any(i.name == "systemd状态:alpha-pilot-test-auto-restart.timer" and i.ok for i in status_items), "巡检识别Auto-Restart timer")
        assert_true(any(i.name == "systemd状态:alpha-pilot-test-pooled-ml.timer" and i.ok for i in status_items), "巡检识别pooled ML timer")
        assert_true(
            any(
                i.name == "日志:Auto"
                and i.ok
                and "长驻--auto日志形态" in i.detail
                for i in status_items
            ),
            "巡检把无END的Auto日志识别为长驻运行中",
        )

        # 存在 ai_agent.log 时，自动纳入 AI-Agent 长驻日志与脚本/unit 检查
        with open(os.path.join(log_dir, "ai_agent.log"), "w", encoding="utf-8") as f:
            f.write("===== 2026-06-09 08:50:00 START --ai-agent =====\n")
            f.write("AI交易员运行中\n")
        agent_status_items = run_linux_unattended_status(
            project_dir=temp_dir,
            output_dir=temp_dir,
            service_prefix="alpha-pilot-test",
            systemd_query_func=fake_systemd_query,
        )
        assert_true(
            any(
                i.name == "日志:AI-Agent"
                and i.ok
                and "长驻--ai-agent日志形态" in i.detail
                for i in agent_status_items
            ),
            "存在ai_agent.log时把无END的AI-Agent日志识别为长驻运行中",
        )
        assert_true(any(i.name == "脚本:run_ai_agent" and i.ok for i in agent_status_items), "巡检检查run_ai_agent脚本")
        assert_true(any(i.name == "systemd:agent_service" and i.ok for i in agent_status_items), "巡检检查agent_service单元")

        print("Ubuntu/Hermes无人值守任务脚本测试通过")
    finally:
        _remove_tree(temp_dir)


if __name__ == "__main__":
    main()
