#!/usr/bin/env python3
"""AI 日终策略指令契约测试。"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data.database import Database
from strategy.directive import (
    _next_trading_date,
    generate_and_save_strategy_directive,
    get_effective_trade_policy,
)
from scheduler.pipeline import TradePlan


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  OK {message}")


def directive_response(params=None):
    return json.dumps({
        "intent": "谨慎探索",
        "regime": "sideways",
        "summary": "评分门槛压制了LLM判断，明日扩大评估范围。",
        "diagnosis": "候选存在，但最高分未进入LLM评估链路。",
        "rationale": "在空仓和风险可控前提下，先扩大LLM评估样本，执行仍保持低仓位。",
        "hypothesis": "若LLM评估恢复且仍多数HOLD，说明市场确实缺少机会。",
        "params": params or {"top_k": 3, "min_score": 60, "max_weight": 0.06},
    }, ensure_ascii=False)


def style_controls_checks():
    import config
    from unittest.mock import patch
    from strategy.directive import (
        _build_prompt, effective_style_controls, normalize_strategy_directive, normalize_style_controls,
    )
    raw = json.loads(directive_response())
    with patch.object(config, "STYLE_MAX_TOTAL_EXPOSURE", 0.60), patch.object(config, "STYLE_EXPOSURE_FLOOR", 0.20), \
            patch.object(config, "STYLE_MAX_DAILY_BUYS", 3):
        controls = lambda **kw: normalize_style_controls(kw)  # noqa: E731
        assert_true(controls(max_total_exposure=0.9, max_daily_buys=9)["max_total_exposure"] == 0.60, "仓位上限不能超过配置硬上限")
        assert_true(controls(max_total_exposure=0.9, max_daily_buys=9)["max_daily_buys"] == 3, "每日新开仓不能超过配置上限")
        assert_true(controls(max_total_exposure=0.01, max_daily_buys=-2)["max_total_exposure"] == 0.20, "仓位低于下限时抬到下限")
        assert_true(controls(max_total_exposure=0.01, max_daily_buys=-2)["max_daily_buys"] == 0, "每日新开仓可降到0")
        assert_true(controls(max_total_exposure=0.4, max_daily_buys=2.4, reason="x" * 500) == {
            "max_total_exposure": 0.4, "max_daily_buys": 2, "reason": "x" * 200}, "范围内取值保留，原因截断到200字")
        assert_true(controls(max_total_exposure="abc", max_daily_buys=True) is None, "非数值字段丢弃")
        assert_true(controls(max_total_exposure="abc", max_daily_buys=1) == {"max_daily_buys": 1, "reason": ""},
                    "单个字段无效只丢该字段")
        assert_true(normalize_style_controls("0.5") is None and normalize_style_controls(None) is None, "非对象块无效")

        directive = normalize_strategy_directive(
            {**raw, "style_controls": {"max_total_exposure": 0.35, "max_daily_buys": 1, "reason": "震荡市降速"}},
            "2026-12-18", "2026-12-21", "sideways")
        assert_true(directive["style_controls"]["max_total_exposure"] == 0.35, "指令保留 style_controls")
        assert_true("style_controls" not in normalize_strategy_directive(raw, "2026-12-18", "2026-12-21", "sideways"),
                    "旧指令没有 style_controls 仍可读取")
        live = {**directive, "valid_for_date": True}
        got = effective_style_controls(live)
        assert_true((got["max_total_exposure"], got["max_daily_buys"], got["source"]) == (0.35, 1, "ai_directive"),
                    "当日有效指令的值生效")
        for missing in (None, {}, {"valid_for_date": True}, {**live, "valid_for_date": False},
                        {"valid_for_date": True, "style_controls": "bad"}):
            got = effective_style_controls(missing)
            assert_true((got["max_total_exposure"], got["max_daily_buys"], got["source"]) == (0.60, 3, "config"),
                        "指令缺失/过期/无效时回退配置值")
        stored = {**live, "style_controls": {"max_total_exposure": 0.9, "max_daily_buys": 9}}
        assert_true(effective_style_controls(stored)["max_total_exposure"] == 0.60, "读取时再次钳制，配置收紧后立即生效")
        with patch.object(config, "STYLE_MAX_TOTAL_EXPOSURE", 0.10):  # 配置上限低于默认下限
            assert_true(controls(max_total_exposure=0.5)["max_total_exposure"] == 0.10, "配置上限低于下限时以上限为准")

        with patch.object(config, "CANDIDATE_SOURCE", "style_pools"):
            prompt = _build_prompt("2026-12-18", "2026-12-21", {"total_assets": 100000, "market_value": 50000},
                                   "", "sideways", {}, current_directive=live)
        for text in ("style_controls", "0.20-0.60", "0-3", "50.0%", "low_vol_defensive", "不会触发卖出"):
            assert_true(text in prompt, f"风格池模式提示词包含 {text}")
        assert_true("trend_following" not in prompt, "风格池模式提示词不再列出旧风格名")
        with patch.object(config, "CANDIDATE_SOURCE", "legacy"):
            legacy = _build_prompt("2026-12-18", "2026-12-21", {}, "", "sideways", {})
        assert_true("style_controls" not in legacy and "trend_following" in legacy, "旧模式提示词保持不变")

    from review.ai_trader_report import _summarise_next_trade_params
    summary = _summarise_next_trade_params({}, {"regime": "sideways"}, live)
    assert_true(summary["style_controls"]["max_daily_buys"] == 1, "AI 日报的下一轮参数带风格池控制值")
    print("风格池 style_controls 测试通过")


def main():
    db_file = tempfile.NamedTemporaryFile(suffix="_directive.db", delete=False)
    db_path = db_file.name
    db_file.close()
    os.unlink(db_path)
    try:
        import strategy.directive as directive_module
        original_next_trading_day = directive_module.next_trading_day
        directive_module.next_trading_day = lambda date: "20260730"
        try:
            assert_true(
                _next_trading_date("2026-07-29") == "2026-07-30",
                "日终指令会把复盘日期转换为下一交易日",
            )
        finally:
            directive_module.next_trading_day = original_next_trading_day

        directive = generate_and_save_strategy_directive(
            review_date="2026-07-29",
            effective_date="2026-07-30",
            review_data={"total_assets": 1000000, "daily_pnl": 0, "trade_reviews": []},
            llm_review="当日无成交，需判断是市场观望还是评分门槛压制。",
            regime="sideways",
            current_params={"top_k": 1, "min_score": 75, "max_weight": 0.03},
            db_path=db_path,
            llm_call=lambda prompt: directive_response(),
        )
        assert_true(directive is not None, "LLM JSON 会生成策略指令")
        assert_true(directive["effective_date"] == "2026-07-30", "策略指令标记下一交易日生效")

        assert_true(
            get_effective_trade_policy("2026-07-29", "sideways", db_path=db_path) is None,
            "策略指令不会在复盘当日提前生效",
        )
        policy = get_effective_trade_policy("2026-07-30", "sideways", db_path=db_path)
        assert_true(policy is not None, "下一交易日能读取AI策略指令")
        assert_true(policy["version"] == directive["version"], "读取到同一策略版本")
        assert_true(policy["params"] == {"top_k": 3, "min_score": 60.0, "max_weight": 0.06}, "指令参数可被交易链路直接消费")

        with Database(db_path=db_path) as db:
            pending = db.get_next_strategy_directive("2026-07-29")
        assert_true(pending["version"] == directive["version"], "复盘当日可读取待生效策略指令供看板展示")

        plan = TradePlan(date="2026-07-30", strategy_version=policy["version"], strategy_intent=policy["intent"])
        plan_data = plan.to_dict()
        assert_true(plan_data["strategy_version"] == directive["version"], "TradePlan 记录实际执行的策略版本")
        assert_true(plan_data["strategy_intent"] == "谨慎探索", "TradePlan 记录AI策略意图")

        rejected = generate_and_save_strategy_directive(
            review_date="2026-07-30",
            effective_date="2026-07-31",
            review_data={},
            llm_review="异常范围测试",
            regime="sideways",
            current_params=policy["params"],
            db_path=db_path,
            llm_call=lambda prompt: directive_response({"top_k": 8, "min_score": 60, "max_weight": 0.06}),
        )
        assert_true(rejected is None, "越界策略指令不会覆盖有效版本")
        retained = get_effective_trade_policy("2026-07-31", "sideways", db_path=db_path)
        assert_true(retained["version"] == directive["version"], "无效指令时沿用上一有效版本")

        with Database(db_path=db_path) as db:
            history = db.get_strategy_directive_history()
        assert_true(len(history) == 1, "只保存通过结构校验的AI策略版本")
        print("AI 日终策略指令测试通过")
    finally:
        for path in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
            if os.path.exists(path):
                os.unlink(path)


if __name__ == "__main__":
    main()
    style_controls_checks()
