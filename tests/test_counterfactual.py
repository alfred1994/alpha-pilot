#!/usr/bin/env python3
"""候选反事实学习测试。"""
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from data import adjusted_daily
from data.database import Database
from strategy.counterfactual import (
    evaluate_candidate_outcomes,
    record_trade_plan_candidates,
    summarize_candidate_outcomes,
)
from scheduler.trader_brief import build_daily_facts


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  OK {message}")


def main():
    handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    db_path = handle.name
    handle.close()
    os.unlink(db_path)
    try:
        plan = SimpleNamespace(
            date="2026-06-01",
            raw_scores=[{
                "code": "600519", "name": "测试候选", "composite": 66,
                "latest_price": 10.0, "llm_action": "HOLD",
                "llm_confidence": 0.7, "llm_reason": "等待确认",
                "dimensions": {"technical": {"score": 66, "confidence": 0.7}},
            }],
            orders=[], hold_reasons={"600519": "HOLD_LLM(等待确认)"},
            strategy_version="test-v1", regime="sideways", scan_id="scan-1",
        )
        assert_true(record_trade_plan_candidates(plan, db_path=db_path) == 1, "候选首次观察写入")
        assert_true(record_trade_plan_candidates(plan, db_path=db_path) == 0, "同一计划重试不重复取样")
        plan.raw_scores[0]["composite"] = 72
        plan.raw_scores[0]["latest_price"] = 10.2
        plan.raw_scores[0]["llm_action"] = "BUY"
        plan.orders = [SimpleNamespace(code="600519", action="BUY")]
        plan.hold_reasons = {}
        plan.scan_id = "scan-2"
        assert_true(record_trade_plan_candidates(plan, db_path=db_path) == 1, "第二次扫描写入独立观察")

        rows = []
        for index in range(1, 5):
            price = 10.0 + index * 0.12
            rows.append({
                "code": "600519", "date": f"2026-06-{index + 1:02d}",
                "open": price, "high": price + 0.08, "low": price - 0.05,
                "close": price, "volume": 1000, "amount": 10000,
                "turn": 1, "pctChg": 1,
            })
        with Database(db_path=db_path) as db:
            db.insert_k_daily(rows, source="test")
            observations = db.get_candidate_outcomes()
            assert_true(len(observations) == 2, "不同扫描时点保留独立样本")
            assert_true(observations[0]["entry_price"] == 10.0 and observations[0]["action"] == "HOLD", "首次价格和动作保持一致")
            assert_true(observations[1]["entry_price"] == 10.2 and observations[1]["action"] == "BUY", "后续价格和动作不污染首次样本")
            assert_true(observations[0]["denial_layer"] == "llm", "拒绝层按扫描时事实持久化")

        result = evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=db_path + ".none")
        assert_true(result["updated"] == 2 and result["matured"] == 0, "未满五日只回填已成熟的短周期")
        with Database(db_path=db_path) as db:
            observation = db.get_candidate_outcomes()[0]
            assert_true(observation["return_1d"] is not None, "回填1日收益")
            assert_true(observation["return_3d"] is not None and observation["return_5d"] is None, "T+3与T+5按交易日成熟")
            assert_true(observation["mfe_5d"] is None and observation["mae_5d"] is None, "不足五日不写入MFE/MAE")

        with Database(db_path=db_path) as db:
            db.insert_k_daily([{
                "code": "600519", "date": "2026-06-06", "open": 10.6,
                "high": 10.68, "low": 10.55, "close": 10.6, "volume": 1000,
                "amount": 10000, "turn": 1, "pctChg": 1,
            }], source="test")
        result = evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=db_path + ".none")
        assert_true(result["updated"] == 2 and result["matured"] == 2, "T+5成熟后补充标签和五日极值")
        with Database(db_path=db_path) as db:
            observation = db.get_candidate_outcomes()[0]
            assert_true(observation["return_5d"] > 0.05 and observation["mfe_5d"] is not None, "回填5日收益与MFE")
            assert_true(observation["net_return_5d"] < observation["return_5d"], "反事实收益扣除费用和滑点")
            assert_true(observation["outcome_label"] == "missed_opportunity", "识别错误HOLD踏空")
            assert_true(db.get_candidate_outcomes()[1]["outcome_label"] == "validated_buy", "识别正确BUY")

        rows = []
        for index in range(6, 11):
            price = 10.0 + index * 0.12
            rows.append({
                "code": "600519", "date": f"2026-06-{index + 1:02d}",
                "open": price, "high": price + 0.08, "low": price - 0.05,
                "close": price, "volume": 1000, "amount": 10000,
                "turn": 1, "pctChg": 1,
            })
        with Database(db_path=db_path) as db:
            db.insert_k_daily(rows, source="test")
        result = evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=db_path + ".none")
        assert_true(result["updated"] == 2 and result["matured"] == 0, "T+10继续回填且不重复统计成熟")
        with Database(db_path=db_path) as db:
            assert_true(all(item["return_10d"] is not None for item in db.get_candidate_outcomes()), "T+10成熟后结束等待")
        assert_true(evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=db_path + ".none")["checked"] == 0, "完整T+10记录不再重复评估")
        summary = summarize_candidate_outcomes(days=3650, db_path=db_path)
        assert_true(summary.get("missed_opportunity") == 1, "反事实摘要可统计踏空")
        facts = build_daily_facts(
            date="2026-06-12", db_path=db_path, market_status="闭市", trading_day=True,
        )
        assert_true(facts["counterfactual"].get("missed_opportunity") == 1, "每日事实消费稳定的反事实摘要")
        print("候选反事实学习测试通过")
    finally:
        for path in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
            if os.path.exists(path):
                os.unlink(path)

    legacy = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    legacy_path = legacy.name
    legacy.close()
    try:
        conn = sqlite3.connect(legacy_path)
        conn.execute("""
            CREATE TABLE candidate_outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                observation_date TEXT NOT NULL, observed_at TEXT NOT NULL,
                code TEXT NOT NULL, name TEXT, strategy_version TEXT NOT NULL DEFAULT '',
                regime TEXT, action TEXT, llm_action TEXT, llm_confidence REAL,
                score REAL, entry_price REAL, hold_reason TEXT, dimensions TEXT,
                source TEXT, return_1d REAL, return_3d REAL, return_5d REAL,
                return_10d REAL, mfe_5d REAL, mae_5d REAL, outcome_label TEXT,
                evaluated_at TEXT, created_at TEXT, updated_at TEXT,
                UNIQUE(observation_date, code, strategy_version)
            )
        """)
        conn.execute("""
            INSERT INTO candidate_outcomes
            (observation_date, observed_at, code, strategy_version, action, entry_price)
            VALUES ('2026-06-01', '2026-06-01T10:00:00', '600519', 'old-v1', 'HOLD', 10)
        """)
        conn.commit()
        conn.close()
        with Database(db_path=legacy_path) as db:
            migrated = db.get_candidate_outcomes()
            columns = {row["name"] for row in db.conn.execute("PRAGMA table_info(candidate_outcomes)")}
            assert_true("observation_key" in columns and "net_return_5d" in columns and "denial_layer" in columns, "旧反事实表自动迁移到逐扫描结构")
            assert_true("eval_state" in columns, "旧反事实表迁移后含终态列")
            assert_true(len(migrated) == 1 and migrated[0]["id"] == 1 and migrated[0]["observation_key"].startswith("legacy-"), "迁移保留旧反事实记录及主键")
        with Database(db_path=legacy_path) as db:
            assert_true(len(db.get_candidate_outcomes()) == 1, "重复初始化迁移保持幂等且不丢数据")
    finally:
        for path in (legacy_path, f"{legacy_path}-wal", f"{legacy_path}-shm"):
            if os.path.exists(path):
                os.unlink(path)


