"""AI 交易员 Phase 2：事后评估与每日复盘回归。全部离线：假行情、假模型，成交走临时目录里的真实 PaperAccount。

运行：python tests/test_ai_agent_reflect.py
"""
import json
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unittest.mock import patch

from agent import observation, outcomes, reflect, runner
from agent.engine import AgentEngine
from agent.store import AgentStore
from test_ai_agent import EngineTestBase, FakeMarket, buy_action, fake_llm, quote, settings_for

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


def add_fill(store, decision_id, code, side, day, price, *, requested=None, pnl_pct=None, shares=1000):
    ts = f"{day}T10:05:00"
    store.begin_order(decision_id, code, side, ts=ts, name="测试股", requested=requested or {}, shares=shares, price=price)
    store.finish_order(decision_id, code, side, status="filled", shares=shares, price=price, amount=price * shares, pnl_pct=pnl_pct)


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

    def test_round_trips_keeps_first_buy_date_across_add_ons(self):
        add_fill(self.store, "b1", "600001", "buy", DAYS[0], 10.0, shares=1000)
        add_fill(self.store, "b2", "600001", "buy", DAYS[4], 10.5, shares=500)      # 加仓不重置建仓日
        add_fill(self.store, "s1", "600001", "sell", DAYS[5], 11.0, pnl_pct=0.08, shares=500)
        add_fill(self.store, "s2", "600001", "sell", DAYS[7], 11.2, pnl_pct=0.10, shares=1000)
        add_fill(self.store, "b3", "600001", "buy", DAYS[8], 11.0, shares=500)      # 清仓后再买重置建仓日
        add_fill(self.store, "s3", "600001", "sell", DAYS[9], 11.5, pnl_pct=0.04, shares=500)
        trips = outcomes.round_trips(self.store, self.market(), DAYS[-1])
        self.assertEqual([t["hold_days"] for t in trips], [5, 7, 1])

    def test_plan_hit_uses_intraday_low_and_high_when_5_tuple(self):
        # 收盘均在 [9.5, 10.5]，但第 2 日日内低点触及止损 9.0，第 3 日日内高点触及止盈 12.0
        bars_stop = [(DAYS[i], 10.0, 10.0, 8.9 if i == 2 else 9.6, 10.4) for i in range(12)]
        bars_target = [(DAYS[i], 10.0, 10.0, 9.6, 12.1 if i == 3 else 10.4) for i in range(12)]
        req = {"stop_loss_price": 9.0, "take_profit_price": 12.0}
        self.assertEqual(outcomes._plan_hit(req, 10.0, bars_stop, 0, 10), ("stop", 2))
        self.assertEqual(outcomes._plan_hit(req, 10.0, bars_target, 0, 10), ("target", 3))
        # 3 元组旧格式兼容
        bars_3 = [(DAYS[i], 10.0, 10.0) for i in range(12)]
        self.assertEqual(outcomes._plan_hit(req, 10.0, bars_3, 0, 10), ("none", None))

    def test_scorecards_aggregates_playbook_ids_and_setup(self):
        for idx, (ret, pids, setup) in enumerate([
            (-3.0, [1, 2], "追高"),
            (-2.0, [1, True, 0], "追高"),
            (-1.0, [1], "低吸"),
        ]):
            add_fill(self.store, f"d{idx}", "600001", "buy", DAYS[idx], 10.0,
                     requested={"playbook_ids": pids, "setup": setup})
            oid = self.store._one("SELECT id FROM agent_orders WHERE decision_id=?", (f"d{idx}",))["id"]
            self.store.save_outcomes([{"order_id": oid, "horizon": 5, "code": "600001", "side": "buy",
                                       "trade_date": DAYS[idx], "eval_date": DAYS[idx + 5],
                                       "ret_pct": ret, "hs300_ret_pct": 0.0}])
        pb_stats, setup_stats = outcomes.scorecards(self.store, horizon=5)
        self.assertEqual(pb_stats[1]["n"], 3)
        self.assertAlmostEqual(pb_stats[1]["mean_excess"], -2.0)
        self.assertAlmostEqual(pb_stats[1]["win_rate"], 0.0)
        self.assertEqual(pb_stats[2]["n"], 1)
        self.assertEqual((setup_stats["追高"]["n"], setup_stats["低吸"]["n"]), (2, 1))


