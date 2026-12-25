"""2026-12-25 线上复盘发现的 AI 交易员缺陷回归：行情时钟、拒单说明、量比、评估起点、回撤锁死、经验闸门。

全部离线。运行：python tests/test_ai_agent_live_bugs.py
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent import backcheck, observation, outcomes, reflect, screen
from agent.guardrails import evaluate
from agent.market import MarketData
from data.quote_validation import BEIJING_TZ
from test_ai_agent import MON, EngineTestBase, FakeMarket, buy_action, held_ctx, make_ctx, quote
from test_ai_agent_reflect import CLOSE, DAYS, ReflectBase, ReflectMarket, add_fill, good_lesson


class ClockMarket(FakeMarket):
    """报价时间戳取真实当前时间，并走 MarketData 的真实校验（线上路径）。"""

    def quotes(self, codes, **kwargs):
        real = MarketData()
        rows = [{**self.q[c], "timestamp": datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")} for c in codes if c in self.q]
        with patch.object(real, "_fetch_rows", return_value=rows):
            return real.quotes(codes, **kwargs)


class QuoteClockTests(EngineTestBase):
    def test_slow_model_does_not_invalidate_fresh_quotes(self):
        """模型想了 90 秒：执行前重取的行情比回合开始时间新 90 秒，不能因此拒单。"""
        self.market = ClockMarket([quote("600001", "甲")])
        engine = self.engine(self.decision([buy_action()]))
        started = datetime.now(BEIJING_TZ).replace(tzinfo=None) - timedelta(seconds=90)
        result = engine.run_round("scheduled", started, decision_id="slow")
        self.assertEqual([o["status"] for o in result["orders"]], ["filled"], result["rejections"])


class RejectionTextTests(unittest.TestCase):
    def test_lot_rounding_rejection_cannot_be_read_as_lack_of_cash(self):
        from agent.settings import AgentSettings
        ctx = make_ctx(cash=39300.0)
        ctx.info["600938"] = {**quote("600938", price=30.51, prev=30.2), "avg_amount20": 1e9, "industry": "石油"}
        result = evaluate([buy_action("600938", weight=0.06, stop=28.0, target=35.0)], ctx, AgentSettings.from_env({"AGENT_DB": "x.db"}))
        reason = result.rejections[0].reason
        for needle in ("取整", "1手=3,053元", "可用现金39,300元", "最小下单额5,000元"):
            self.assertIn(needle, reason)


class DrawdownTests(unittest.TestCase):
    def setUp(self):
        from agent.settings import AgentSettings
        self.limits = AgentSettings.from_env({"AGENT_DB": "x.db"})

    def test_deep_drawdown_halves_exposure_instead_of_locking_the_account_forever(self):
        deep = dict(total_assets=80000.0, peak_equity=100000.0, day_open_equity=80000.0)
        result = evaluate([buy_action(weight=0.15)], make_ctx(cash=80000.0, **deep), self.limits)
        self.assertEqual(len(result.orders), 1, result.rejections)           # 空仓回撤 20%：仍可用半仓重新开始
        self.assertEqual(result.alerts[0]["kind"], "drawdown_cut")
        half = {"600002": {"shares": 4000, "sellable": 4000, "price": 10.0, "industry": ""}}
        result = evaluate([buy_action(weight=0.15)], make_ctx(cash=40000.0, holdings=half, **deep), self.limits)
        self.assertEqual(result.orders, [])
        self.assertIn("回撤", result.rejections[0].reason)


class VolumeRatioTests(EngineTestBase):
    def test_tencent_fields_reach_the_model_and_raw_amount_ratio_is_gone(self):
        rows = [SimpleNamespace(code="600001", name="甲", price=10.0, close_prev=9.9, open=9.9, high=10.1, low=9.8, volume=100, amount=200.0,
                                timestamp="20261221100500", turnover=1.25, float_cap=88.5, volume_ratio=1.8)]
        with patch("data.realtime.get_realtime", return_value=rows):
            row = MarketData()._fetch_rows(["600001"])[0]
        self.assertEqual((row["turnover"], row["float_mv_yi"], row["vol_ratio"]), (1.25, 88.5, 1.8))
        self.market.q["600001"].update(turnover=1.25, float_mv_yi=88.5, vol_ratio=1.8)
        engine = self.engine(self.decision([]))
        obs = observation.build(self.settings, self.market, engine.account, engine.store, now=MON, trigger="x", session="盘中", fees=engine.fees)
        self.assertEqual({k: obs.rows["600001"][k] for k in ("turnover", "float_mv_yi", "vol_ratio")}, {"turnover": 1.25, "float_mv_yi": 88.5, "vol_ratio": 1.8})
        self.assertNotIn("amt_ratio", screen.FIELDS)
        self.assertTrue({"turnover", "float_mv_yi", "vol_ratio"} <= set(screen.FIELDS))

    def test_market_cap_from_tencent_is_already_in_yi(self):
        from data.realtime import _parse_tencent_line
        parts = ["0"] * 60
        parts[1], parts[2], parts[3], parts[30], parts[38], parts[44], parts[45], parts[49] = \
            "贵州茅台", "600519", "1532.12", "20261225140214", "0.13", "19152.75", "19152.75", "0.69"
        q = _parse_tencent_line('v_sh600519="' + "~".join(parts) + '";')
        self.assertEqual((q.market_cap, q.float_cap, q.volume_ratio), (19152.75, 19152.75, 0.69))


class OutcomeBaselineTests(EngineTestBase):
    def test_outcome_starts_at_fill_price_and_is_compared_with_the_rounds_candidates(self):
        """盘中 +7% 追高买入、收盘回落：必须算亏损；同时和当轮候选股的平均表现比。"""
        self.market = ReflectMarket([quote("600001", price=10.7), quote("600002", price=20.0, prev=20.0), quote("600003", price=5.0, prev=5.0)],
                                    series={"600001": [10.0] * 12, "600002": [20.0, 20.4] + [20.4] * 10, "600003": [5.0, 5.2] + [5.2] * 10},
                                    hs300={d: 4000.0 for d in DAYS})
        engine = self.engine(self.decision([buy_action("600001", stop=9.0, target=12.0)]))
        now = datetime.fromisoformat(DAYS[0] + "T10:05:00")
        engine.run_round("scheduled", now, decision_id="d1")
        with patch.object(outcomes, "MIN_POOL", 2):
            row = next(r for r in outcomes.evaluate(engine.store, self.market, DAYS[1]) if r["horizon"] == 1)
        self.assertAlmostEqual(row["ret_pct"], (10.0 / (10.7 * 1.0005) - 1) * 100, places=3)
        self.assertAlmostEqual(row["pool_ret_pct"], ((10.0 / 10.7 - 1) + 0.02 + 0.04) / 3 * 100, places=3)
        engine.store.save_outcomes([{**row, "horizon": 5}])
        stats = outcomes.scorecards(engine.store)[1]
        self.assertEqual(stats, {})                                          # 没写 setup 就没有战法统计
        self.assertAlmostEqual(outcomes.excess(row), row["ret_pct"] - row["pool_ret_pct"])
        self.assertAlmostEqual(outcomes.excess({**row, "pool_ret_pct": None}), row["ret_pct"] - row["hs300_ret_pct"])


class LessonGateTests(ReflectBase):
    def panel_db(self):
        """两段历史窗口内：600001 类持续跑赢、600002 类持续跑输。"""
        from data import adjusted_daily as ad
        path = os.path.join(self.tmp.name, "replay.db")
        conn = ad.connect(path)
        bars = []
        for i in range(160):
            day = (datetime(2020, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d")
            for code, px in (("600001", 10 * 1.004 ** i), ("600002", 90 * 0.996 ** i)):
                bars.append((code, day, px, px * 1.01, px * 0.99, px, 1000, 5e7, px, 0, 1.0))
        conn.executemany("INSERT INTO bars (code,date,open,high,low,close,volume,amount,ref,ret,factor) VALUES (?,?,?,?,?,?,?,?,?,?,?)", bars)
        conn.commit()
        conn.close()
        return path

    def test_only_verified_lessons_reach_the_trading_prompt(self):
        up, down = [["ret5", ">", 0]], [["ret5", "<", 0]]
        self.refl = {"summary": "复盘", "playbook_updates": [], "lessons_new": [
            good_lesson(text="买近5日走强股", rule={"where": up, "horizon": 5}),
            good_lesson(text="避开近5日走弱股", rule={"where": down, "horizon": 5, "avoid": True}),
            good_lesson(text="条件太多所以无法回验", rule={"where": up * 7})]}
        engine = self.make()
        engine.market.adjusted_db = self.panel_db()
        with patch.object(backcheck, "WINDOWS", (("2020-01-01", "2020-03-20"), ("2020-03-21", "2020-06-30"))), patch.object(backcheck, "MIN_HITS", 5):
            out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(out["status"], "done", out)
        shown = {p["text"] for p in engine.store.active_playbook("2026-12-22")}
        self.assertEqual(shown, {"买近5日走强股", "避开近5日走弱股"})
        self.assertEqual({p["text"] for p in engine.store.playbook_all_active()}, shown | {"条件太多所以无法回验"})

    def test_rule_without_edge_in_both_windows_is_dropped(self):
        self.refl = {"summary": "复盘", "playbook_updates": [],
                     "lessons_new": [good_lesson(text="买近5日走弱股", rule={"where": [["ret5", "<", 0]], "horizon": 5})]}
        engine = self.make()
        engine.market.adjusted_db = self.panel_db()
        with patch.object(backcheck, "WINDOWS", (("2020-01-01", "2020-03-20"), ("2020-03-21", "2020-06-30"))), patch.object(backcheck, "MIN_HITS", 5):
            out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(engine.store.playbook_all_active(), [])
        self.assertTrue(any("历史回验未通过" in d for d in out["result"]["dropped"]))

    def test_edge_in_only_one_window_is_not_enough(self):
        panel = backcheck.load_replay_panel(adjusted_db=self.panel_db())
        rule = {"where": [["ret5", ">", 0]], "horizon": 5}
        for windows, verified in (((("2020-01-01", "2020-03-20"), ("2020-03-21", "2020-06-30")), True), ((("2019-01-01", "2019-12-31"), ("2020-03-21", "2020-06-30")), False)):
            with patch.object(backcheck, "WINDOWS", windows), patch.object(backcheck, "MIN_HITS", 5):
                self.assertEqual(backcheck.verify_rule(rule, panel)["verified"], verified)
        self.assertEqual(backcheck.verify_rule(rule, None)["status"], "unavailable")

    def test_revising_a_verified_lesson_takes_it_out_of_the_prompt_again(self):
        engine = self.make()
        engine.store._run("INSERT INTO agent_playbook (agent_id, created, text, evidence, falsification, status, expires, verified) "
                          "VALUES (?,?,?,?,?,'active','2027-03-01',1)", (engine.store.agent_id, "2026-12-01", "已验证经验", "600003", "出现反例"))
        pid = engine.store.active_playbook("2026-12-21")[0]["id"]
        self.refl = {"summary": "复盘", "lessons_new": [], "playbook_updates": [{"id": pid, "action": "revise", "reason": "收窄", "text": "改过的经验"}]}
        reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(engine.store.active_playbook("2026-12-22"), [])


if __name__ == "__main__":
    unittest.main()