def _tmp_db_path():
    handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    handle.close()
    os.unlink(handle.name)
    return handle.name


def _cleanup(*paths):
    for path in paths:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.unlink(path + suffix)


def _observe(db, key, date, code, entry_price, action="HOLD"):
    db.insert_candidate_outcome({
        "observation_key": key, "scan_id": key, "observation_date": date,
        "code": code, "action": action, "entry_price": entry_price,
    })


def test_stale_rows_do_not_block_fresh_ones():
    """超过 limit 的永不成熟旧样本不能占住队首；它们应置终态且不被删除。"""
    db_path = _tmp_db_path()
    try:
        with Database(db_path=db_path) as db:
            for index in range(25):
                _observe(db, f"stale-{index}", "2026-01-05", f"7000{index:02d}", 10.0)
            for index in range(3):
                _observe(db, f"bad-{index}", "2026-06-01", "600000", 0.0)
            _observe(db, "fresh", "2026-06-01", "600519", 10.0)
            db.insert_k_daily([{
                "code": "600519", "date": f"2026-06-{day:02d}", "open": 10.0 + day * 0.1,
                "high": 10.2 + day * 0.1, "low": 9.9 + day * 0.1, "close": 10.0 + day * 0.1,
                "volume": 1000, "amount": 10000, "turn": 1, "pctChg": 1,
            } for day in range(2, 14)], source="test")
        result = evaluate_candidate_outcomes(limit=10, db_path=db_path, adjusted_db_path=db_path + ".none")
        assert_true(result["checked"] == 29 and result["closed"] == 28, "队列分页处理完，不被 limit 截断")
        with Database(db_path=db_path) as db:
            rows = {row["observation_key"]: row for row in db.get_candidate_outcomes(limit=100)}
            assert_true(len(rows) == 29, "终态不删除任何数据")
            assert_true(rows["fresh"]["return_10d"] is not None and rows["fresh"]["eval_state"] is None, "新样本被回填且仍为正常状态")
            assert_true(all(rows[f"stale-{i}"]["eval_state"] == "no_data" for i in range(25)), "超期无行情样本置 no_data 终态")
            assert_true(all(rows[f"bad-{i}"]["eval_state"] == "invalid_entry" for i in range(3)), "无效入场价立即置终态")
            assert_true(db.get_candidate_outcomes(pending_only=True) == [], "终态样本不再入待回填队列")
        assert_true(evaluate_candidate_outcomes(limit=10, db_path=db_path, adjusted_db_path=db_path + ".none")["checked"] == 0, "再次运行无待评估项")
        assert_true(summarize_candidate_outcomes(days=3650, db_path=db_path) == {"missed_opportunity": 1}, "终态样本不污染标签摘要")
    finally:
        _cleanup(db_path)