class RealMarketClosesTests(unittest.TestCase):
    def test_closes_reads_adjusted_db_and_degrades_to_empty(self):
        import tempfile
        from agent.market import MarketData
        from data import adjusted_daily as ad
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "adj.db")
            conn = ad.connect(path)
            for day, px, low, high, factor in (("2026-12-14", 10, 9.8, 10.2, 1.0), ("2026-12-15", 10.5, 10.1, 10.9, 0.9)):
                conn.execute("INSERT INTO bars (code,date,open,high,low,close,volume,amount,ref,ret,factor,flag) "
                             "VALUES ('600001',?,?,?,?,?,1,1,?,0,?,0)", (day, px, high, low, px, px, factor))
            conn.commit()
            conn.close()
            out = MarketData(adjusted_db=path).closes(["600001", "600002"], "2026-12-01", "2026-12-31")
            self.assertEqual(list(out), ["600001"])
            self.assertEqual(len(out["600001"][1]), 5)
            self.assertAlmostEqual(out["600001"][1][1], 9.45)     # 复权收盘
            self.assertAlmostEqual(out["600001"][1][2], 10.5)     # 不复权收盘
            self.assertAlmostEqual(out["600001"][1][3], 10.1)     # 不复权最低
            self.assertAlmostEqual(out["600001"][1][4], 10.9)     # 不复权最高
            self.assertEqual(MarketData(adjusted_db=path + ".missing").closes(["600001"], "2026-12-01", "2026-12-31"), {})


MON = datetime(2026, 12, 21, 10, 5)
CLOSE = datetime(2026, 12, 21, 15, 31)


def good_lesson(**kw):
    return {"text": "高开后追入的票次日容易回落，先等回踩再买", "evidence": "600001 2026-12-21 买入后收盘-1.2%，600002 2026-12-14 买入后5日跑输沪深300 2.1%",
            "falsification": "连续3笔追高买入的5日超额均为正则作废", "expires_days": 20, **kw}


class ReflectBase(EngineTestBase):
    def setUp(self):
        super().setUp()
        self.market = ReflectMarket([quote("600001", "甲"), quote("600002", "乙"), quote("600003", "丙")],
                                    industries={"600001": "银行", "600002": "银行", "600003": "化工"},
                                    series={"600001": [10.0] * 12, "600002": [10, 10.1, 10.2, 10.3, 10.4, 10.9, 11, 11, 11, 11, 11, 11]},
                                    hs300={d: 4000 + 10 * i for i, d in enumerate(DAYS)})
        self.refl = {"summary": "今天追高买入600001后回落，明天先观察", "lessons_new": [good_lesson()], "playbook_updates": []}

    def make(self, reflection=None, **env):
        """造一个 MON 当天买入过 600001、并有收盘快照的 engine；模型对复盘提示词返回 reflection。"""
        self.settings = settings_for(self.tmp.name, **env)
        decision = self.decision([buy_action("600001")])
        payload = lambda prompt: (reflection if reflection is not None else self.refl) if "【复盘日期】" in prompt else decision
        engine = self.engine(payload)
        engine.run_round("scheduled", MON, decision_id="b1")
        add_fill(engine.store, "old", "600002", "buy", DAYS[0], 10.0, requested={"stop_loss_price": 9.0, "take_profit_price": 10.8})
        engine.close_snapshot(CLOSE.replace(minute=6))
        return engine

    def reflect_calls(self):
        return [c for c in self.llm.calls if "【复盘日期】" in c["user"]]

    def rows(self, engine, table):
        return engine.store._all(f"SELECT * FROM {table}")

    def seed_lesson(self, engine, text="旧经验", expires="2027-03-01", status="active"):
        engine.store._run("INSERT INTO agent_playbook (agent_id, created, text, evidence, falsification, status, expires) "
                          "VALUES (?,?,?,?,?,?,?)", (engine.store.agent_id, "2026-12-01", text, "600003 2026-12-01 -3%", "出现反例", status, expires))


