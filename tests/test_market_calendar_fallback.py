#!/usr/bin/env python3
"""交易日历降级链路回归测试。

Baostock 不可用时：表内年份用本地节假日表剔除工作日休市，
表外年份没有可信日历，停止交易日判断。Baostock 可用时行为不变。
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import data.baostock_client as history_module
import scheduler.market_calendar as mc


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  OK {message}")


def _reset_cache():
    mc._trading_dates_cache = None
    mc._cache_date = None
    mc._calendar_by_year.clear()


def test_holiday_table_fallback():
    print("测试1: Baostock失败 → 节假日表降级(2025)")
    _reset_cache()
    with mock.patch.object(
        history_module, "query_baostock_trade_dates",
        side_effect=RuntimeError("baostock down"),
    ):
        assert_true(not mc.is_trading_day("20251001"), "国庆节(10/1)不是交易日")
        assert_true(not mc.is_trading_day("20251006"), "国庆+中秋调休(10/6)不是交易日")
        assert_true(mc.is_trading_day("20251009"), "10/9是交易日")
        assert_true(not mc.is_trading_day("20260101"), "2026元旦不是交易日")
        assert_true(not mc.is_trading_day("20260217"), "2026春节(2/17)不是交易日")
        assert_true(not mc.is_trading_day("20260223"), "2026春节休市延续(2/23)不是交易日")
        assert_true(mc.is_trading_day("20260224"), "2026春节后首个交易日是2/24(周二)")
        assert_true(mc.next_trading_day("20250127") == "20250205",
                    f"春节跨越: 1/27的下一交易日是2/5 (got {mc.next_trading_day('20250127')})")
        assert_true(mc.prev_trading_day("20250101") == "20241231",
                    "元旦前上一交易日为2024/12/31")


def test_unknown_year_fails_closed():
    print("测试2: 表外年份 → 禁止误判交易日")
    _reset_cache()
    with mock.patch.object(
        history_module, "query_baostock_trade_dates",
        side_effect=RuntimeError("baostock down"),
    ):
        assert_true(not mc.is_trading_day("20310501"), "表外年份劳动节不得视为交易日")
        assert_true(not mc.is_trading_day("20310503"), "表外年份周末仍非交易日")
        for direction in (mc.next_trading_day, mc.prev_trading_day):
            try:
                direction("20310501")
            except RuntimeError:
                pass
            else:
                raise AssertionError("未知日历方向查询必须有限退出")


def test_baostock_path_unaffected():
    print("测试3: Baostock正常时行为不变")
    _reset_cache()
    fake_rows = {
        "data": [
            ["2026-09-15", "1"],
            ["2026-09-16", "1"],
            ["2026-09-20", "0"],  # 周日
        ],
    }
    with mock.patch.object(
        history_module, "query_baostock_trade_dates", return_value=fake_rows
    ):
        assert_true(mc.is_trading_day("20260915"), "Baostock标记为交易日")
        assert_true(not mc.is_trading_day("20260920"), "Baostock标记为休市(周日)")
        assert_true(not mc.is_trading_day("20260921"),
                    "Baostock范围内未列出的日期视为非交易日")


def test_cross_year_2027_and_multi_year_cache():
    print("测试4: 2026->2027 跨年节假日兜底与多年度缓存互不驱逐")
    _reset_cache()
    with mock.patch.object(
        history_module, "query_baostock_trade_dates",
        side_effect=RuntimeError("baostock down"),
    ) as mock_query:
        assert_true(not mc.is_trading_day("20270101"), "2027元旦(1/1)不是交易日")
        nxt = mc.next_trading_day("20261231")
        assert_true(nxt == "20270104", f"2026-12-31 下一交易日是 2027-01-04 (got {nxt})")
        # 反复交替查询 2026 与 2027，各自缓存不应互相驱逐
        assert_true(mc.is_trading_day("20261231"), "2026-12-31 是交易日")
        assert_true(not mc.is_trading_day("20270208"), "2027春节(2/8)不是交易日")
        assert_true(mc.is_trading_day("20260224"), "再次查2026命中缓存")
        assert_true(mock_query.call_count == 2,
                    f"2026/2027各只查询一次Baostock (got {mock_query.call_count})")


def test_degraded_cache_ttl_recovers():
    print("测试5: 降级/表外年份缓存TTL到期后自动重试恢复")
    _reset_cache()
    clock = [100.0]
    with mock.patch.object(mc.time, "monotonic", side_effect=lambda: clock[0]):
        with mock.patch.object(
            history_module, "query_baostock_trade_dates",
            side_effect=RuntimeError("transient timeout"),
        ) as mock_fail:
            assert_true(not mc.is_trading_day("20310506"), "表外年份首次降级返回False")
            clock[0] += 10.0
            assert_true(not mc.is_trading_day("20310506"), "TTL内再次查询命中降级缓存")
            assert_true(mock_fail.call_count == 1,
                        f"TTL内不重复打Baostock (got {mock_fail.call_count})")

        clock[0] += mc.DEGRADED_CACHE_TTL_SECONDS
        with mock.patch.object(
            history_module, "query_baostock_trade_dates",
            return_value={"data": [["2031-05-06", "1"]]},
        ) as mock_ok:
            assert_true(mc.is_trading_day("20310506"), "TTL过期后重试并恢复正常交易日判断")
            clock[0] += 10_000.0
            assert_true(mc.is_trading_day("20310506"), "成功缓存永久有效")
            assert_true(mock_ok.call_count == 1,
                        f"恢复后仅请求一次Baostock (got {mock_ok.call_count})")


def main():
    try:
        test_holiday_table_fallback()
        test_unknown_year_fails_closed()
        test_baostock_path_unaffected()
        test_cross_year_2027_and_multi_year_cache()
        test_degraded_cache_ttl_recovers()
    finally:
        _reset_cache()
    print("\n全部交易日历降级测试通过")


if __name__ == "__main__":
    main()
