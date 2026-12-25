"""AlphaPilot 命令行入口：AI 交易员、看板、盘后数据同步、维护、健康检查与体彩纸面任务。"""
import argparse
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if sys.platform == "win32":      # Windows 控制台默认编码打不出中文与符号
    for _stream in (sys.stdout, sys.stderr):
        _stream.reconfigure(encoding="utf-8", errors="replace")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")


def _print(data):
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_web(args):
    import uvicorn
    uvicorn.run("web.server:app", host=args.host, port=args.port, reload=args.web_reload)


def cmd_ai_agent(args):
    """长驻循环 / 单轮 / 干跑 / 复盘。"""
    from agent.runner import run_loop, run_once, run_reflect_once
    from agent.settings import AgentSettings

    settings = AgentSettings.from_env()
    if args.ai_agent:
        return run_loop(settings)
    if args.ai_agent_reflect or args.ai_agent_reflect_dry_run:
        result = run_reflect_once(settings, trade_date=args.date, dry_run=args.ai_agent_reflect_dry_run)
        if args.ai_agent_reflect_dry_run:
            print(result.get("prompt", ""))
    else:
        result = run_once(settings, dry_run=args.ai_agent_dry_run)
        if args.verbose:
            print(result.get("prompt", ""), "-" * 65, result.get("raw_response") or "(无模型输出)", "-" * 65, sep="\n")
    _print({**{k: v for k, v in result.items() if k not in ("prompt", "raw_response")}, "prompt_chars": len(result.get("prompt") or "")})
    return {"errors": [result["error"]]} if result.get("status") == "error" else result


def cmd_pause(args):
    """暂停 / 恢复 AI 交易员的盘中动作。"""
    from agent.runner import control_file
    from agent.settings import AgentSettings
    from scheduler.control import pause_auto_trader, resume_auto_trader

    path = control_file(AgentSettings.from_env())
    _print((pause_auto_trader if args.pause else resume_auto_trader)(reason=args.reason, control_file=path))


def cmd_data_sync(args):
    from data.daily_sync import run
    result = run(full=args.full)
    _print(result)
    return result


def cmd_db_maintenance(args):
    from data.db_maintenance import run_db_maintenance
    result = run_db_maintenance()
    _print(result)
    return result


def cmd_health(args):
    from agent.monitor import run
    result = run(notify=args.notify)
    _print(result)
    return result


def cmd_lottery(args):
    """体彩 NBA 纸面验证：出单 / 采集结算 / 导入历史账本 / 自学习训练（不下单）。"""
    from lottery import jobs
    try:
        if args.lottery_import:
            result = jobs.import_ledger(args.lottery_import)
            if result["pending_days"]:
                result["capture"] = jobs.run_capture(days=result["pending_days"])
        elif args.lottery_train:
            result = jobs.run_train()
        elif args.lottery_picks:
            result = jobs.run_picks(day=args.lottery_date)
        else:
            result = jobs.run_capture(days=[args.lottery_date] if args.lottery_date else None)
    except Exception as exc:  # noqa: BLE001 - 以非零退出码暴露给 systemd
        logging.getLogger("lottery").exception("体彩任务失败")
        return {"errors": [f"lottery: {type(exc).__name__}: {exc}"]}
    _print(result)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)

    def command(flag, handler, text, **kwargs):
        group.add_argument(flag, help=text, **(kwargs or {"action": "store_true"}))
        commands[flag.lstrip("-").replace("-", "_")] = handler

    commands = {}
    command("--ai-agent", cmd_ai_agent, "AI 交易员长驻循环（纸面，需 AGENT_ENABLED=1）")
    command("--ai-agent-once", cmd_ai_agent, "单轮决策（盘外自动降级为干跑）")
    command("--ai-agent-dry-run", cmd_ai_agent, "干跑：构建观察、调用模型、过护栏，不成交")
    command("--ai-agent-reflect", cmd_ai_agent, "每日复盘（默认今天，可配 --date 补跑）")
    command("--ai-agent-reflect-dry-run", cmd_ai_agent, "复盘干跑：打印提示词与解析结果，不写任何东西")
    command("--pause", cmd_pause, "暂停 AI 交易员的盘中动作")
    command("--resume", cmd_pause, "恢复 AI 交易员的盘中动作")
    command("--web", cmd_web, "启动只读看板")
    command("--data-sync", cmd_data_sync, "盘后同步：复权日线、估值、财报、行业")
    command("--db-maintenance", cmd_db_maintenance, "数据库完整性检查与备份")
    command("--health", cmd_health, "健康检查；配 --notify 时异常发 Telegram")
    command("--lottery-picks", cmd_lottery, "体彩NBA：抓盘口并记录纸面注单")
    command("--lottery-capture", cmd_lottery, "体彩NBA：采集收盘线与比分并结算")
    command("--lottery-train", cmd_lottery, "体彩NBA：刷新画像并评估概率校准")
    command("--lottery-import", cmd_lottery, "体彩NBA：导入历史 ledger.csv", metavar="LEDGER_CSV")
    parser.add_argument("--host", default="127.0.0.1", help="看板监听地址")
    parser.add_argument("--port", type=int, default=8000, help="看板监听端口")
    parser.add_argument("--web-reload", action="store_true", help="看板开发模式热重载")
    parser.add_argument("--date", help="复盘日期 YYYY-MM-DD")
    parser.add_argument("--lottery-date", help="体彩销售日 YYYY-MM-DD，默认今天/最近两天")
    parser.add_argument("--full", action="store_true", help="配 --data-sync：重新下载 10 年全量日线")
    parser.add_argument("--reason", default="", help="配 --pause/--resume：原因")
    parser.add_argument("--notify", action="store_true", help="配 --health：异常发 Telegram")
    parser.add_argument("--verbose", action="store_true", help="打印完整提示词与模型原始输出")
    parser.set_defaults(commands=commands)
    return parser


def main() -> int:
    from scheduler.notifier import register_crash_handler

    args = build_parser().parse_args()
    register_crash_handler()
    handler = next(h for name, h in args.commands.items() if getattr(args, name))
    result = handler(args)
    return 1 if isinstance(result, dict) and result.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