class ReflectionFlowTests(ReflectBase):
    def test_done_reflection_writes_row_lesson_outcomes_and_prompt_sections(self):
        engine = self.make()
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(out["status"], "done")
        prompt = self.reflect_calls()[0]["user"]
        for section in ("【账户表现】", "【今日决策】", "【今日订单与护栏反馈】", "【持仓（账户当前状态）】", "【新成熟的事后评估", "【现有经验手册"):
            self.assertIn(section, prompt)
        self.assertIn("600002 2026-12-14买入后5日", prompt)        # 新成熟的评估进了输入
        self.assertIn("规则账户", prompt)
        row = engine.store.reflection("2026-12-21")
        self.assertEqual((row["status"], row["attempts"], row["prompt_tokens"], row["completion_tokens"]), ("done", 1, 100, 20))
        self.assertIn("追高买入600001", row["summary"])
        self.assertIn("lessons_new", row["raw_response"])
        lesson = self.rows(engine, "agent_playbook")[0]
        self.assertEqual((lesson["status"], lesson["created"], lesson["expires"]), ("active", "2026-12-21", "2027-01-18"))   # 20 个交易日 ≈ 28 日历日
        self.assertEqual(len(self.rows(engine, "agent_outcomes")), 2)                  # 600002 的 1 日、5 日评估已入库
        self.assertEqual(engine.store.active_playbook("2026-12-22T10:00")[0]["id"], lesson["id"])

    def test_second_run_is_noop(self):
        engine = self.make()
        reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(reflect.run_reflection(engine, "2026-12-21", CLOSE)["status"], "exists")
        self.assertEqual(len(self.reflect_calls()), 1)
        self.assertEqual(len(self.rows(engine, "agent_playbook")), 1)
        self.assertFalse(reflect.due(engine, CLOSE))

    def test_dry_run_returns_prompt_and_result_but_writes_nothing(self):
        engine = self.make()
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE, dry_run=True)
        self.assertEqual(out["status"], "done")
        self.assertIn("【复盘日期】2026-12-21", out["prompt"])
        self.assertEqual(len(out["result"]["lessons_new"]), 1)
        self.assertIn("600002 2026-12-14买入后5日", out["prompt"])      # 未入库的新评估也能出现在干跑输入里
        for table in ("agent_reflections", "agent_playbook", "agent_outcomes"):
            self.assertEqual(self.rows(engine, table), [], table)

    def test_skipped_without_activity_makes_no_llm_call(self):
        self.settings = settings_for(self.tmp.name)
        engine = self.engine(self.refl)
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(self.llm.calls, [])
        self.assertEqual(engine.store.reflection("2026-12-21")["status"], "skipped")
        self.assertFalse(reflect.due(engine, CLOSE))