def test_recent_unmatured_rows_stay_pending():
    """未超期且尚无行情的新样本必须继续等待，不能被提前置终态。"""
    db_path = _tmp_db_path()
    try:
        with Database(db_path=db_path) as db:
            _observe(db, "young", "2026-06-10", "600001", 10.0)
            db.insert_k_daily([{
                "code": "600519", "date": "2026-06-12", "open": 10, "high": 10, "low": 10, "close": 10,
                "volume": 1000, "amount": 10000, "turn": 1, "pctChg": 1,
            }], source="test")
        result = evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=db_path + ".none")
        assert_true(result["closed"] == 0, "未超期样本不置终态")
        with Database(db_path=db_path) as db:
            assert_true(len(db.get_candidate_outcomes(pending_only=True)) == 1, "未超期样本仍在待回填队列")
    finally:
        _cleanup(db_path)


def test_adjusted_fallback_across_ex_dividend():
    """k_daily 无后续行情时回退复权库；入场价按观察日因子换算，跨除权日不失真。"""
    db_path, adj_path = _tmp_db_path(), _tmp_db_path()
    try:
        closes = [100, 101, 92, 93, 94, 95, 96]  # 06-03 每股派息 10，除权参考价 91
        raw = pd.DataFrame([{
            "code": "600519", "date": f"2026-06-{day:02d}", "open": close, "high": close + 1,
            "low": close - 1, "close": close, "volume": 1000, "amount": 10000,
        } for day, close in enumerate(closes, start=1)])
        events = pd.DataFrame([{"code": "600519", "ex_date": "2026-06-03", "dividend": 10.0,
                                "bonus": 0.0, "allot_ratio": 0.0, "allot_price": 0.0}])
        adjusted_daily.store(raw, events, db_path=adj_path, full=True)
        with Database(db_path=db_path) as db:
            _observe(db, "obs", "2026-06-01", "600519", 99.0)  # 观察日盘中价，收盘 100
        result = evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=adj_path)
        assert_true(result["updated"] == 1 and result["closed"] == 0, "复权库回退回填且不终态")
        with Database(db_path=db_path) as db:
            row = db.get_candidate_outcomes()[0]
        # 后复权价: 06-01..02 = 100, 101；除权后各日 = 收盘 * 101/91（因子=101/91，按比例链接）。
        adj = {1: 101, 3: 93 * 101 / 91, 5: 95 * 101 / 91}
        for horizon, value in adj.items():
            expected = round(value / 99.0 - 1, 6)
            assert_true(abs(row[f"return_{horizon}d"] - expected) < 1e-6, f"T+{horizon} 为链式复权收益")
        naive_3d = 93 / 99 - 1
        assert_true(row["return_3d"] > naive_3d + 0.05, "未把除权价差当作亏损")
        assert_true(row["return_10d"] is None, "不足十日不写 T+10")
        # T+1..T+5 = 06-02..06-06；06-02 在除权前(因子1)，其后各日因子 101/91。
        window_highs = [102] + [(c + 1) * 101 / 91 for c in closes[2:6]]
        window_lows = [100] + [(c - 1) * 101 / 91 for c in closes[2:6]]
        assert_true(abs(row["mfe_5d"] - round(max(window_highs) / 99.0 - 1, 6)) < 1e-6, "MFE 与收益同复权口径")
        assert_true(abs(row["mae_5d"] - round(min(window_lows) / 99.0 - 1, 6)) < 1e-6, "MAE 与收益同复权口径")
        assert_true(row["outcome_label"] == "missed_opportunity", "回退口径同样产生标签")
    finally:
        _cleanup(db_path, adj_path)


