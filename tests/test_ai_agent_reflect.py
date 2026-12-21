"""AI 交易员 Phase 2：事后评估与每日复盘回归。全部离线：假行情、假模型，成交走临时目录里的真实 PaperAccount。

运行：python tests/test_ai_agent_reflect.py
"""
import json
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent import outcomes
from agent.store import AgentStore
from test_ai_agent import EngineTestBase, FakeMarket, quote

DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21",
        "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28", "2026-12-29"]


class ReflectMarket(FakeMarket):
    """在 FakeMarket 上加事后评估所需的日线收盘与沪深300 历史。"""
    def __init__(self, *args, series=None, hs300=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.series = series or {}           # {code: [收盘...]}，与 DAYS 对齐
        self.hs300_hist = hs300 if hs300 is not None else {}
        self.closes_calls = 0

    def closes(self, codes, start, end):
        self.closes_calls += 1
        return {c: [(d, v, v) for d, v in zip(DAYS, self.series[c]) if start <= d <= end] for c in codes if c in self.series}

    def hs300_closes(self, end):
        return {d: v for d, v in self.hs300_hist.items() if d <= end}

    def hold_days(self, buy_date, today):
        return max(0, DAYS.index(today) - DAYS.index(buy_date)) if buy_date in DAYS and today in DAYS else 0


def add_fill(store, decision_id, code, side, day, price, *, requested=None, pnl_pct=None):
    ts = f"{day}T10:05:00"
    store.begin_order(decision_id, code, side, ts=ts, name="测试股", requested=requested or {}, shares=1000, price=price)
    store.finish_order(decision_id, code, side, status="filled", shares=1000, price=price, amount=price * 1000, pnl_pct=pnl_pct)


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AgentStore(os.path.join(self.tmp.name, "a.db"), "t")
        self.hs = {d: 4000 + 20 * i for i, d in enumerate(DAYS)}
        # 600001: 10 → 第1日10.2 → 第5日10.8 → 第7日收12.1(触及止盈12) → 第10日11.5
        self.px = [10.0, 10.2, 10.3, 10.4, 10.5, 10.8, 11.0, 12.1, 11.8, 11.6, 11.5, 11.4]

    def market(self, **kw):
        return ReflectMarket([quote("600001")], series={"600001": self.px}, hs300=self.hs, **kw)

    def test_buy_outcomes_math_and_plan_hit(self):
        add_fill(self.store, "d1", "600001", "buy", DAYS[0], 10.0, requested={"stop_loss_price": 9.0, "take_profit_price": 12.0})
        rows = {r["horizon"]: r for r in outcomes.evaluate(self.store, self.market(), DAYS[-1])}
        self.assertEqual(set(rows), {1, 5, 10})
        self.assertAlmostEqual(rows[1]["ret_pct"], 2.0)
        self.assertAlmostEqual(rows[1]["hs300_ret_pct"], 20 / 4000 * 100)
        self.assertAlmostEqual(rows[5]["ret_pct"], 8.0)
        self.assertAlmostEqual(rows[10]["ret_pct"], 15.0)
        self.assertEqual(rows[1]["eval_date"], DAYS[1])
        self.assertEqual(rows[10]["eval_date"], DAYS[10])
        self.assertEqual((rows[10]["plan_hit"], rows[10]["plan_day"]), ("target", 7))
        self.assertIsNone(rows[5]["plan_hit"])

    def test_stop_hit_and_no_plan(self):
        self.px = [10.0, 9.5, 8.9, 9.0, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, 9.8]
        add_fill(self.store, "d1", "600001", "buy", DAYS[0], 10.0, requested={"stop_loss_price": 9.0})
        add_fill(self.store, "d2", "600001", "buy", DAYS[0], 10.0, requested={})
        rows = [r for r in outcomes.evaluate(self.store, self.market(), DAYS[-1]) if r["horizon"] == 10]
        self.assertEqual([(r["plan_hit"], r["plan_day"]) for r in rows], [("stop", 2), (None, None)])

    def test_sell_outcome_is_what_the_stock_did_afterwards(self):
        self.px = [10.0, 10.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0]
        add_fill(self.store, "d1", "600001", "sell", DAYS[1], 10.0, pnl_pct=0.02)
        rows = {r["horizon"]: r for r in outcomes.evaluate(self.store, self.market(), DAYS[-1])}
        self.assertAlmostEqual(rows[1]["ret_pct"], 10.0)         # 卖出后涨了 10%：卖飞
        self.assertEqual(rows[1]["side"], "sell")
        self.assertIsNone(rows[1]["plan_hit"])

    def test_only_matured_rows_and_idempotent(self):
        add_fill(self.store, "d1", "600001", "buy", DAYS[0], 10.0)
        market = self.market()
        early = outcomes.evaluate(self.store, market, DAYS[3])
        self.assertEqual([r["horizon"] for r in early], [1])
        self.store.save_outcomes(early)
        self.assertEqual(outcomes.evaluate(self.store, market, DAYS[3]), [])
        later = outcomes.evaluate(self.store, market, DAYS[-1])
        self.assertEqual([r["horizon"] for r in later], [5, 10])          # 第 1 日不重算
        self.store.save_outcomes(later)
        self.store.save_outcomes(later)                                    # 重复写入被忽略
        self.assertEqual(len(self.store._all("SELECT * FROM agent_outcomes")), 3)
        calls = market.closes_calls
        self.assertEqual(outcomes.evaluate(self.store, market, DAYS[-1]), [])
        self.assertEqual(market.closes_calls, calls)                       # 全部完成后不再取数据

    def test_missing_benchmark_or_prices_defer_instead_of_writing_blanks(self):
        add_fill(self.store, "d1", "600001", "buy", DAYS[0], 10.0)
        self.assertEqual(outcomes.evaluate(self.store, ReflectMarket([quote("600001")], series={"600001": self.px}, hs300={}), DAYS[-1]), [])
        self.assertEqual(outcomes.evaluate(self.store, ReflectMarket([quote("600001")], series={}, hs300=self.hs), DAYS[-1]), [])

    def test_dry_run_orders_and_same_day_not_evaluated(self):
        self.store.begin_order("d1", "600001", "buy", ts=f"{DAYS[0]}T10:05:00", name="x", requested={}, shares=100, price=10.0)
        self.store.finish_order("d1", "600001", "buy", status="dry_run")
        add_fill(self.store, "d2", "600001", "buy", DAYS[5], 10.0)
        self.assertEqual(outcomes.evaluate(self.store, self.market(), DAYS[5]), [])

    def test_round_trips_reason_and_holding_days(self):
        add_fill(self.store, "d1", "600001", "buy", DAYS[0], 10.0)
        add_fill(self.store, f"exit:{DAYS[3]}:600001:stop_loss", "600001", "sell", DAYS[3], 9.0, pnl_pct=-0.1)
        add_fill(self.store, "d2", "600001", "buy", DAYS[4], 9.0)
        add_fill(self.store, "d3", "600001", "sell", DAYS[5], 9.9, pnl_pct=0.1)
        trips = outcomes.round_trips(self.store, self.market(), DAYS[-1])
        self.assertEqual([(t["exit"], t["hold_days"], round(t["pnl_pct"])) for t in trips],
                         [("stop_loss", 3, -10), ("model_sell", 1, 10)])


class RealMarketClosesTests(unittest.TestCase):
    def test_closes_reads_adjusted_db_and_degrades_to_empty(self):
        import tempfile
        from agent.market import MarketData
        from data import adjusted_daily as ad
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "adj.db")
            conn = ad.connect(path)
            for day, px, factor in (("2026-12-14", 10, 1.0), ("2026-12-15", 10.5, 0.9)):
                conn.execute("INSERT INTO bars (code,date,open,high,low,close,volume,amount,ref,ret,factor,flag) "
                             "VALUES ('600001',?,?,?,?,?,1,1,?,0,?,0)", (day, px, px, px, px, px, factor))
            conn.commit()
            conn.close()
            out = MarketData(adjusted_db=path).closes(["600001", "600002"], "2026-12-01", "2026-12-31")
            self.assertEqual(list(out), ["600001"])
            self.assertAlmostEqual(out["600001"][1][1], 9.45)     # 复权收盘
            self.assertAlmostEqual(out["600001"][1][2], 10.5)     # 不复权收盘
            self.assertEqual(MarketData(adjusted_db=path + ".missing").closes(["600001"], "2026-12-01", "2026-12-31"), {})


if __name__ == "__main__":
    unittest.main()