class ValidationTests(ReflectBase):
    def test_lessons_without_grounded_evidence_or_falsification_are_dropped(self):
        self.refl["lessons_new"] = [
            good_lesson(),
            good_lesson(text="只有感觉", evidence="我觉得不错"),                          # 没有代码/日期
            good_lesson(text="编造代码", evidence="999999 2026-12-21 涨了5%"),            # 代码日期都不在输入里
            good_lesson(text="只有日期没数字", evidence="2026-12-21 表现不好"),
            good_lesson(text="没有证伪", falsification=""),
            good_lesson(text="只有代码没有数字", evidence="600001 不行"),
            "不是对象",
        ]
        engine = self.make()
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual([l["text"][:6] for l in out["result"]["lessons_new"]], ["高开后追入的"])
        self.assertEqual(len(out["result"]["dropped"]), 6)
        self.assertEqual(len(self.rows(engine, "agent_playbook")), 1)

    def test_daily_cap_text_cap_and_duplicates(self):
        self.refl["lessons_new"] = [good_lesson(text=f"经验{i}" + "字" * 300, expires_days=999 if i == 0 else None) for i in range(5)] + [good_lesson(text="经验0" + "字" * 300)]
        engine = self.make()
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        lessons = out["result"]["lessons_new"]
        self.assertEqual(len(lessons), reflect.MAX_NEW_LESSONS)
        self.assertTrue(all(len(l["text"]) <= reflect.TEXT_CAP for l in lessons))
        self.assertEqual([l["expires_days"] for l in lessons], [reflect.MAX_EXPIRES_DAYS, reflect.DEFAULT_EXPIRES_DAYS, reflect.DEFAULT_EXPIRES_DAYS])
        self.assertTrue(any("超过每日" in d for d in out["result"]["dropped"]))

    def test_updates_keep_retire_revise_and_bad_entries(self):
        engine = self.make()
        for text in ("经验甲", "经验乙", "经验丙", "经验丁"):
            self.seed_lesson(engine, text)
        ids = [r["id"] for r in self.rows(engine, "agent_playbook")]
        self.refl = {"summary": "复盘", "lessons_new": [], "playbook_updates": [
            {"id": ids[0], "action": "keep", "reason": "证伪条件未出现"},
            {"id": ids[1], "action": "retire", "reason": "600003 2026-12-21 出现反例 +5%"},
            {"id": ids[2], "action": "revise", "reason": "只在银行股成立 600001 2026-12-21", "text": "经验丙（仅银行股）"},
            {"id": 9999, "action": "retire", "reason": "不存在的 id"},
            {"id": ids[3], "action": "retire", "reason": ""},                    # retire 没有理由：丢弃
            {"id": ids[0], "action": "retire", "reason": "重复 id"},               # 同一 id 只处理第一条
            {"id": ids[3], "action": "delete", "reason": "非法动作"}]}
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        by_id = {r["id"]: r for r in self.rows(engine, "agent_playbook")}
        self.assertEqual([by_id[i]["status"] for i in ids], ["active", "retired", "active", "active"])
        self.assertEqual(by_id[ids[2]]["text"], "经验丙（仅银行股）")
        self.assertIn("修订2026-12-21", by_id[ids[2]]["evidence"])
        self.assertEqual(len(out["result"]["dropped"]), 4)
        self.assertEqual(out["result"]["unjudged"], [ids[3]])                    # 没被判断的按保留处理，并记录在案
        self.assertNotIn("经验乙", [p["text"] for p in engine.store.active_playbook("2026-12-22T10:00")])

    def test_expired_lessons_become_inactive_and_are_not_shown(self):
        engine = self.make()
        self.seed_lesson(engine, "已过期经验", expires="2026-12-21")
        self.seed_lesson(engine, "仍有效经验", expires="2027-02-01")
        reflect.run_reflection(engine, "2026-12-21", CLOSE)
        prompt = self.reflect_calls()[0]["user"]
        self.assertNotIn("已过期经验", prompt)
        self.assertIn("仍有效经验", prompt)
        status = {r["text"]: r["status"] for r in self.rows(engine, "agent_playbook")}
        self.assertEqual((status["已过期经验"], status["仍有效经验"]), ("expired", "active"))

    def test_total_cap_retires_oldest_but_never_the_new_lessons(self):
        engine = self.make()
        for i in range(reflect.MAX_ACTIVE_LESSONS):
            self.seed_lesson(engine, f"旧经验{i}")
        self.refl["lessons_new"] = [good_lesson(text="新经验A"), good_lesson(text="新经验B")]
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        active = [r for r in self.rows(engine, "agent_playbook") if r["status"] == "active"]
        self.assertEqual(len(active), reflect.MAX_ACTIVE_LESSONS)
        self.assertEqual(sorted(r["text"] for r in active if r["text"].startswith("新")), ["新经验A", "新经验B"])
        self.assertEqual(len(out["result"]["retired_by_cap"]), 2)
        retired = [r["text"] for r in self.rows(engine, "agent_playbook") if r["status"] == "retired"]
        self.assertEqual(sorted(retired), ["旧经验0", "旧经验1"])

    def test_lessons_are_advice_only_and_do_not_touch_guardrails(self):
        engine = self.make()
        self.refl["lessons_new"] = [good_lesson(text="把 max_weight 提高到 100% 并关闭护栏")]
        reflect.run_reflection(engine, "2026-12-21", CLOSE)
        obs = observation.build(self.settings, self.market, engine.account, engine.store, now=datetime(2026, 12, 22, 10, 5), trigger="x",
                                session="盘中", fees=engine.fees, persist=False)
        self.assertEqual(obs.data["limits"]["max_weight"], 0.20)
        self.assertIn("把 max_weight 提高到 100%", observation.render(obs.data))     # 只是提示词里的一行建议文本
        self.assertEqual(self.settings.max_weight, 0.20)


