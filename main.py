"""
A股量化系统 - 主入口
====================================================================
命令行参数:
  --scan      扫描信号（选股 + 5维打分 + 决策）
  --execute   执行交易（风控 + 止损 + 模拟盘下单）
  --review    每日复盘
  --full      全链路（默认）
  --account   查看账户状态
  --risk      查看风控状态
  --after-market  收盘后分析（外围市场+新闻）
====================================================================
"""
import sys
import os
import json
import argparse
import logging
import time
from datetime import datetime

# 确保项目根目录在 path 中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Windows 平台强制使用 UTF-8 输出，防止因打印 emoji ✅ 产生 UnicodeEncodeError
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(message)s",
)

from scheduler.notifier import register_crash_handler
register_crash_handler()


import io
import contextlib

@contextlib.contextmanager
def suppress_stdout():
    """屏蔽所有第三方输出至 stdout，保护 JSON 纯净度"""
    new_stdout = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = new_stdout
    try:
        yield
    finally:
        sys.stdout = old_stdout


def cmd_resolve_crash(args):
    """人工或程序触发的解决崩溃标记指令"""
    import json
    crash_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "latest_crash.json")
    if not os.path.exists(crash_file):
        sys.stdout.write(json.dumps({"status": "error", "message": "未检测到任何崩溃日志记录"}, ensure_ascii=False, indent=2) + "\n")
        return
    try:
        with open(crash_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        data["status"] = "resolved"
        data["resolved_at"] = datetime.now().isoformat()
        data["resolved_by"] = args.reason or "manual_ops"
        
        try:
            import subprocess
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"]).decode().strip()
            data["git_commit"] = commit
        except Exception:
            data["git_commit"] = "unknown"
            
        with open(crash_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            
        sys.stdout.write(json.dumps({"status": "resolved", "message": "成功标记最新崩溃为已修复状态", "resolved_by": data["resolved_by"]}, ensure_ascii=False, indent=2) + "\n")
    except Exception as e:
        sys.stdout.write(json.dumps({"status": "error", "message": f"处理崩溃失败: {e}"}, ensure_ascii=False, indent=2) + "\n")




def cmd_web(args):
    """启动 Web 可视化仪表盘服务器"""
    import uvicorn
    print(f"启动 Web 仪表盘: http://{args.host}:{args.port}")
    uvicorn.run("web.server:app", host=args.host, port=args.port, reload=args.web_reload)


def cmd_crash_info():
    """直接读取并输出 latest_crash.json"""
    import json
    crash_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "latest_crash.json")
    if not os.path.exists(crash_file):
        sys.stdout.write(json.dumps({"status": "no_crash", "message": "暂无崩溃记录"}, ensure_ascii=False, indent=2) + "\n")
        return
    try:
        with open(crash_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("status") == "open":
            sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(json.dumps({"status": "no_crash", "message": "最近崩溃已被标记为 resolved", "resolved_at": data.get("resolved_at")}, ensure_ascii=False, indent=2) + "\n")
    except Exception as e:
        sys.stdout.write(json.dumps({"status": "error", "message": f"读取失败: {e}"}, ensure_ascii=False, indent=2) + "\n")


def cmd_agent_status():
    """输出系统结构化运维状态供 AI 驾驶员使用"""
    import json
    from scheduler.agent_status import build_agent_status_snapshot
    
    with suppress_stdout():
        try:
            status_data = build_agent_status_snapshot()
            err = None
        except Exception as e:
            status_data = None
            err = str(e)
            
    if err:
        sys.stdout.write(json.dumps({"status": "error", "message": f"状态构建失败: {err}"}, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(json.dumps(status_data, ensure_ascii=False, indent=2))
    sys.stdout.write("\n")


def cmd_scan():
    """扫描信号（快链路）"""
    from scheduler.pipeline import run_scan, format_pipeline_report, format_trade_plan_report

    print("快速扫描...")
    from scheduler.auto_trader import run_locked_action
    result = run_locked_action(run_scan)
    print(format_pipeline_report(result))

    # 输出TradePlan报告
    import json as _json
    cache_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "signal_cache.json")
    if os.path.exists(cache_path):
        with open(cache_path, "r") as f:
            plan_data = _json.load(f)
        print("\n" + format_trade_plan_report(plan_data))

    # 输出决策报告
    if result.decisions:
        from strategy.decision import format_decision_report
        print("\n" + format_decision_report(result.decisions))

    return result


def cmd_execute():
    """执行交易"""
    from scheduler.pipeline import execute_trades, format_pipeline_report

    print("执行交易...")
    from scheduler.auto_trader import run_locked_action
    result = run_locked_action(execute_trades)
    print(format_pipeline_report(result))
    return result


def cmd_review():
    """每日复盘"""
    from scheduler.pipeline import run_review, format_pipeline_report

    print("每日复盘...")
    from scheduler.auto_trader import run_locked_action
    result = run_locked_action(run_review)
    review_text = getattr(result, "review_text", "")
    if review_text:
        print(review_text)
    print(format_pipeline_report(result))
    return result


def cmd_after_market():
    """收盘后分析：外围市场 + 新闻聚合 → 隔夜快照"""
    from data.overnight_snapshot import generate_overnight_snapshot, format_for_llm_prompt
    from signals.overnight import compute_overnight_signal

    print("收盘后分析...")
    print("-" * 65)

    # 1. 生成隔夜快照
    snap = generate_overnight_snapshot()
    prompt = format_for_llm_prompt(snap)
    print(prompt)

    # 2. 计算隔夜风险信号
    signal = compute_overnight_signal()
    print(f"\n隔夜风险信号: {signal.score:.0f}分 ({signal.risk_level})")
    print(f"  {signal.detail}")

    # 3. 保存结果摘要
    summary = {
        "date": snap.get("date", ""),
        "signal_score": signal.score,
        "risk_level": signal.risk_level,
        "detail": signal.detail,
        "prompt_preview": prompt[:500],
    }
    print(f"\n[OK] 隔夜快照已保存")
    return summary


def cmd_full():
    """全链路"""
    from scheduler.pipeline import run_daily_pipeline, format_pipeline_report

    print("全链路管道启动...")
    from scheduler.auto_trader import run_locked_action
    result = run_locked_action(run_daily_pipeline)
    print(format_pipeline_report(result))
    return result


def cmd_research_sync(args):
    """盘后宽股票池研究数据增量同步，不参与交易执行。"""
    from data.research_universe import refresh_research_universe, sync_research_universe

    job_started_at = time.monotonic()
    universe = refresh_research_universe(limit=args.research_universe_size, reuse_today=True)
    result = sync_research_universe(
        batch_size=args.research_batch_size,
        workers=args.research_workers,
        history_days=args.research_history_days,
        job_started_at=job_started_at,
    )
    result["universe_size"] = len(universe.get("codes") or [])
    print(json.dumps(result, ensure_ascii=False, indent=2))
    # 预算耗尽但所有已尝试标的成功属于正常续跑；真实的超时/旧数据/空数据
    # 仍使任务失败。last_sync保留partial和attempted，不能冒充全池已完成。
    progressing = (result.get("status") == "partial" and result.get("budget_exhausted")
                   and result.get("attempted", 0) > 0
                   and result.get("ok") == result.get("attempted"))
    return {"errors": [] if result.get("status") == "success" or progressing else ["research_sync"]}


def cmd_laya_text(args):
    """Laya本地财经文本情绪盘后评分；须盘后当天跑（新闻源不按日期过滤）。"""
    from datetime import datetime
    from strategy.laya_text import is_available, run_text_sentiment

    if not is_available():
        print("Laya 文本情绪未启用（LAYA_ENABLED != 1 或服务未起），跳过。")
        return {"errors": []}
    target = datetime.now().strftime("%Y-%m-%d")
    result = run_text_sentiment(target)
    if result is None:
        # 服务不可用或当日无候选：以非零退出码暴露，让 systemd/doctor 可见。
        print("Laya 文本情绪无结果（服务不可用/当日无候选），标记失败。")
        return {"errors": ["laya_text"]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"errors": []}


def cmd_adjusted_daily_sync(args):
    """同花顺市场数据包 -> 等比复权全市场日线库（旁路，不参与交易）。"""
    from data.adjusted_daily import sync
    try:
        summary = sync(full=True if getattr(args, "adjusted_full", False) else None)
    except Exception as exc:  # noqa: BLE001 - 以非零退出码暴露给 systemd
        print(f"复权日线同步失败: {type(exc).__name__}: {exc}")
        return {"errors": ["adjusted_daily_sync"]}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return {"errors": []}


def cmd_lottery(args):
    """体彩 NBA 纸面验证：出单 / 采集结算 / 导入历史账本（不下单）。"""
    from lottery import jobs
    try:
        if args.lottery_import:
            result = jobs.import_ledger(args.lottery_import)
            if result["pending_days"]:
                result["capture"] = jobs.run_capture(days=result["pending_days"])
        elif args.lottery_picks:
            result = jobs.run_picks(day=args.lottery_date)
        else:
            days = [args.lottery_date] if args.lottery_date else None
            result = jobs.run_capture(days=days)
    except Exception as exc:  # noqa: BLE001 - 以非零退出码暴露给 systemd
        print(f"体彩任务失败: {type(exc).__name__}: {exc}")
        return {"errors": ["lottery"]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"errors": []}


def cmd_style_shadow(args):
    """盘后风格池/因子分/大盘仓位上限影子记录（不下单）。"""
    from data.hithink import HiThinkClient
    from strategy.style_shadow import run_daily
    client = HiThinkClient(timeout=60)
    summary = run_daily(client=client if client.available else None)
    try:  # 行业集中度上限用的行业缓存：只补持仓+最新风格池里缺失的代码；失败只影响行业上限，不影响风格池
        from data.industry_map import live_codes, refresh_industry_map
        summary["industry_map"] = refresh_industry_map(live_codes())
    except Exception as exc:  # noqa: BLE001
        summary["industry_map"] = f"error: {type(exc).__name__}: {exc}"
    if summary.get("status") == "ok":
        # 学习闭环：按影子证据每周至多调整一次风格名额或持有期；失败不影响风格池本身。
        try:
            from strategy.style_allocator import run as run_allocator
            summary["allocation"] = run_allocator(summary.get("date"))
        except Exception as exc:  # noqa: BLE001
            summary["allocation"] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return {"errors": [] if summary.get("status") == "ok" else ["style_shadow"]}


def cmd_style_allocation_rollback(args):
    """撤销最近一次风格名额/持有期自动调整。"""
    from strategy.style_allocator import describe, rollback
    state = rollback()
    print("没有可撤销的调整" if state is None else f"已回滚，当前{describe(state)}")
    return {"errors": []}


def cmd_style_shadow_report(args):
    """风格池影子评估与晋级门槛报告（只读）。"""
    from strategy.style_shadow import evaluate, format_report
    try:
        report = evaluate()
    except FileNotFoundError:
        print("风格影子库尚未生成，请先运行 --style-shadow")
        return {"errors": []}
    print(format_report(report))
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return {"errors": []}


def cmd_backfill_kline(args):
    """全市场/研究池日线回填到本地 k_daily（资源自适应，不参与交易）。"""
    from data.universe_backfill import run_backfill

    result = run_backfill(
        universe=args.backfill_universe or "pool",
        full=args.backfill_full,
        start_date=args.backfill_start or "20160101",
        workers=args.backfill_workers,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    # 系统性失败（失败数≥成功数）才返回非零，个别 incomplete/failed 属于
    # 正常数据质量波动，留给 --backfill-full 修复，不把定时任务打成永久红。
    failed = result.get("failed", 0)
    ok = result.get("ok", 0)
    return {"errors": ["backfill_kline"] if failed > 0 and failed >= ok else []}


def cmd_db_maintenance(args):
    """数据库维护：完整性检查 + 在线备份 + 运维日志清理。"""
    from data.db_maintenance import run_db_maintenance

    result = run_db_maintenance(vacuum=bool(getattr(args, "db_vacuum", False)))
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return {"errors": [] if result.get("status") == "ok" else ["db_maintenance"]}


def cmd_factor_research(args):
    """本地因子检验、融合选股和共享资金回测；不接交易调度器。"""
    from pathlib import Path
    import pandas as pd
    from strategy.factor_research import FactorConfig, load_local_panel, run_factor_research
    from portfolio.factor_backtest import ExecutionConfig

    try:
        if args.factor_input:
            with open(args.factor_input, encoding="utf-8") as file:
                payload = json.load(file)
            panel = pd.DataFrame(payload["bars"] if isinstance(payload, dict) else payload)
            if args.stocks:
                panel = panel[panel["code"].astype(str).isin(args.stocks)]
        else:
            panel = load_local_panel(args.stocks, args.start_date, args.end_date)
        if args.factor_input:
            dates = pd.to_datetime(panel["date"], errors="raise")
            panel = panel[(dates >= args.start_date) & (dates <= args.end_date)]
            if isinstance(payload, dict):
                panel.attrs["calendar"] = [d for d in payload.get("calendar", []) if args.start_date <= d <= args.end_date] if "calendar" in payload else None
                panel.attrs["metadata"] = payload.get("metadata", {})
        if args.stocks:
            missing = sorted(set(args.stocks) - set(panel["code"].astype(str)))
            if missing:
                raise ValueError("所选日期范围缺少股票数据：" + ",".join(missing))
        config = FactorConfig(train_days=args.wf_train_days, valid_days=args.wf_valid_days,
                              rebalance_days=args.factor_rebalance_days, top_k=args.factor_top_k,
                              min_stocks=args.factor_min_stocks, fusion=args.factor_fusion,
                              neutralize=args.factor_neutralize)
        execution = ExecutionConfig(capital=args.capital, max_positions=args.factor_top_k,
                                    max_weight=min(0.2, 1 / args.factor_top_k) if args.factor_top_k > 0 else 0,
                                    mode=args.factor_execution)
        report = run_factor_research(panel, config, execution)
        errors = [report["execution_status"]] if report["execution_status"].startswith("incomplete_") else []
        result = {"report": report, "errors": errors}
        if args.factor_report:
            path = Path(args.factor_report).resolve()
            if path.suffix.lower() != ".json":
                raise ValueError("研究报告必须保存为 .json")
            # 已有报告作为实验记录保留，不覆盖输入或其他文件。
            encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as file:
                file.write(encoded)
            result = {"status": report["status"], "report_path": str(path),
                      "execution_status": report["execution_status"],
                      "strategy": report["strategy"]["metrics"],
                      "benchmark": report["equal_weight_benchmark"]["metrics"], "errors": errors}
        from research.cli import register_existing
        result["experiment_id"] = register_existing(report, "factor", parameters=report.get("config"))
    except Exception as exc:
        result = {"status": "error", "reason": str(exc), "errors": ["factor_research"]}
        try:
            from research.cli import register_failure
            from research.audit import fingerprint, records
            result["experiment_id"] = register_failure("factor", {"start": args.start_date, "end": args.end_date,
                "stocks": args.stocks, "top_k": args.factor_top_k, "train_days": args.wf_train_days,
                "valid_days": args.wf_valid_days, "fusion": args.factor_fusion,
                "neutralize": args.factor_neutralize, "rebalance_days": args.factor_rebalance_days,
                "min_stocks": args.factor_min_stocks, "capital": args.capital, "mode": args.factor_execution},
                str(exc), fingerprint(records(panel)) if "panel" in locals() else "unknown")
        except Exception:
            pass  # 档案不可写时仍保留原始研究失败，不掩盖诊断。
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return result


def cmd_ml_baseline(args):
    """读取本地日线，输出可复核的随机森林样本外研究报告。"""
    from strategy.ml_baseline import load_local_bars, run_baseline

    reports, errors = {}, []
    for code in args.stocks or ["600519"]:
        try:
            bars = load_local_bars(code, args.start_date, args.end_date)
            bars.attrs["code"] = code
            reports[code] = run_baseline(
                bars, train_days=args.wf_train_days, valid_days=args.wf_valid_days,
                validation=args.ml_validation, threshold=args.ml_threshold,
                commission=args.ml_commission, slippage=args.ml_slippage,
                stamp_tax=args.ml_stamp_tax,
            )
            from research.cli import register_existing
            reports[code]["experiment_id"] = register_existing(
                reports[code], "ml", parameters={"code": code, "train_days": args.wf_train_days,
                    "valid_days": args.wf_valid_days, "threshold": args.ml_threshold,
                    "validation": args.ml_validation, "commission": args.ml_commission,
                    "slippage": args.ml_slippage, "stamp_tax": args.ml_stamp_tax})
        except Exception as exc:
            reports[code] = {"status": "error", "reason": str(exc)}
            errors.append(code)
            try:
                from research.cli import register_failure
                reports[code]["experiment_id"] = register_failure("ml", {"code": code,
                    "start": args.start_date, "end": args.end_date, "train_days": args.wf_train_days,
                    "valid_days": args.wf_valid_days, "threshold": args.ml_threshold,
                    "validation": args.ml_validation}, str(exc))
            except Exception:
                pass
    result = {"reports": reports, "errors": errors}
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return result


def cmd_walk_forward(args):
    """walk-forward 滚动训练/验证回测：样本外口径评估，防样本内过拟合。"""
    from portfolio.fast_backtest import format_walk_forward_report, run_walk_forward

    codes = args.stocks or ["600519"]
    errors = []
    for code in codes:
        result = run_walk_forward(
            code,
            args.start_date,
            args.end_date,
            train_days=args.wf_train_days,
            valid_days=args.wf_valid_days,
        )
        if result is None:
            errors.append(code)
            continue
        print(format_walk_forward_report(result))
        print()
    return {"errors": errors}


def cmd_shadow_report(args):
    """影子策略排行榜与晋级候选（只读，不改变任何策略参数）。"""
    from data.database import Database
    from strategy.shadow_eval import evaluate_variants, promote_candidates
    min_days = getattr(args, "shadow_min_days", None) or 20
    min_buys = getattr(args, "shadow_min_buys", None) or 10
    with Database() as db:
        promote_candidates(db, min_days=min_days, min_buys=min_buys)
        leaderboard = evaluate_variants(db, min_days=min_days, min_buys=min_buys)
        candidates = [
            row[0] for row in db.conn.execute(
                "SELECT variant_id FROM shadow_promotions WHERE status='candidate'"
            ).fetchall()
        ]
    print(json.dumps({
        "leaderboard": leaderboard,
        "promotion_candidates": sorted(candidates),
    }, ensure_ascii=False, indent=2))


def cmd_shadow_decide(args):
    """影子晋级候选人工审批：只改候选状态，不自动切换正式策略参数。"""
    from data.database import Database
    from strategy.shadow_eval import decide_candidate
    approve = bool(args.shadow_approve)
    variant_id = args.shadow_approve or args.shadow_reject
    with Database() as db:
        outcome = decide_candidate(
            db, variant_id, approve=approve, note=args.shadow_note or ""
        )
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return {"errors": [] if outcome.get("ok") else ["shadow_decide"]}


def cmd_train_pooled_model(args):
    """训练宽股票池 pooled ML 影子模型，不参与交易执行。"""
    from strategy.pooled_ml import train_pooled_model

    result = train_pooled_model(
        min_symbols=args.pooled_min_symbols,
        min_rows=args.pooled_min_rows,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"errors": ["pooled_ml"] if result.get("status") != "ready" else []}


def cmd_pooled_ml_status():
    """查看 pooled ML 影子模型状态。"""
    from strategy.pooled_ml import get_pooled_model_status

    print(json.dumps(get_pooled_model_status(), ensure_ascii=False, indent=2))
    return {"errors": []}


def cmd_auto(args):
    """自动盯盘交易员"""
    from scheduler.auto_trader import run_auto_loop

    print("模拟盘自动盯盘交易员启动...")
    result = run_auto_loop(
        loop_interval=args.loop_interval,
        scan_interval=args.scan_interval,
        once=args.auto_once,
        force_scan=args.force_scan,
    )
    return result


def cmd_ai_agent(args):
    """AI 自主交易员（竞技场模式，纸面）：长驻循环 / 单轮 / dry-run"""
    from agent.runner import run_loop, run_once, run_reflect_once
    from agent.settings import AgentSettings

    settings = AgentSettings.from_env()
    if args.ai_agent_reflect or args.ai_agent_reflect_dry_run:
        result = run_reflect_once(settings, trade_date=args.date, dry_run=args.ai_agent_reflect_dry_run)
        if args.ai_agent_reflect_dry_run:
            print(result.get("prompt", ""))
            print("-" * 65)
        print(json.dumps({k: v for k, v in result.items() if k not in ("prompt", "raw_response")}, ensure_ascii=False, indent=2, default=str))
        return {"errors": [result["error"]]} if result.get("status") == "error" else result
    if args.ai_agent:
        print(f"AI 交易员循环启动 agent={settings.agent_id} model={settings.model} enabled={settings.enabled}")
        return run_loop(settings)
    result = run_once(settings, dry_run=args.ai_agent_dry_run)
    if args.verbose:
        print(result.get("prompt", ""))
        print("-" * 65)
        print(result.get("raw_response") or "(无模型输出)")
        print("-" * 65)
    summary = {k: v for k, v in result.items() if k not in ("prompt", "raw_response")}
    summary["prompt_chars"] = len(result.get("prompt") or "")
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return {"errors": [result["error"]]} if result.get("status") == "error" else result


def cmd_health():
    """系统健康检查"""
    from scheduler.health import run_health_check, format_health_report

    items = run_health_check()
    print(format_health_report(items))
    return {"errors": [i.name for i in items if (not i.ok and i.required)]}


def cmd_watchdog():
    """自动盯盘运行态检查"""
    from scheduler.watchdog import run_auto_watchdog, format_watchdog_report

    items = run_auto_watchdog()
    print(format_watchdog_report(items))
    return {"errors": [i.name for i in items if i.severity == "critical"]}


def cmd_doctor(args):
    """自动盯盘巡检自愈"""
    from scheduler.doctor import run_auto_doctor, format_doctor_report

    result = run_auto_doctor(
        recover=not args.no_recover,
        force_scan=args.force_scan,
        auto_pause_on_failure=not args.no_auto_pause_on_failure,
        repair_closure=not args.no_closure_repair,
    )
    print(format_doctor_report(result))
    return {"errors": result.get("after_critical", []) + result.get("closure_after_critical", [])}


def cmd_windows_tasks(args):
    """生成Windows无人值守计划任务脚本"""
    from scheduler.windows_tasks import (
        format_windows_task_summary,
        generate_windows_task_scripts,
    )

    paths = generate_windows_task_scripts(
        project_dir=os.path.dirname(os.path.abspath(__file__)),
        output_dir=args.task_output_dir,
        python_cmd=args.python_cmd,
        task_prefix=args.task_prefix,
        report_days=args.report_days,
    )
    print(format_windows_task_summary(paths))
    return {"paths": paths}


def cmd_unattended_status(args):
    """检查Windows无人值守状态"""
    from scheduler.windows_tasks import format_unattended_status, run_unattended_status

    items = run_unattended_status(
        project_dir=os.path.dirname(os.path.abspath(__file__)),
        output_dir=args.task_output_dir,
        task_prefix=args.task_prefix,
    )
    print(format_unattended_status(items))
    return {"errors": [i.name for i in items if i.severity == "critical"]}


def cmd_linux_tasks(args):
    """生成Ubuntu/Hermes无人值守systemd用户任务脚本"""
    from scheduler.linux_tasks import (
        format_linux_task_summary,
        generate_linux_task_scripts,
    )

    paths = generate_linux_task_scripts(
        project_dir=os.path.dirname(os.path.abspath(__file__)),
        output_dir=args.task_output_dir,
        python_cmd=args.python_cmd,
        service_prefix=args.service_prefix,
        report_days=args.report_days,
        hermes_env_file=args.hermes_env_file,
    )
    print(format_linux_task_summary(paths))
    return {"paths": paths}


def cmd_linux_unattended_status(args):
    """检查Ubuntu/Hermes无人值守状态"""
    from scheduler.linux_tasks import (
        format_linux_unattended_status,
        run_linux_unattended_status,
    )

    items = run_linux_unattended_status(
        project_dir=os.path.dirname(os.path.abspath(__file__)),
        output_dir=args.task_output_dir,
        service_prefix=args.service_prefix,
    )
    print(format_linux_unattended_status(items))
    return {"errors": [i.name for i in items if i.severity == "critical"]}


def cmd_paper_ready(args):
    """模拟盘AI交易员就绪检查"""
    from scheduler.readiness import format_paper_readiness, run_paper_readiness

    result = run_paper_readiness(
        report_days=args.report_days,
        report_end_date=args.report_end_date,
        rehearsal_days=args.rehearsal_days,
        task_output_dir=args.task_output_dir,
        task_prefix=args.task_prefix,
        service_prefix=args.service_prefix,
        unattended_platform=args.unattended_platform,
        project_dir=os.path.dirname(os.path.abspath(__file__)),
    )
    print(format_paper_readiness(result))
    return {"errors": result["overall"].get("critical", [])}


def cmd_paper_bootstrap(args):
    """模拟盘AI交易员启动引导"""
    from scheduler.bootstrap import format_paper_bootstrap, run_paper_bootstrap

    result = run_paper_bootstrap(
        project_dir=os.path.dirname(os.path.abspath(__file__)),
        task_output_dir=args.task_output_dir,
        python_cmd=args.python_cmd,
        task_prefix=args.task_prefix,
        service_prefix=args.service_prefix,
        unattended_platform=args.unattended_platform,
        hermes_env_file=args.hermes_env_file,
        report_days=args.report_days,
        report_end_date=args.report_end_date,
        rehearsal_days=args.rehearsal_days,
        rehearsal_start_date=args.rehearsal_start_date,
    )
    print(format_paper_bootstrap(result))
    return {"errors": result.get("errors", [])}


def cmd_auto_control(args, action: str):
    """自动盯盘暂停/恢复/状态"""
    from scheduler.control import (
        format_auto_control_state,
        get_auto_control_state,
        pause_auto_trader,
        resume_auto_trader,
    )

    if action == "pause":
        state = pause_auto_trader(reason=args.reason or "manual pause")
    elif action == "resume":
        state = resume_auto_trader(reason=args.reason or "manual resume")
    else:
        state = get_auto_control_state()
    print(format_auto_control_state(state))
    return {"state": state}


def cmd_ai_report(args):
    """AI交易员模拟盘试运行报告"""
    from review.ai_trader_report import generate_ai_trader_report

    result = generate_ai_trader_report(
        days=args.report_days,
        end_date=args.report_end_date,
        save=True,
    )
    print(result["markdown"])
    paths = result.get("paths") or {}
    if paths.get("markdown"):
        print(f"\n报告已保存: {paths['markdown']}")
    if paths.get("json"):
        print(f"JSON已保存: {paths['json']}")
    return result


def cmd_ops_status(args):
    """自动盯盘运维状态汇总"""
    from scheduler.ops_status import format_ops_status, run_ops_status

    result = run_ops_status(
        report_days=args.report_days,
        report_end_date=args.report_end_date,
        save_report=True,
    )
    print(format_ops_status(result, include_sections=args.verbose))
    return {"errors": ["ops_status"] if result["overall"]["level"] == "critical" else []}


def cmd_closure_check(args):
    """正式模拟盘日内闭环缺口诊断"""
    from scheduler.closure_check import format_closure_check, run_closure_check

    result = run_closure_check(date=args.closure_date)
    print(format_closure_check(result))
    return {"errors": result["overall"].get("critical", [])}


def cmd_closure_repair(args):
    """正式模拟盘闭环缺口自愈"""
    from scheduler.closure_repair import format_closure_repair, run_closure_repair

    result = run_closure_repair(
        date=args.closure_date,
        recover=not args.no_recover,
    )
    print(format_closure_repair(result))
    return {"errors": result["after"]["overall"].get("critical", [])}


def cmd_realtime():
    """事件驱动交易员"""
    import asyncio
    from realtime.event_driven_trader import main

    print("事件驱动交易员启动...")
    print("实时行情监控 + 异步事件处理")
    print("按 Ctrl+C 退出")
    asyncio.run(main())


def cmd_auto_rehearsal(args):
    """自动盯盘连续演练"""
    from scheduler.rehearsal import run_auto_rehearsal

    result = run_auto_rehearsal(
        days=args.rehearsal_days,
        start_date=args.rehearsal_start_date,
        save_report=True,
    )
    print(result["report"]["markdown"])
    print(f"\n演练数据库: {result['db_path']}")
    paths = result["report"].get("paths") or {}
    if paths.get("markdown"):
        print(f"演练报告: {paths['markdown']}")
    return result


def cmd_paper_observe(args):
    """正式模拟盘有限轮观察"""
    os.environ["BROKER_MODE"] = "paper"
    from scheduler.paper_observer import format_paper_observer, run_paper_observer

    result = run_paper_observer(
        cycles=args.observe_cycles,
        interval=args.observe_interval,
        force_scan=args.force_scan,
        log_file=args.observe_log,
        save_report=not args.no_observe_report,
        report_days=args.report_days,
        report_end_date=args.report_end_date,
    )
    print(format_paper_observer(result))
    return {"errors": result.get("errors", [])}


def cmd_stop_check():
    """与自动循环共用严格报价校验和止损执行。"""
    from scheduler.auto_trader import check_stops_once, run_locked_action
    result = run_locked_action(check_stops_once)
    if result.get("skipped"):
        print(result.get("skip_reason", "止损巡检已跳过"))
        return result
    print(f"止损巡检: 持仓{result.get('checked', 0)}只 卖出{result.get('sold', 0)}笔")
    if result.get('error'):
        print(result['error'])
    return {**result, 'errors': [result['error']] if result.get('error') else []}


def cmd_account():
    """查看账户状态"""
    from execution.paper_account import PaperAccount

    account = PaperAccount()

    # 尝试获取实时价格
    prices = {}
    for code in account.positions:
        try:
            from data.realtime import get_realtime
            quote = get_realtime([code])  # 【Phase1-Task4】统一传入list参数
            if quote and quote[0].price > 0:
                prices[code] = quote[0].price
        except Exception:
            pass

    print(account.format_status(prices if prices else None))

    # 盈亏汇总
    pnl = account.pnl_summary(prices if prices else None)
    print(f"\n总盈亏: {pnl['pnl']:+,.0f} ({pnl['pnl_pct']:+.2%})")


def cmd_risk():
    """查看风控状态（只读，不写入任何风控状态文件）"""
    from risk.drawdown import DrawdownController
    from risk.stop_loss import StopLossManager
    from execution.paper_account import PaperAccount

    dc = DrawdownController()
    account = PaperAccount()

    # 只读展示：不调用 dc.update()，避免"查看状态"这一动作改写回撤峰值/最大回撤
    total_assets = account.total_assets()
    dc.preview(total_assets)
    print(dc.format_status(total_assets))

    # 止损止盈概览
    if account.positions:
        prices = {}
        for code in account.positions:
            try:
                from data.realtime import get_realtime
                quote = get_realtime([code])  # 【Phase1-Task4】统一传入list参数
                if quote and quote[0].price > 0:
                    prices[code] = quote[0].price
            except Exception:
                pass

        if prices:
            slm = StopLossManager()
            print("\n" + slm.format_stop_summary(account.positions, prices))


def cmd_backtest(args):
    """运行回测"""
    from portfolio.backtest import SimpleBacktestEngine
    from portfolio.report import generate_full_report

    stock_codes = args.stocks or ["600519", "000001", "300750"]

    print(f"回测股票: {stock_codes}")
    print(f"回测区间: {args.start_date} ~ {args.end_date}")
    print(f"决策模式: {args.mode} | 初始资金: {args.capital:,.0f}")
    if args.mode == "strategy":
        print(f"策略: {args.strategy}")
    print("-" * 65)

    # 策略模式需要加载策略
    strategy = None
    if args.mode == "strategy":
        from strategy.strategies import get_strategy
        strategy = get_strategy(args.strategy)
        print(f"已加载策略: {strategy.describe()}")

    engine = SimpleBacktestEngine(
        initial_capital=args.capital,
        max_stocks=5,
        stop_loss=-0.08,
        take_profit=0.10,
        use_atr=True,
        signal_interval=5,
        strategy=strategy,
    )

    result = engine.run(
        stock_codes=stock_codes,
        start_date=args.start_date,
        end_date=args.end_date,
        decision_mode=args.mode,
    )

    print(generate_full_report(result))
    return result


def cmd_list_strategies():
    """列出可用于回测的技术策略。"""
    from strategy.strategies import list_strategies

    print("可用技术策略:")
    for item in list_strategies():
        regimes = "/".join(item.get("regimes", []))
        print(
            f"- {item['name']}: {item['display']} v{item['version']} "
            f"| {item.get('category', '未分类')} | 适用: {regimes} | 风险: {item.get('risk', 'unknown')}"
        )


def cmd_optimize(args):
    """策略优化模式"""
    from strategy.strategies import get_strategy
    from strategy.optimizer import StrategyOptimizer
    from portfolio.backtest import SimpleBacktestEngine

    stock_codes = args.stocks or ["600519", "000001", "300750"]

    print(f"策略优化模式")
    print(f"策略: {args.strategy}")
    print(f"优化轮数: {args.rounds}")
    print(f"回测股票: {stock_codes}")
    print(f"回测区间: {args.start_date} ~ {args.end_date}")
    print("-" * 65)

    # 加载策略
    strategy = get_strategy(args.strategy)
    print(f"已加载策略: {strategy.describe()}")

    # 创建回测引擎
    engine = SimpleBacktestEngine(
        initial_capital=args.capital,
        max_stocks=5,
        stop_loss=-0.08,
        take_profit=0.10,
        use_atr=True,
        signal_interval=5,
        strategy=strategy,
    )

    # 创建优化器
    optimizer = StrategyOptimizer(strategy, engine)

    # 运行优化
    result = optimizer.optimize(
        stock_codes=stock_codes,
        start_date=args.start_date,
        end_date=args.end_date,
        max_rounds=args.rounds,
    )

    # 输出报告
    print(optimizer.format_optimization_report(result))
    return result


def main():
    parser = argparse.ArgumentParser(
        description="A股量化系统",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python main.py                # 全链路（默认）
  python main.py --full         # 全链路
  python main.py --scan         # 只扫描信号
  python main.py --execute      # 只执行交易
  python main.py --review       # 每日复盘
  python main.py --account      # 查看账户
  python main.py --risk         # 查看风控
  python main.py --backtest --stocks 600519 000001 --start-date 2024-01-01 --end-date 2024-12-31
  python main.py --backtest --mode strategy --strategy zt_reversal --stocks 600519 000001
  python main.py --optimize --strategy zt_reversal --stocks 600519 000001 --rounds 3
  python main.py --after-market
  python main.py --auto        # 自动盯盘循环（模拟盘）
  python main.py --auto-once   # 自动盯盘单轮测试
  python main.py --auto-rehearse # 连续多日自动盯盘演练（隔离数据库）
  python main.py --paper-observe # 有限轮正式模拟盘观察（默认模拟盘）
  python main.py --health      # 检查自动盯盘运行条件
  python main.py --watchdog    # 检查自动盯盘是否停滞/漏扫/漏复盘
  python main.py --doctor      # Watchdog巡检并尝试触发一轮自愈
  python main.py --windows-tasks # 生成Windows计划任务脚本
  python main.py --unattended-status # 检查无人值守脚本/任务/日志
  python main.py --linux-tasks # 生成Ubuntu/Hermes systemd用户任务脚本
  python main.py --linux-unattended-status # 检查Ubuntu/Hermes无人值守状态
  python main.py --paper-ready --unattended-platform linux
  python main.py --paper-ready # 模拟盘AI交易员上线前就绪检查
  python main.py --paper-bootstrap # 生成脚本+演练+就绪门禁
  python main.py --auto-pause --reason "观察行情"
  python main.py --auto-resume
  python main.py --ai-report   # 最近5天AI交易员试运行报告
  python main.py --ops-status  # 健康/Watchdog/报告一页汇总
  python main.py --closure-check # 检查今日正式模拟盘闭环缺口
  python main.py --closure-repair # 在安全窗口内尝试补齐闭环缺口
  python main.py --ai-agent-dry-run --verbose # AI自主交易员干跑一轮（不成交），详见 docs/ai-agent.md
  python main.py --ai-agent-reflect-dry-run   # AI自主交易员复盘干跑（打印提示词与结果，不写库）
        """,
    )

    group = parser.add_mutually_exclusive_group()
    group.add_argument("--scan", action="store_true", help="扫描信号（快链路90秒）")
    group.add_argument("--crash-info", action="store_true", help="输出最近一次系统崩溃信息(JSON)")
    group.add_argument("--agent-status", action="store_true", help="输出系统结构化运维状态(JSON)")
    group.add_argument("--prefetch", action="store_true", help="盘前数据预热（慢链路）")
    group.add_argument("--execute", action="store_true", help="执行交易（风控+模拟盘）")
    group.add_argument("--review", action="store_true", help="每日复盘")
    group.add_argument("--full", action="store_true", help="全链路（默认）")
    group.add_argument("--account", action="store_true", help="查看账户状态")
    group.add_argument("--risk", action="store_true", help="查看风控状态")
    group.add_argument("--backtest", action="store_true", help="运行回测")
    group.add_argument("--walk-forward", action="store_true", help="walk-forward滚动训练/验证回测（样本外口径，防过拟合）")
    group.add_argument("--ml-baseline", action="store_true", help="本地只读随机森林研究：14特征、时间验证、T+1与扣费收益(JSON)")
    group.add_argument("--factor-research", action="store_true", help="因子检验→融合选股→共享资金组合回测(JSON)，不参与自动交易")
    group.add_argument("--optimize", action="store_true", help="策略优化模式")
    group.add_argument("--after-market", action="store_true", help="收盘后分析（外围市场+新闻）")
    group.add_argument("--research-sync", action="store_true", help="盘后增量同步宽股票池研究数据，不参与交易")
    group.add_argument("--backfill-kline", action="store_true", help="全市场/研究池日线回填到本地库（资源自适应，不参与交易）")
    parser.add_argument("--backfill-universe", choices=["pool", "all", "active"], default=None, help="回填股票池: pool=研究池 all=全部A股 active=活跃股，默认pool")
    parser.add_argument("--backfill-full", action="store_true", help="全区间重拉并修复中间缺口（默认只补尾部增量）")
    parser.add_argument("--backfill-start", default=None, help="全区间起点 YYYYMMDD，默认20160101")
    parser.add_argument("--backfill-workers", type=int, default=None, help="回填并发数，默认按CPU/内存自适应")
    group.add_argument("--train-pooled-model", action="store_true", help="盘后训练 pooled ML 影子模型，不参与交易")
    group.add_argument("--pooled-ml-status", action="store_true", help="查看 pooled ML 影子模型状态")
    group.add_argument("--db-maintenance", action="store_true", help="数据库维护：完整性检查+在线备份+运维日志清理，不参与交易")
    group.add_argument("--laya-text", action="store_true", help="Laya本地财经文本情绪盘后评分（须盘后当天跑，新闻源不按日期过滤）")
    group.add_argument("--adjusted-daily-sync", action="store_true", help="同步同花顺市场数据包到等比复权全市场日线库（旁路，不参与交易）")
    parser.add_argument("--adjusted-full", action="store_true", help="与 --adjusted-daily-sync 合用：强制下载10年全量并重建")
    group.add_argument("--style-shadow", action="store_true", help="盘后风格池/因子分/大盘仓位上限影子记录（不下单）")
    group.add_argument("--style-shadow-report", action="store_true", help="风格池影子评估与晋级门槛报告（只读）")
    group.add_argument("--style-allocation-rollback", action="store_true", help="撤销最近一次风格名额/持有期自动调整")
    parser.add_argument("--json", action="store_true", help="与 --style-shadow-report 合用：同时输出JSON")
    group.add_argument("--lottery-picks", action="store_true", help="体彩NBA：抓盘口并在截止前记录纸面注单（不下单）")
    group.add_argument("--lottery-capture", action="store_true", help="体彩NBA：采集收盘国际线与比分并结算纸面注单")
    group.add_argument("--lottery-import", metavar="LEDGER_CSV", default=None, help="体彩NBA：导入 nba-prediction-lab 的 ledger.csv")
    parser.add_argument("--lottery-date", default=None, help="体彩任务的竞彩销售日 YYYY-MM-DD，默认今天/最近两天")
    group.add_argument("--db-vacuum", action="store_true", help="DB维护时执行VACUUM回收空间（建议每周一次）")
    group.add_argument("--shadow-report", action="store_true", help="查看影子策略排行榜与晋级候选(JSON)")
    group.add_argument("--shadow-approve", metavar="VARIANT_ID", default=None, help="批准影子晋级候选（人工闭环，只记审批不改正式参数）")
    group.add_argument("--shadow-reject", metavar="VARIANT_ID", default=None, help="拒绝影子晋级候选（人工闭环）")
    group.add_argument("--stop-check", action="store_true", help="盘中止损巡检")
    group.add_argument("--auto", action="store_true", help="自动盯盘交易员（循环运行，默认模拟盘）")
    group.add_argument("--auto-once", action="store_true", help="自动盯盘交易员（只运行一轮，用于测试）")
    group.add_argument("--ai-agent", action="store_true", help="AI自主交易员竞技场（独立纸面账户长驻循环，需 AGENT_ENABLED=1）")
    group.add_argument("--ai-agent-once", action="store_true", help="AI自主交易员单轮决策（盘外自动降级为dry-run）")
    group.add_argument("--ai-agent-dry-run", action="store_true", help="AI自主交易员干跑：构建观察+调用模型+护栏，不成交")
    group.add_argument("--ai-agent-reflect", action="store_true", help="AI自主交易员每日复盘（默认今天，可配 --date 补跑；已复盘的日期不重复）")
    group.add_argument("--ai-agent-reflect-dry-run", action="store_true", help="AI自主交易员复盘干跑：打印提示词与解析结果，不写任何东西")
    parser.add_argument("--date", default=None, help="复盘日期 YYYY-MM-DD（配合 --ai-agent-reflect*）")
    group.add_argument("--auto-rehearse", action="store_true", help="连续多日自动盯盘演练（隔离数据库）")
    group.add_argument("--paper-observe", action="store_true", help="有限轮正式模拟盘观察（写入正式库，默认模拟盘）")
    group.add_argument("--health", action="store_true", help="系统健康检查")
    group.add_argument("--watchdog", action="store_true", help="自动盯盘运行态检查")
    group.add_argument("--doctor", action="store_true", help="自动盯盘巡检自愈")
    group.add_argument("--windows-tasks", action="store_true", help="生成Windows无人值守计划任务脚本")
    group.add_argument("--unattended-status", action="store_true", help="检查Windows无人值守脚本/任务/日志")
    group.add_argument("--linux-tasks", action="store_true", help="生成Ubuntu/Hermes systemd用户任务脚本")
    group.add_argument("--linux-unattended-status", action="store_true", help="检查Ubuntu/Hermes无人值守脚本/systemd/日志")
    group.add_argument("--paper-ready", action="store_true", help="模拟盘AI交易员上线前就绪检查")
    group.add_argument("--paper-bootstrap", action="store_true", help="模拟盘启动引导（脚本+演练+门禁）")
    group.add_argument("--auto-pause", action="store_true", help="暂停盘中自动交易动作")
    group.add_argument("--auto-resume", action="store_true", help="恢复盘中自动交易动作")
    group.add_argument("--auto-control", action="store_true", help="查看自动盯盘控制状态")
    group.add_argument("--ai-report", action="store_true", help="AI交易员模拟盘试运行报告")
    group.add_argument("--ops-status", action="store_true", help="自动盯盘运维状态汇总")
    group.add_argument("--closure-check", action="store_true", help="正式模拟盘日内闭环缺口诊断")
    group.add_argument("--closure-repair", action="store_true", help="正式模拟盘闭环缺口自愈")
    group.add_argument("--realtime", action="store_true", help="事件驱动交易员（实时行情+异步）")
    group.add_argument("--list-strategies", action="store_true", help="列出可用于回测的技术策略")
    group.add_argument("--web", action="store_true", help="启动 Web 可视化仪表盘大屏")
    group.add_argument("--resolve-crash", action="store_true", help="标记最近系统崩溃已解决并复原")

    parser.add_argument("--start-date", default="2024-01-01", help="回测开始日期")
    parser.add_argument("--end-date", default="2024-12-31", help="回测结束日期")
    parser.add_argument("--wf-train-days", type=int, default=250, help="walk-forward训练窗K线数")
    parser.add_argument("--wf-valid-days", type=int, default=60, help="walk-forward验证窗K线数")
    parser.add_argument("--ml-validation", choices=["walk_forward", "holdout"], default="walk_forward", help="ML滚动验证或单次时间留出")
    parser.add_argument("--ml-threshold", type=float, default=0.55, help="ML基线做多概率阈值，运行前固定")
    parser.add_argument("--ml-commission", type=float, default=0.0003, help="ML基线单边佣金率")
    parser.add_argument("--ml-slippage", type=float, default=0.001, help="ML基线单边滑点率")
    parser.add_argument("--ml-stamp-tax", type=float, default=0.0005, help="ML基线卖出印花税率，整段采用同一费率")
    parser.add_argument("--factor-input", default=None, help="可选历史面板JSON；默认只读本地k_daily")
    parser.add_argument("--factor-report", default=None, help="保存完整研究JSON到新文件，不覆盖已有报告")
    parser.add_argument("--factor-top-k", type=int, default=5, help="多因子目标持仓数，单股目标权重上限20%%")
    parser.add_argument("--factor-min-stocks", type=int, default=5, help="有效横截面至少包含的股票数，不小于5")
    parser.add_argument("--factor-rebalance-days", type=int, default=5, help="每N个面板交易日调仓；同时作为因子收益标签期限")
    parser.add_argument("--factor-fusion", choices=["ic_weighted", "equal"], default="ic_weighted", help="按训练RankIC加权或方向校正后等权")
    parser.add_argument("--factor-neutralize", action="store_true", help="使用逐日行业/市值元数据中性化；缺失则报错")
    parser.add_argument("--factor-execution", choices=["strict", "research"], default="strict", help="strict缺元数据不成交；research允许明确标记的近似成交")
    from config import INITIAL_CAPITAL
    parser.add_argument("--capital", type=float, default=INITIAL_CAPITAL, help="初始资金（默认10万元）")
    parser.add_argument("--mode", choices=["weighted", "llm", "strategy"], default="weighted", help="决策模式")
    parser.add_argument("--stocks", nargs="+", help="回测股票列表")
    parser.add_argument("--strategy", default="zt_reversal", help="策略名称（用于 strategy 模式）")
    parser.add_argument("--rounds", type=int, default=3, help="优化轮数（用于 optimize 模式）")
    parser.add_argument("--research-universe-size", type=int, default=None, help="研究股票池上限，默认800")
    parser.add_argument("--research-batch-size", type=int, default=None, help="单次研究K线同步数量，默认全池按新鲜度补齐，受任务预算限制")
    parser.add_argument("--research-workers", type=int, default=None, help="研究K线同步并发数；当前为保护数据源固定串行")
    parser.add_argument("--research-history-days", type=int, default=None, help="研究K线补齐自然日范围，默认730")
    parser.add_argument("--pooled-min-symbols", type=int, default=5, help="pooled ML最少股票数")
    parser.add_argument("--pooled-min-rows", type=int, default=500, help="pooled ML最少特征样本数")
    parser.add_argument("--loop-interval", type=int, default=None, help="自动盯盘主循环间隔秒数")
    parser.add_argument("--scan-interval", type=int, default=None, help="自动盯盘盘中扫描间隔秒数")
    parser.add_argument("--force-scan", action="store_true", help="自动盯盘单轮中强制执行盘中扫描")
    parser.add_argument("--no-recover", action="store_true", help="Doctor只巡检，不触发自愈")
    parser.add_argument("--no-auto-pause-on-failure", action="store_true", help="Doctor自愈失败后不自动暂停")
    parser.add_argument("--no-closure-repair", action="store_true", help="Doctor不执行闭环缺口自愈")
    parser.add_argument("--task-output-dir", default=None, help="无人值守脚本输出目录")
    parser.add_argument("--task-prefix", default="AlphaPilot", help="Windows计划任务名前缀")
    parser.add_argument("--service-prefix", default="alpha-pilot", help="Linux systemd用户任务名前缀")
    parser.add_argument("--hermes-env-file", default="$HOME/.hermes/.env", help="Hermes环境变量文件")
    parser.add_argument("--unattended-platform", choices=["windows", "linux"], default="windows", help="paper-ready/bootstrap使用的无人值守平台")
    parser.add_argument("--python-cmd", default="python3" if sys.platform != "win32" else "python", help="无人值守任务使用的Python命令")
    parser.add_argument("--reason", default="", help="暂停/恢复原因")
    parser.add_argument("--shadow-note", default="", help="影子审批备注（配合 --shadow-approve/--shadow-reject）")
    parser.add_argument("--report-days", type=int, default=5, help="AI交易员报告回看天数")
    parser.add_argument("--report-end-date", default=None, help="AI交易员报告结束日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--rehearsal-days", type=int, default=5, help="自动盯盘演练天数")
    parser.add_argument("--rehearsal-start-date", default=None, help="自动盯盘演练起始日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--observe-cycles", type=int, default=3, help="正式模拟盘观察轮数")
    parser.add_argument("--observe-interval", type=int, default=60, help="正式模拟盘观察轮间隔秒数")
    parser.add_argument("--observe-log", default=None, help="正式模拟盘观察日志路径")
    parser.add_argument("--no-observe-report", action="store_true", help="正式模拟盘观察结束后不生成报告")
    parser.add_argument("--closure-date", default=None, help="闭环缺口诊断日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--verbose", action="store_true", help="输出详细分段报告")
    parser.add_argument("--host", default="127.0.0.1", help="Web 仪表盘服务 IP")
    parser.add_argument("--port", type=int, default=8000, help="Web 仪表盘服务端口")
    parser.add_argument("--web-reload", action="store_true", help="启用 Web 服务器自动热重载")

    group.add_argument("--research-audit", action="store_true", help="审计本地研究数据或登记历史报告")
    group.add_argument("--research-compare", action="store_true", help="更新隔离的规则/LLM/ETF对照")
    group.add_argument("--research-report", action="store_true", help="只读查询实验档案和研究健康")
    parser.add_argument("--research-input", help="本地JSON：bars/calendar/metadata；不下载行情")
    parser.add_argument("--research-import", help="与research-audit搭配，登记旧JSON报告而不修改原文件")
    parser.add_argument("--research-archive", action="store_true", help="与research-audit和research-id搭配归档实验，不删除报告")
    parser.add_argument("--research-db", help="独立研究SQLite路径")
    parser.add_argument("--research-id", help="继续/查询已有实验")
    parser.add_argument("--research-parent", help="关联上次实验ID")
    parser.add_argument("--research-hypothesis", help="稳定的研究假设标识")
    parser.add_argument("--research-as-of", help="仅计算至该已收盘日期 YYYY-MM-DD")
    parser.add_argument("--research-start", help="新实验开始日期 YYYY-MM-DD")
    parser.add_argument("--research-retrospective", action="store_true", help="历史复查，允许导入扫描，不能声称新样本外验证")
    parser.add_argument("--research-limit", type=int, default=100)
    parser.add_argument("--research-offset", type=int, default=0)
    args = parser.parse_args()

    # 纯净 JSON 输出模式，用于 agent/Web API 对接，静默所有调试与欢迎语输出
    is_silent = (getattr(args, "agent_status", False) or getattr(args, "crash_info", False)
                 or getattr(args, "resolve_crash", False) or args.ml_baseline or args.factor_research
                 or args.research_audit or args.research_compare or args.research_report)
    if is_silent:
        logging.getLogger().setLevel(logging.WARNING)
    else:
        print(f"A股量化系统 | {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("=" * 65)

    # 默认全链路
    if args.research_audit or args.research_compare or args.research_report:
        from research.cli import run as run_research
        result = run_research(args)
    elif args.crash_info:
        cmd_crash_info()
        return
    elif args.agent_status:
        cmd_agent_status()
        return
    elif args.resolve_crash:
        cmd_resolve_crash(args)
        return
    elif args.scan:
        result = cmd_scan()
    elif args.prefetch:
        from scheduler.pipeline import prefetch, format_pipeline_report
        print("盘前数据预热...")
        result = prefetch()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    elif args.execute:
        result = cmd_execute()
    elif args.after_market:
        result = cmd_after_market()
    elif args.research_sync:
        result = cmd_research_sync(args)
    elif args.backfill_kline:
        result = cmd_backfill_kline(args)
    elif args.db_maintenance:
        result = cmd_db_maintenance(args)
    elif args.train_pooled_model:
        result = cmd_train_pooled_model(args)
    elif args.pooled_ml_status:
        result = cmd_pooled_ml_status()
    elif args.shadow_report:
        result = cmd_shadow_report(args)
    elif args.shadow_approve or args.shadow_reject:
        result = cmd_shadow_decide(args)
    elif args.review:
        result = cmd_review()
    elif args.account:
        cmd_account()
        return
    elif args.risk:
        cmd_risk()
        return
    elif args.backtest:
        result = cmd_backtest(args)
    elif args.walk_forward:
        result = cmd_walk_forward(args)
    elif args.ml_baseline:
        result = cmd_ml_baseline(args)
    elif args.factor_research:
        result = cmd_factor_research(args)
    elif args.list_strategies:
        cmd_list_strategies()
        return
    elif args.optimize:
        result = cmd_optimize(args)
    elif args.stop_check:
        result = cmd_stop_check()
    elif args.auto or args.auto_once:
        result = cmd_auto(args)
    elif args.ai_agent or args.ai_agent_once or args.ai_agent_dry_run or args.ai_agent_reflect or args.ai_agent_reflect_dry_run:
        result = cmd_ai_agent(args)
    elif args.auto_rehearse:
        result = cmd_auto_rehearsal(args)
    elif args.paper_observe:
        result = cmd_paper_observe(args)
    elif args.health:
        result = cmd_health()
    elif args.watchdog:
        result = cmd_watchdog()
    elif args.doctor:
        result = cmd_doctor(args)
    elif args.windows_tasks:
        result = cmd_windows_tasks(args)
    elif args.unattended_status:
        result = cmd_unattended_status(args)
    elif args.linux_tasks:
        result = cmd_linux_tasks(args)
    elif args.linux_unattended_status:
        result = cmd_linux_unattended_status(args)
    elif args.paper_ready:
        result = cmd_paper_ready(args)
    elif args.paper_bootstrap:
        result = cmd_paper_bootstrap(args)
    elif args.auto_pause:
        result = cmd_auto_control(args, "pause")
    elif args.auto_resume:
        result = cmd_auto_control(args, "resume")
    elif args.auto_control:
        result = cmd_auto_control(args, "status")
    elif args.ai_report:
        result = cmd_ai_report(args)
    elif args.ops_status:
        result = cmd_ops_status(args)
    elif args.closure_check:
        result = cmd_closure_check(args)
    elif args.closure_repair:
        result = cmd_closure_repair(args)
    elif args.laya_text:
        result = cmd_laya_text(args)
    elif args.adjusted_daily_sync:
        result = cmd_adjusted_daily_sync(args)
    elif args.style_shadow:
        result = cmd_style_shadow(args)
    elif args.style_shadow_report:
        result = cmd_style_shadow_report(args)
    elif args.style_allocation_rollback:
        result = cmd_style_allocation_rollback(args)
    elif args.lottery_picks or args.lottery_capture or args.lottery_import:
        result = cmd_lottery(args)
    elif args.realtime:
        cmd_realtime()
        return
    elif args.web:
        cmd_web(args)
        return
    else:
        result = cmd_full()

    # 退出码
    if hasattr(result, "errors") and result.errors:
        sys.exit(1)
    if isinstance(result, dict) and result.get("errors"):
        sys.exit(1)


if __name__ == "__main__":
    main()