def test_adjusted_preferred_over_stale_k_daily():
    """k_daily 停更(仅2根后续bar)而复权库完整时，以复权库算出 T+10，不被标 expired。"""
    db_path, adj_path = _tmp_db_path(), _tmp_db_path()
    try:
        raw = pd.DataFrame([{
            "code": "600519", "date": f"2026-06-{day:02d}", "open": 100 + day, "high": 101 + day,
            "low": 99 + day, "close": 100 + day, "volume": 1000, "amount": 10000,
        } for day in range(1, 13)])
        adjusted_daily.store(raw, pd.DataFrame(), db_path=adj_path, full=True)
        with Database(db_path=db_path) as db:
            _observe(db, "obs", "2026-05-01", "600519", 100.0)  # 观察日早于 30 天窗口
            _observe(db, "obs2", "2026-06-01", "600519", 100.0)
            db.insert_k_daily([{
                "code": "600519", "date": f"2026-06-{day:02d}", "open": 50, "high": 50, "low": 50,
                "close": 50, "volume": 1000, "amount": 10000, "turn": 1, "pctChg": 1,
            } for day in (2, 3)], source="test")
        evaluate_candidate_outcomes(db_path=db_path, adjusted_db_path=adj_path)
        with Database(db_path=db_path) as db:
            rows = {row["observation_key"]: row for row in db.get_candidate_outcomes()}
        assert_true(rows["obs2"]["eval_state"] is None and rows["obs2"]["return_10d"] is not None, "复权库补足 T+10，不被标 expired")
        assert_true(abs(rows["obs2"]["return_10d"] - (111 / 100 - 1)) < 1e-6, "收益取自复权库而非停更的 k_daily")
        assert_true(rows["obs"]["eval_state"] == "expired", "复权库无观察日 bar 时回退 k_daily，仍不足 T+10 且超期则置终态")
    finally:
        _cleanup(db_path, adj_path)


def test_eval_state_migration_on_existing_scan_table():
    """已部署的逐扫描结构（无 eval_state 列）初始化时只追加列，数据保留。"""
    path = _tmp_db_path()
    try:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("""
                CREATE TABLE candidate_outcomes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, observation_key TEXT NOT NULL UNIQUE,
                    observation_date TEXT NOT NULL, observed_at TEXT NOT NULL, code TEXT NOT NULL,
                    entry_price REAL, return_10d REAL, outcome_label TEXT)
            """)
            conn.execute("INSERT INTO candidate_outcomes (observation_key, observation_date, observed_at, code, entry_price)"
                         " VALUES ('k', '2026-06-01', 'x', '600519', 10)")
            conn.commit()
        with Database(db_path=path) as db:
            rows = db.get_candidate_outcomes(pending_only=True)
            assert_true(len(rows) == 1 and rows[0]["eval_state"] is None, "旧结构追加终态列后数据仍待回填")
    finally:
        _cleanup(path)


def test_eval_state_added_to_deployed_v2_database():
    """生产库 user_version 已是 2：升级后必须补上 eval_state 列，回填正常工作，数据保留。"""
    path = _tmp_db_path()
    try:
        with Database(db_path=path) as db:
            _observe(db, "deployed", "2026-06-01", "600519", 10.0)
            db.insert_k_daily([{
                "code": "600519", "date": f"2026-06-{day:02d}", "open": 10, "high": 10, "low": 10,
                "close": 11, "volume": 1000, "amount": 10000, "turn": 1, "pctChg": 1,
            } for day in range(2, 4)], source="test")
            db.conn.execute("ALTER TABLE candidate_outcomes DROP COLUMN eval_state")
            db.conn.execute("PRAGMA user_version=2")
        with closing(sqlite3.connect(path)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(candidate_outcomes)")}
            assert_true("eval_state" not in cols, "构造出 user_version=2 且无 eval_state 的旧库")
        with Database(db_path=path) as db:
            cols = {row["name"] for row in db.conn.execute("PRAGMA table_info(candidate_outcomes)")}
            assert_true("eval_state" in cols, "打开已部署的 v2 库后补上 eval_state 列")
            assert_true(db.conn.execute("PRAGMA user_version").fetchone()[0] == Database.SCHEMA_VERSION, "schema 版本已升级")
        result = evaluate_candidate_outcomes(db_path=path, adjusted_db_path=path + ".none")
        assert_true(result["checked"] == 1 and result["updated"] == 1, "升级后的旧库回填正常")
    finally:
        _cleanup(path)


if __name__ == "__main__":
    main()
    test_stale_rows_do_not_block_fresh_ones()
    test_recent_unmatured_rows_stay_pending()
    test_adjusted_fallback_across_ex_dividend()
    test_adjusted_preferred_over_stale_k_daily()
    test_eval_state_migration_on_existing_scan_table()
    test_eval_state_added_to_deployed_v2_database()