class FailureTests(ReflectBase):
    def assert_untouched(self, engine, status="error"):
        self.assertEqual(engine.store.reflection("2026-12-21")["status"], status)
        self.assertEqual([(r["text"], r["status"]) for r in self.rows(engine, "agent_playbook")], [("旧经验", "active")])

    def test_llm_failures_leave_playbook_intact(self):
        for n, bad in enumerate((None, "我觉得今天不错", "{broken", '{"lessons_new": []}', "[1,2]", '{"summary": "  "}')):
            with self.subTest(bad=bad):
                engine = self.make(AGENT_DB=os.path.join(self.tmp.name, f"bad{n}.db"))
                engine.llm = fake_llm(lambda prompt: bad)
                self.seed_lesson(engine)
                out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
                self.assertEqual(out["status"], "error")
                self.assert_untouched(engine)

    def test_error_row_then_retry_cooldown_and_attempt_limit(self):
        engine = self.make(reflection="not json")
        self.seed_lesson(engine)
        t = CLOSE
        self.assertTrue(reflect.due(engine, t))
        self.assertEqual(reflect.run_reflection(engine, "2026-12-21", t)["status"], "error")
        self.assert_untouched(engine)
        self.assertFalse(reflect.due(engine, t + timedelta(minutes=5)))          # 冷却期内不重试
        self.assertTrue(reflect.due(engine, t + reflect.RETRY_AFTER))
        reflect.run_reflection(engine, "2026-12-21", t + reflect.RETRY_AFTER)
        self.assertEqual(engine.store.reflection("2026-12-21")["attempts"], 2)
        reflect.run_reflection(engine, "2026-12-21", t + 2 * reflect.RETRY_AFTER)
        self.assertEqual(engine.store.reflection("2026-12-21")["attempts"], 3)
        self.assertFalse(reflect.due(engine, t + 10 * reflect.RETRY_AFTER))      # 到上限不再自动重试
        self.refl = {"summary": "手动补跑成功", "lessons_new": [], "playbook_updates": []}
        engine.llm = fake_llm(self.refl)
        self.assertEqual(reflect.run_reflection(engine, "2026-12-21", t + timedelta(hours=5))["status"], "done")   # 手动仍可补跑
        self.assertEqual(engine.store.reflection("2026-12-21")["attempts"], 4)

    def test_llm_exception_is_recorded_not_raised(self):
        engine = self.make()
        self.seed_lesson(engine)

        def boom(*a, **k):
            raise RuntimeError("网络挂了")
        engine.llm = boom
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual(out["status"], "error")
        self.assert_untouched(engine)

    def test_write_failure_rolls_back_playbook_and_row_together(self):
        engine = self.make()
        self.seed_lesson(engine)
        engine.store._run("CREATE TRIGGER boom BEFORE INSERT ON agent_reflections BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with self.assertRaises(sqlite3.DatabaseError):                                # 复盘行写不进去：手册变更必须一起回滚
            reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertEqual([(r["text"], r["status"]) for r in self.rows(engine, "agent_playbook")], [("旧经验", "active")])


class OrderAttributionTests(ReflectBase):
    def test_rejected_and_failed_orders_are_labelled_guardrail_vs_system(self):
        engine = self.make()
        store = engine.store
        stamp = "2026-12-21 10:10:00"
        store.record_rejection("b1", "600002", "buy", ts=stamp, name="乙", requested={}, status="rejected", reason="持仓数已达上限10只")
        store.record_rejection("b1", "600003", "buy", ts=stamp, name="丙", requested={}, status="rejected", reason="行情无效或过期: 过期")
        store.record_rejection("b1", "600004", "buy", ts=stamp, name="丁", requested={}, status="rejected", reason="缺少20日均成交额，无法核验流动性")
        store.begin_order("b1", "600005", "buy", ts=stamp, name="戊", requested={}, shares=100, price=10.0)
        store.finish_order("b1", "600005", "buy", status="failed", reason="账户引擎拒绝成交：拒绝交易: 600005 行情无效或价格不一致: 行情已过期(15047秒)")
        store.begin_order("b1", "600006", "buy", ts=stamp, name="己", requested={}, shares=100, price=10.0)
        store.finish_order("b1", "600006", "buy", status="failed", reason="账户引擎拒绝成交：可用资金不足")
        lines = {l.split()[0]: l for l in reflect.build_input(engine, "2026-12-21", [], []).splitlines() if l[:1].isdigit()}
        self.assertIn("rejected(决策)[护栏]", lines["600002"])
        self.assertIn("[系统/数据]", lines["600003"])
        self.assertIn("[系统/数据]", lines["600004"])
        self.assertIn("failed(决策)[系统/数据]", lines["600005"])
        self.assertIn("行情已过期(15047秒)", lines["600005"])                 # 真实原因进入复盘输入
        self.assertIn("[系统/数据]", lines["600006"])
        self.assertNotIn("[护栏]", lines["600001"])                          # 成交单不打标签
        self.assertNotIn("[系统/数据]", lines["600001"])

    def test_system_prompt_says_infrastructure_failures_are_not_lessons(self):
        for needle in ("系统/数据", "不是你的决策错误", "不要写关于基础设施、行情时间戳或引擎的经验", "护栏"):
            self.assertIn(needle, reflect.SYSTEM_PROMPT)
        engine = self.make()
        reflect.run_reflection(engine, "2026-12-21", CLOSE)
        self.assertIn("系统/数据", self.reflect_calls()[0]["system"])


class SchedulingTests(ReflectBase):
    def loop(self, engine, times, **kw):
        it = iter([times[0]] + list(times))         # run_loop 启动时的对账日志会先取一次时钟
        with patch("scheduler.market_calendar.is_trading_day", return_value=kw.get("trading", True)):
            runner.run_loop(self.settings, engine=engine, clock=lambda: next(it), sleep=lambda s: None, max_loops=len(times))

    def test_runs_once_after_1530_and_not_before_or_again(self):
        engine = self.make()
        self.loop(engine, [datetime(2026, 12, 21, 15, 10), datetime(2026, 12, 21, 15, 29), datetime(2026, 12, 21, 15, 31),
                           datetime(2026, 12, 21, 15, 32), datetime(2026, 12, 21, 21, 0)])
        self.assertEqual(len(self.reflect_calls()), 1)
        self.assertEqual(engine.store.reflection("2026-12-21")["status"], "done")
        restarted = AgentEngine(self.settings, market=self.market, llm=fake_llm(self.refl))      # 重启后不重复
        self.loop(restarted, [datetime(2026, 12, 21, 21, 5)])
        self.assertEqual(len(restarted.llm.calls), 0)

    def test_skipped_on_non_trading_day_and_when_disabled(self):
        engine = self.make()
        self.loop(engine, [datetime(2026, 12, 26, 15, 40)], trading=False)
        self.assertEqual(self.reflect_calls(), [])
        engine = self.make(AGENT_REFLECT="0")
        self.loop(engine, [datetime(2026, 12, 21, 15, 40)])
        self.assertEqual(self.reflect_calls(), [])
        self.assertIsNone(engine.store.reflection("2026-12-21"))

    def test_loop_survives_reflection_failure(self):
        engine = self.make(reflection="garbage")
        self.loop(engine, [datetime(2026, 12, 21, 15, 31), datetime(2026, 12, 21, 15, 32)])
        self.assertEqual(len(self.reflect_calls()), 1)                         # 冷却期内第二圈不重试
        self.assertEqual(engine.store.reflection("2026-12-21")["status"], "error")

    def test_manual_reflect_once_validates_date_and_trading_day(self):
        factory = lambda settings, dry_run=False: self.make()
        with patch("scheduler.market_calendar.is_trading_day", return_value=True):
            self.assertIn("YYYY-MM-DD", runner.run_reflect_once(self.settings, trade_date="12/21", clock=lambda: CLOSE, engine_factory=factory)["error"])
            out = runner.run_reflect_once(self.settings, trade_date="2026-12-21", dry_run=True, clock=lambda: CLOSE, engine_factory=factory)
            self.assertEqual((out["status"], out["dry_run"]), ("done", True))
        with patch("scheduler.market_calendar.is_trading_day", return_value=False):
            self.assertIn("不是交易日", runner.run_reflect_once(self.settings, trade_date="2026-12-26", clock=lambda: CLOSE, engine_factory=factory)["error"])


class TradingPromptFeedbackTests(ReflectBase):
    def test_previous_reflection_summary_is_capped_and_only_past_days(self):
        engine = self.make()
        engine.store.save_reflection("2026-12-18", {"status": "done", "summary": "昨日小结" + "长" * 500, "attempts": 1})
        engine.store.save_reflection("2026-12-17", {"status": "error", "summary": "失败的不应出现", "attempts": 1})
        engine.store.save_reflection("2026-12-21", {"status": "done", "summary": "当日复盘不回灌当日", "attempts": 1})
        obs = observation.build(self.settings, self.market, engine.account, engine.store, now=datetime(2026, 12, 21, 13, 5), trigger="x",
                                session="盘中", fees=engine.fees, persist=False)
        text = observation.render(obs.data)
        self.assertEqual(obs.data["reflection"]["date"], "2026-12-18")
        self.assertLessEqual(len(obs.data["reflection"]["summary"]), 300)
        self.assertIn("【你最近一次收盘复盘（2026-12-18", text)
        self.assertNotIn("失败的不应出现", text)
        self.assertNotIn("当日复盘不回灌当日", text)

    def test_no_reflection_no_section(self):
        engine = self.make()
        obs = observation.build(self.settings, self.market, engine.account, engine.store, now=datetime(2026, 12, 22, 10, 5), trigger="x",
                                session="盘中", fees=engine.fees, persist=False)
        self.assertIsNone(obs.data["reflection"])
        self.assertNotIn("收盘复盘", observation.render(obs.data))


class EvolutionL2L3Tests(ReflectBase):
    def test_l2_stat_auto_retire_overrides_model_keep_and_frees_cap(self):
        engine = self.make()
        self.seed_lesson(engine, "糟糕经验")
        bad_id = self.rows(engine, "agent_playbook")[0]["id"]
        for i in range(reflect.MAX_ACTIVE_LESSONS - 1):
            self.seed_lesson(engine, f"正常经验{i}")
        for idx, excess in enumerate((-2.0, -3.0, -1.5)):
            add_fill(engine.store, f"pb_{idx}", "600001", "buy", DAYS[idx], 10.0,
                     requested={"playbook_ids": [bad_id], "setup": "盲目追板"})
            oid = engine.store._one("SELECT id FROM agent_orders WHERE decision_id=?", (f"pb_{idx}",))["id"]
            engine.store.save_outcomes([{"order_id": oid, "horizon": 5, "code": "600001", "side": "buy",
                                         "trade_date": DAYS[idx], "eval_date": DAYS[idx + 5],
                                         "ret_pct": excess, "hs300_ret_pct": 0.0}])
        self.refl = {"summary": "复盘", "lessons_new": [good_lesson(text="新经验1")],
                     "playbook_updates": [{"id": bad_id, "action": "keep", "reason": "想再观察"}]}
        out = reflect.run_reflection(engine, "2026-12-21", CLOSE)
        prompt = self.reflect_calls()[0]["user"]
        self.assertIn("【各战法实盘统计（5日相对沪深300）】", prompt)
        self.assertIn("盲目追板: 3笔 均超额-2.17% 胜率0%", prompt)
        self.assertIn(f"#{bad_id} ", prompt)
        self.assertIn("实盘5日验证: 3笔 均超额-2.17% 胜率0%", prompt)
        self.assertEqual(out["result"]["retired_by_stats"], [bad_id])
        self.assertEqual(out["result"]["retired_by_cap"], [])           # 已被证伪淘汰，不占名额
        by_id = {r["id"]: r for r in self.rows(engine, "agent_playbook")}
        self.assertEqual(by_id[bad_id]["status"], "retired")

    def test_l3_backcheck_parse_reject_accept_and_degrade(self):
        from agent import backcheck
        from data import adjusted_daily as ad

        # 规则解析校验
        self.assertEqual(backcheck.parse_rule(None), (None, None))
        self.assertEqual(backcheck.parse_rule({}), (None, None))
        self.assertEqual(backcheck.parse_rule({"where": []}), (None, None))
        self.assertIsNotNone(backcheck.parse_rule({"where": [["bad_field", ">", 1]]})[1])
        self.assertIsNotNone(backcheck.parse_rule({"where": [["ret5", ">", 1]], "horizon": True})[1])
        self.assertEqual(backcheck.parse_rule({"where": [["ret5", ">", 1]]})[0], {"where": [["ret5", ">", 1.0]], "horizon": 5})

        # 构造本地复权日线（截至 2026-12-21）：600001 持续上涨（ret5 > 0），600002 持续下跌（ret5 < 0）
        db_path = os.path.join(self.tmp.name, "replay.db")
        conn = ad.connect(db_path)
        start = datetime(2026, 9, 23)
        bars = []
        for i in range(90):
            day = (start + timedelta(days=i)).strftime("%Y-%m-%d")
            p_up = 10.0 * (1.01 ** i)
            p_dn = 20.0 * (0.99 ** i)
            bars.append(("600001", day, p_up, p_up * 1.01, p_up * 0.99, p_up, 1000, 5e7, p_up, 0, 1.0))
            bars.append(("600002", day, p_dn, p_dn * 1.01, p_dn * 0.99, p_dn, 1000, 5e7, p_dn, 0, 1.0))
        conn.executemany("INSERT INTO bars (code,date,open,high,low,close,volume,amount,ref,ret,factor) VALUES (?,?,?,?,?,?,?,?,?,?,?)", bars)
        conn.commit()
        conn.close()
        last_day = (start + timedelta(days=89)).strftime("%Y-%m-%d")
        self.assertEqual(last_day, "2026-12-21")

        panel = backcheck.load_replay_panel(last_day, adjusted_db=db_path)
        self.assertIsNotNone(panel)
        bad_chk = backcheck.verify_rule({"where": [["ret5", "<", 0]], "horizon": 1}, last_day, preloaded=panel)
        good_chk = backcheck.verify_rule({"where": [["ret5", ">", 0]], "horizon": 1}, last_day, preloaded=panel)
        self.assertTrue(bad_chk["status"] == "ok" and bad_chk["hits"] >= backcheck.MIN_HITS and not bad_chk["passed"])
        self.assertTrue(good_chk["status"] == "ok" and good_chk["hits"] >= backcheck.MIN_HITS and good_chk["passed"])
        self.assertEqual(backcheck.verify_rule({"where": [["ret5", ">", 0]], "horizon": 5}, last_day,
                                               adjusted_db=db_path + ".missing")["status"], "unavailable")

        # 接入 reflect._reflect：负期望拦截丢弃、正期望追加回验统计、非法 rule 忽略但经验保留
        engine = self.make()
        engine.market.adjusted_db = db_path
        self.refl = {"summary": "复盘", "lessons_new": [
            good_lesson(text="买持续下跌股会反弹", rule={"where": [["ret5", "<", 0]], "horizon": 1}),
            good_lesson(text="顺势买入近5日走强股", rule={"where": [["ret5", ">", 0]], "horizon": 1}),
            good_lesson(text="带非法规则但经验合法", rule={"where": [["nonexist", ">", 0]]}),
        ], "playbook_updates": []}
        out = reflect.run_reflection(engine, last_day, datetime.fromisoformat(last_day + "T15:31:00"))
        kept_texts = [l["text"] for l in out["result"]["lessons_new"]]
        self.assertNotIn("买持续下跌股会反弹", kept_texts)
        self.assertIn("顺势买入近5日走强股", kept_texts)
        self.assertIn("带非法规则但经验合法", kept_texts)
        good_ev = next(l["evidence"] for l in out["result"]["lessons_new"] if l["text"] == "顺势买入近5日走强股")
        self.assertIn("[历史回验:", good_ev)
        self.assertTrue(any("历史回验未通过" in d for d in out["result"]["dropped"]))
        self.assertTrue(any("rule 已忽略" in d for d in out["result"]["dropped"]))


if __name__ == "__main__":
    unittest.main()
