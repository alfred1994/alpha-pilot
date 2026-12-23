"""体彩 NBA AI 自学习、异常排雷、高胜率推荐与胜负玩法单元测试。"""
import json
import os
import random
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lottery import jobs, learning, recommend, signals, sources, store

BJ = ZoneInfo("Asia/Shanghai")

JC_SPREAD_HTML = (
    '<tr class="bet-tb-tr" data-homesxname="爵士" data-awaysxname="开拓者" data-matchdate="2026-11-01" '
    'data-matchtime="03:00" data-simpleleague="美职篮" data-buyendtime="2026-10-31 23:00:00" '
    'data-subactive="dxfdg:0,dxfgg:1,rfsfdg:0,rfsfgg:1" data-matchnum="周六308" data-yszf="224.5">'
    '<td><p data-type="rfsf" data-value="2" data-sp="1.75"></p>'
    '<p class="betmsg"><span title="客队让2.5分">+2.5</span></p>'
    '<p data-type="rfsf" data-value="1" data-sp="1.75"></p></td></tr>'
)
JC_ML_HTML = (
    '<tr class="bet-tb-tr" data-homesxname="爵士" data-awaysxname="开拓者" data-matchdate="2026-11-01" '
    'data-matchtime="03:00" data-simpleleague="美职篮" data-buyendtime="2026-10-31 23:00:00" '
    'data-subactive="sfdg:1,sfgg:1" data-matchnum="周六308">'
    '<td><p data-type="sf" data-value="1" data-sp="1.22"></p>'
    '<p data-type="sf" data-value="2" data-sp="3.45"></p></td></tr>'
)


def rich_espn_payload():
    return {
        "events": [{
            "competitions": [{
                "date": "2026-10-31T19:00Z",
                "status": {"type": {"state": "post", "completed": True}},
                "competitors": [
                    {
                        "homeAway": "home",
                        "team": {"abbreviation": "UTAH"},
                        "score": "112",
                        "linescores": [{"value": 28}, {"value": 30}, {"value": 32}, {"value": 22}],
                        "statistics": [
                            {"name": "fieldGoalsMade-fieldGoalsAttempted", "displayValue": "42-90", "abbreviation": "FG"},
                            {"name": "threePointFieldGoalsMade-threePointFieldGoalsAttempted", "displayValue": "14-36", "abbreviation": "3PT"},
                            {"name": "freeThrowsMade-freeThrowsAttempted", "displayValue": "14-18", "abbreviation": "FT"},
                            {"name": "rebounds", "displayValue": "46", "abbreviation": "REB"},
                            {"name": "assists", "displayValue": "27", "abbreviation": "AST"},
                        ],
                        "leaders": [
                            {"name": "points", "leaders": [{"value": 31, "athlete": {"displayName": "Lauri Markkanen"}}]},
                            {"name": "rating", "leaders": [{"value": 36.5, "athlete": {"displayName": "Lauri Markkanen"}}]},
                        ],
                    },
                    {
                        "homeAway": "away",
                        "team": {"abbreviation": "POR"},
                        "score": "104",
                        "linescores": [{"value": 24}, {"value": 26}, {"value": 22}, {"value": 32}],
                        "statistics": [
                            {"name": "fieldGoalsAttempted", "displayValue": "85"},
                            {"name": "freeThrowsAttempted", "displayValue": "20"},
                            {"name": "threePointFieldGoalsAttempted", "displayValue": "30"},
                            {"name": "rebounds", "displayValue": "40"},
                        ],
                        "leaders": [
                            {"name": "rating", "leaders": [{"value": 29.0, "athlete": {"displayName": "Shaedon Sharpe"}}]},
                        ],
                    },
                ],
                "odds": [{
                    "provider": {"name": "Draft Kings"},
                    "details": "UTAH -3.5",
                    "overUnder": 226.5,
                    "pointSpread": {"home": {"open": {"line": "-2.0"}}},
                    "total": {"over": {"open": {"line": "o224.0"}}},
                    "moneyline": {
                        "home": {"close": {"odds": "-121"}},
                        "away": {"close": {"odds": "+102"}},
                    },
                }],
            }]
        }]
    }


class SourcesExtensionTests(unittest.TestCase):
    def test_merge_jc_backward_compat_and_moneyline(self):
        spread = sources.parse_jc_page(JC_SPREAD_HTML)
        ml = sources.parse_jc_page(JC_ML_HTML)
        # 2-arg legacy caller
        g2 = sources.merge_jc(spread, spread)[0]
        self.assertIsNone(g2["jc_sp_ml_home"])
        self.assertIsNone(g2["jc_sp_ml_away"])
        self.assertIsNone(g2["single_ml"])
        # 3-arg caller with moneyline (274)
        g3 = sources.merge_jc(spread, spread, ml)[0]
        self.assertEqual((g3["jc_sp_ml_home"], g3["jc_sp_ml_away"]), (1.22, 3.45))
        self.assertIs(g3["single_ml"], True)

    def test_parse_espn_extended_fields(self):
        item = sources.parse_espn(rich_espn_payload())[0]
        # De-vigged -121 vs +102
        p_h = 121.0 / 221.0
        p_a = 100.0 / 202.0
        expected_ml = round(p_h / (p_h + p_a), 4)
        self.assertEqual(item["ref_ml_home_prob"], expected_ml)
        self.assertEqual(item["ref_open_line"], -2.0)
        self.assertEqual(item["ref_open_total"], 224.0)
        self.assertEqual(item["home_quarters"], [28, 30, 32, 22])
        self.assertEqual(item["away_quarters"], [24, 26, 22, 32])
        self.assertAlmostEqual(item["box_stats"]["home"]["poss"], 90 + 0.44 * 18, places=2)
        self.assertAlmostEqual(item["box_stats"]["home"]["three_rate"], 36 / 90, places=4)
        self.assertEqual(item["leaders"]["home"]["rating"][0]["player"], "Lauri Markkanen")

        # Fallback moneyLine + EVEN
        fallback_payload = {
            "events": [{"competitions": [{
                "status": {"type": {"state": "pre", "completed": False}},
                "competitors": [
                    {"homeAway": "home", "team": {"abbreviation": "BOS"}},
                    {"homeAway": "away", "team": {"abbreviation": "MIA"}},
                ],
                "odds": [{
                    "details": "BOS -1.0",
                    "overUnder": 215.5,
                    "homeTeamOdds": {"moneyLine": "EVEN"},
                    "awayTeamOdds": {"moneyLine": "-120"},
                }],
            }]}]
        }
        fb = sources.parse_espn(fallback_payload)[0]
        self.assertAlmostEqual(fb["ref_ml_home_prob"], round(0.5 / (0.5 + 120 / 220), 4), places=4)


class LearningAndAnomalyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.folder.name, "lottery.db")

    def tearDown(self):
        self.folder.cleanup()

    def test_idempotent_migration_from_legacy_schema(self):
        raw = sqlite3.connect(self.db)
        raw.execute(
            "CREATE TABLE snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at TEXT NOT NULL, "
            "sale_date TEXT NOT NULL, matchnum TEXT, home TEXT NOT NULL, away TEXT NOT NULL, source TEXT NOT NULL, "
            "jc_line REAL, jc_sp_home REAL, jc_sp_away REAL, jc_total REAL, jc_sp_over REAL, jc_sp_under REAL, "
            "single_spread INTEGER, single_total INTEGER, buy_end TEXT, "
            "ref_provider TEXT, ref_line REAL, ref_total REAL, ref_state TEXT)"
        )
        raw.execute(
            "CREATE TABLE games (sale_date TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL, "
            "matchnum TEXT, home_cn TEXT, away_cn TEXT, tip_at TEXT, buy_end TEXT, state TEXT, "
            "home_score INTEGER, away_score INTEGER, close_ref_line REAL, close_ref_total REAL, "
            "close_captured_at TEXT, updated_at TEXT, PRIMARY KEY (sale_date, home, away))"
        )
        raw.commit()
        raw.close()
        with store.session(self.db) as conn:
            snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}
            game_cols = {r[1] for r in conn.execute("PRAGMA table_info(games)")}
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for col in ("jc_sp_ml_home", "jc_sp_ml_away", "single_ml", "ref_ml_home_prob", "ref_open_line", "ref_open_total"):
            self.assertIn(col, snap_cols)
        for col in ("home_quarters", "away_quarters", "box_stats", "leaders_json", "close_ref_ml_home_prob"):
            self.assertIn(col, game_cols)
        for tbl in ("team_profiles", "player_profiles", "ml_models", "ai_plans"):
            self.assertIn(tbl, tables)

    def test_team_profiles_eb_shrinkage_and_tanking_detection(self):
        with store.session(self.db) as conn:
            for i in range(12):
                day = (datetime(2026, 11, 1) + timedelta(days=i)).strftime("%Y-%m-%d")
                # Utah repeatedly collapses in Q4 & close-shaves as -8.5 favorite
                store.upsert_game(conn, day, {
                    "home": "Utah", "away": "Portland", "matchnum": f"G{i}",
                    "state": "post", "home_score": 102, "away_score": 100,
                    "close_ref_line": -8.5, "close_ref_total": 220.0,
                    "home_quarters": [28, 28, 30, 16],  # +16 after Q3, -14 in Q4
                    "away_quarters": [22, 24, 24, 30],
                    "box_stats": {"home": {"poss": 93.0, "three_rate": 0.33}, "away": {"poss": 94.0, "three_rate": 0.34}},
                    "leaders": {"home": {"rating": [{"player": "Rising Star", "value": 38.0}]}},
                })
            tp = learning.compute_team_profiles(conn, persist=True)
            pp = learning.compute_player_profiles(conn, persist=True)
        utah = tp["Utah"]
        self.assertGreaterEqual(utah["tanking_score"], 0.65, utah)
        self.assertGreater(utah["q4_collapse_rate"], learning.PRIOR_Q4_COLLAPSE)
        self.assertGreater(utah["close_shave_rate"], learning.PRIOR_CLOSE_SHAVE)
        # Slow-pace team shrinks variance -> d_eff > d
        p_slow, d_eff, note = learning.style_adjusted_prob(3.0, "让分", utah, tp["Portland"])
        self.assertGreater(d_eff, 3.0, note)
        self.assertGreater(p_slow, signals.win_probability(3.0, "让分"))
        # New player promoted from leaders RAT
        self.assertIn(("Utah", "Rising Star"), pp)
        self.assertGreater(pp[("Utah", "Rising Star")]["impact_points"], 1.8)

    def test_injury_features_distinguish_recent_vs_long_term_and_gtd(self):
        now = datetime(2026, 11, 10, 16, 0, tzinfo=BJ)
        detail = {
            "away": [
                {"player": "Nikola Jokic", "status": "Out", "updated": "2026-11-10T06:00:00+08:00"},
                {"player": "Devin Booker", "status": "Out", "updated": "2026-10-01T06:00:00+08:00"},  # >14d old
            ],
            "home": [
                {"player": "Stephen Curry", "status": "Questionable", "updated": "2026-11-10T08:00:00+08:00"},
            ],
        }
        feats = learning.compute_injury_features(detail, "GoldenState", "Denver", "主", "让分", now)
        self.assertAlmostEqual(feats["confirmed_injury_edge"], 4.5, places=1)
        self.assertAlmostEqual(feats["gtd_star_risk"], 3.8, places=1)
        self.assertTrue(feats["has_recent_core_injury"])

    def test_market_anomaly_steam_and_veto_rules(self):
        snaps = [
            {"captured_at": "2026-11-10T16:00:00+08:00", "ref_line": -1.5, "ref_total": 220.0},
            {"captured_at": "2026-11-10T18:00:00+08:00", "ref_line": -3.5, "ref_total": 220.0},
        ]
        steam = learning.detect_market_anomaly("让分", "主", 3.5, 0.5, -3.5, snaps, ref_open_line=-1.5)
        self.assertTrue(steam["steam_with_edge"])
        against = learning.detect_market_anomaly("让分", "客", 3.5, 0.5, -3.5, snaps, ref_open_line=-1.5)
        self.assertTrue(against["against_steam"])

        # Veto (a): extreme gap with no recent core injury
        veto_gap = learning.detect_market_anomaly("让分", "主", 7.2, 5.5, -1.7, snaps)
        self.assertTrue(veto_gap["suspicious_veto"])
        ok_gap = learning.detect_market_anomaly(
            "让分", "主", 7.2, 5.5, -1.7, snaps, injury_features={"has_recent_core_injury": True})
        self.assertFalse(ok_gap["suspicious_veto"])

        # Veto (b): violent whipsaw
        whip_snaps = [
            {"captured_at": "2026-11-10T16:00:00+08:00", "ref_line": -2.0},
            {"captured_at": "2026-11-10T17:00:00+08:00", "ref_line": -4.0},
            {"captured_at": "2026-11-10T18:00:00+08:00", "ref_line": -2.0},
            {"captured_at": "2026-11-10T19:00:00+08:00", "ref_line": -4.0},
        ]
        veto_whip = learning.detect_market_anomaly("让分", "主", 2.0, 0.0, -4.0, whip_snaps)
        self.assertTrue(veto_whip["suspicious_veto"])

        # Veto (c): heavy favorite + high tanking + b2b
        veto_tank = learning.detect_market_anomaly(
            "让分", "主", 2.5, -8.5, -11.0, snaps, backed_tanking=0.72, backed_b2b=True)
        self.assertTrue(veto_tank["suspicious_veto"])

    def test_walk_forward_gate_blocks_noise_and_promotes_real_signal(self):
        rng = random.Random(42)
        with store.session(self.db) as conn:
            # 1) Pure random noise -> must NOT promote
            for i in range(90):
                day = (datetime(2026, 9, 1) + timedelta(days=i)).strftime("%Y-%m-%d")
                res = "赢" if rng.random() < 0.5 else "输"
                store.add_pick(conn, {
                    "sale_date": day, "matchnum": f"N{i}", "home": "Utah", "away": "Portland",
                    "strategy": "all_games", "market": "让分", "side": "主", "line": 1.5,
                    "odds": 1.75, "ref_line": -1.5, "edge": 3.0, "p_win": 0.60, "ev": 0.05,
                    "result": res, "pnl": 0.75 if res == "赢" else -1.0,
                })
            noise_res = learning.train_and_evaluate_model(conn, persist=True)
            self.assertFalse(noise_res["promoted"], noise_res)

        # 2) Strong causal signal (edge + steam_align both predict outcome reliably) -> promotes
        db2 = os.path.join(self.folder.name, "good.db")
        with store.session(db2) as conn:
            for i in range(100):
                day_dt = datetime(2026, 9, 1) + timedelta(days=i)
                day = day_dt.strftime("%Y-%m-%d")
                fav = (i % 2 == 0)
                open_l = -1.0 if fav else -4.0
                close_l = -4.5 if fav else -0.5
                edge_val = 4.0 if fav else 0.5
                p_base = round(signals.win_probability(edge_val, "让分"), 4)
                p_true = 0.88 if fav else 0.12
                res = "赢" if rng.random() < p_true else "输"
                store.upsert_game(conn, day, {"home": "Boston", "away": "Miami", "matchnum": f"G{i}",
                                              "buy_end": f"{day}T23:00:00+08:00"})
                store.add_snapshot(conn, day, {
                    "home": "Boston", "away": "Miami", "matchnum": f"G{i}",
                    "ref_open_line": open_l, "ref_line": close_l,
                }, "picks", captured_at=f"{day}T16:00:00+08:00")
                store.add_pick(conn, {
                    "created_at": f"{day}T16:00:00+08:00",
                    "sale_date": day, "matchnum": f"G{i}", "home": "Boston", "away": "Miami",
                    "strategy": "all_games", "market": "让分", "side": "主", "line": -1.5,
                    "odds": 1.75, "ref_line": close_l, "edge": edge_val, "p_win": p_base, "ev": p_base * 1.75 - 1,
                    "result": res, "pnl": 0.75 if res == "赢" else -1.0,
                })
            good_res = learning.train_and_evaluate_model(conn, persist=True)
            self.assertTrue(good_res["promoted"], good_res)
            self.assertLess(good_res["brier_model"], good_res["brier_baseline"] - learning.MIN_BRIER_GAIN)
            self.assertGreater(good_res["metrics"]["base_logit_coef"], learning.MIN_BASE_LOGIT_COEF)
            p_hi = learning.predict_from_weights([0.8, 0, 2, 0, 0, 0.3, 4], good_res["weights"])
            p_lo = learning.predict_from_weights([0.1, 0, 2, 0, 0, 0.3, 4], good_res["weights"])
            self.assertGreater(p_hi, p_lo, "单调性受保护")


class RecommendAndApiTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.folder.name, "lottery.db")

    def tearDown(self):
        self.folder.cleanup()

    def test_recommend_single_priority_and_2leg_stabilizer_and_no_3leg(self):
        now = datetime(2026, 11, 10, 18, 0, tzinfo=BJ)
        with store.session(self.db) as conn:
            # Game A: parlay-only value spread leg (+4.0 pts edge, single_spread=0)
            store.upsert_game(conn, "2026-11-10", {
                "home": "Charlotte", "away": "Washington", "matchnum": "周二301",
                "home_cn": "黄蜂", "away_cn": "奇才",
                "tip_at": "2026-11-11T08:00:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Charlotte", "away": "Washington", "matchnum": "周二301",
                "jc_line": 2.5, "jc_sp_home": 1.75, "jc_sp_away": 1.70,
                "single_spread": 0, "ref_line": -1.5,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            # Game B: strong favorite ML stabilizer (~83% win prob, SP 1.18 -> mild -2% vig loss)
            store.upsert_game(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二302",
                "home_cn": "凯尔特人", "away_cn": "篮网",
                "tip_at": "2026-11-11T08:30:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二302",
                "jc_line": -9.5, "jc_sp_home": 1.72, "jc_sp_away": 1.72,
                "jc_sp_ml_home": 1.18, "jc_sp_ml_away": 3.80, "single_ml": 0,
                "single_spread": 0, "ref_line": -9.5, "ref_ml_home_prob": 0.83,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            # Game C: suspicious vetoed extreme unexplained gap (+7.5 pts)
            store.upsert_game(conn, "2026-11-10", {
                "home": "Detroit", "away": "Atlanta", "matchnum": "周二303",
                "home_cn": "活塞", "away_cn": "老鹰",
                "tip_at": "2026-11-11T09:00:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Detroit", "away": "Atlanta", "matchnum": "周二303",
                "jc_line": 6.5, "jc_sp_home": 1.75, "jc_sp_away": 1.70,
                "single_spread": 1, "ref_line": -1.0,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")

            rec = recommend.build_buyable_plans(conn, "2026-11-10", now)
            self.assertEqual(rec["status"], "recommended")
            self.assertTrue(len(rec["plans"]) >= 1)
            top = rec["plans"][0]
            self.assertEqual(top["type"], "2串1", "严禁 3串1，单场好球搭胜负稳胆")
            self.assertEqual(top["play_mode"], "混合过关")
            self.assertGreater(top["p_win"], 0.48, top)
            self.assertGreaterEqual(top["ev"], recommend.PLAN_MIN_PARLAY_EV)
            self.assertTrue(any(v["matchnum"] == "周二303" for v in rec["vetoed_games"]), "异常偏离被排雷")

            # Persist into ai_plans & settle after games finish
            added = recommend.record_ai_plans(conn, "2026-11-10", "open", now)
            self.assertGreaterEqual(added, 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0], 0, "不污染 picks 表")
            store.upsert_game(conn, "2026-11-10", {"home": "Charlotte", "away": "Washington", "home_score": 110, "away_score": 105, "state": "post"})
            store.upsert_game(conn, "2026-11-10", {"home": "Boston", "away": "Brooklyn", "home_score": 120, "away_score": 101, "state": "post"})
            settled_n = recommend.settle_ai_plans(conn)
            self.assertEqual(settled_n, added)
            plan_row = conn.execute("SELECT result, pnl FROM ai_plans LIMIT 1").fetchone()
            self.assertEqual(plan_row["result"], "赢")
            self.assertGreater(plan_row["pnl"], 0)

    def test_recommend_empty_position_when_no_edge(self):
        now = datetime(2026, 11, 10, 18, 0, tzinfo=BJ)
        with store.session(self.db) as conn:
            store.upsert_game(conn, "2026-11-10", {
                "home": "Miami", "away": "Chicago", "matchnum": "周二310",
                "tip_at": "2026-11-11T08:00:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Miami", "away": "Chicago", "matchnum": "周二310",
                "jc_line": -2.5, "jc_sp_home": 1.70, "jc_sp_away": 1.70,
                "single_spread": 1, "ref_line": -2.5,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            rec = recommend.build_buyable_plans(conn, "2026-11-10", now)
        self.assertEqual(rec["status"], "empty_position")
        self.assertEqual(rec["plans"], [])
        self.assertIn("空仓", rec["empty_reason"])

    def test_signals_moneyline_support(self):
        self.assertEqual(signals.shop_play("胜负", "主"), "胜负：主胜")
        self.assertEqual(signals.shop_play("胜负", "客"), "胜负：主负（客胜）")
        self.assertEqual(signals.ticket_play_mode([{"market": "胜负"}]), "胜负单关")
        self.assertEqual(signals.ticket_play_mode([{"market": "胜负"}, {"market": "胜负"}]), "胜负过关")
        self.assertEqual(signals.ticket_play_mode([{"market": "让分"}, {"market": "胜负"}]), "混合过关")
        self.assertEqual(signals.grade("胜负", "主", 0.0, 105, 100, 1.25), ("赢", 0.25))
        self.assertEqual(signals.grade("胜负", "客", 0.0, 105, 100, 3.10), ("输", -1.0))

    def test_api_exposes_recommended_plan_and_ml_fields_without_leaking_paths(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from web.routers import lottery as router

        app = FastAPI()
        app.include_router(router.router, prefix="/api")
        client = TestClient(app)
        with store.session(self.db) as conn:
            store.upsert_game(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二302",
                "home_cn": "凯尔特人", "away_cn": "篮网",
                "tip_at": "2026-11-11T08:30:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二302",
                "jc_line": -5.5, "jc_sp_home": 1.75, "jc_sp_away": 1.70,
                "jc_sp_ml_home": 1.25, "jc_sp_ml_away": 3.20, "single_ml": 1,
                "single_spread": 1, "ref_line": -9.5, "ref_ml_home_prob": 0.82,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            jobs.settle(conn)

        with patch("lottery.store.LOTTERY_DB", self.db), \
             patch.object(router, "now_beijing", return_value=datetime(2026, 11, 10, 18, 0, tzinfo=BJ)):
            g = client.get("/api/lottery/games").json()
            s = client.get("/api/lottery/summary").json()
            h = client.get("/api/lottery/health").json()

        self.assertIn("recommended_plan", g)
        self.assertEqual(g["recommended_plan"]["status"], "recommended")
        game0 = g["games"][0]
        self.assertEqual(game0["jc_ml_odds"], [1.25, 3.20])
        self.assertIs(game0["single_ml"], True)
        self.assertEqual(game0["ref_ml_home_prob"], 0.82)
        self.assertIn("style_note", game0)
        self.assertIn("risk_tags", game0)
        self.assertIn("ai_plan_summary", s)
        self.assertIn("ml_learning", s)
        self.assertIn("ai_plan_summary", h)
        self.assertIn("ml_learning", h)
        self.assertNotIn(self.folder.name, json.dumps(h, ensure_ascii=False))
        self.assertNotIn(self.folder.name, json.dumps(g, ensure_ascii=False))

    def test_null_captured_at_mixed_with_aware_timestamps_does_not_crash(self):
        now = datetime(2026, 11, 10, 18, 0, tzinfo=BJ)
        mixed_snaps = [
            {"captured_at": None, "source": "picks", "ref_line": -1.5, "jc_line": 1.5},
            {"captured_at": "2026-11-10T16:00:00+08:00", "source": "track", "ref_line": -3.0, "jc_line": 1.5},
            {"captured_at": "", "source": "capture", "ref_line": -2.0},
        ]
        # detect_market_anomaly & _whipsaw_stats
        res = learning.detect_market_anomaly("让分", "主", 3.5, 1.5, -3.0, mixed_snaps)
        self.assertIn("steam_align", res)

        # recommend.build_buyable_plans & learning.build_training_samples
        with store.session(self.db) as conn:
            store.upsert_game(conn, "2026-11-10", {
                "home": "Charlotte", "away": "Washington", "matchnum": "周二399",
                "tip_at": "2026-11-11T08:00:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            conn.execute(
                "INSERT INTO snapshots (captured_at, sale_date, matchnum, home, away, source, jc_line, jc_sp_home, jc_sp_away, single_spread, ref_line) "
                "VALUES ('', '2026-11-10', '周二399', 'Charlotte', 'Washington', 'picks', 2.5, 1.75, 1.70, 1, -1.5)"
            )
            conn.execute(
                "INSERT INTO snapshots (captured_at, sale_date, matchnum, home, away, source, jc_line, jc_sp_home, jc_sp_away, single_spread, ref_line) "
                "VALUES ('2026-11-10T17:00:00+08:00', '2026-11-10', '周二399', 'Charlotte', 'Washington', 'track', 2.5, 1.75, 1.70, 1, -2.5)"
            )
            store.add_pick(conn, {
                "created_at": "2026-11-10T16:30:00+08:00",
                "sale_date": "2026-11-10", "matchnum": "周二399", "home": "Charlotte", "away": "Washington",
                "strategy": "all_games", "market": "让分", "side": "主", "line": 2.5,
                "odds": 1.75, "ref_line": -1.5, "edge": 4.0, "p_win": 0.63, "ev": 0.10,
                "result": "赢", "pnl": 0.75,
            })
            rec = recommend.build_buyable_plans(conn, "2026-11-10", now)
            self.assertIn(rec["status"], ("recommended", "empty_position"))
            samples = learning.build_training_samples(conn)
            self.assertEqual(len(samples), 1)

    def test_player_profiles_causal_no_future_leakage(self):
        with store.session(self.db) as conn:
            # Future game promotes "Unknown Rookie" to high impact
            store.upsert_game(conn, "2026-11-20", {
                "home": "Utah", "away": "Portland", "matchnum": "F1",
                "state": "post", "home_score": 115, "away_score": 100,
                "leaders": {"home": {"rating": [{"player": "Unknown Rookie", "value": 45.0}]}},
            })
            # Past game has Unknown Rookie out injured
            store.upsert_game(conn, "2026-11-05", {
                "home": "Utah", "away": "Portland", "matchnum": "P1",
                "state": "post", "home_score": 100, "away_score": 105,
            })
            inj_detail = json.dumps({
                "home": [{"player": "Unknown Rookie", "status": "Out", "updated": "2026-11-05T10:00:00+08:00"}],
                "away": [],
            })
            store.add_pick(conn, {
                "created_at": "2026-11-05T16:00:00+08:00",
                "sale_date": "2026-11-05", "matchnum": "P1", "home": "Utah", "away": "Portland",
                "strategy": "all_games", "market": "让分", "side": "客", "line": 1.5,
                "odds": 1.75, "ref_line": -1.5, "edge": 2.0, "p_win": 0.56, "ev": -0.02,
                "injury_detail": inj_detail, "result": "赢", "pnl": 0.75,
            })
            # Strictly before 2026-11-05 must NOT contain Unknown Rookie
            past_pp = learning.compute_player_profiles(conn, before_date="2026-11-05", persist=False)
            self.assertNotIn(("Utah", "Unknown Rookie"), past_pp)
            # All-time contains Unknown Rookie with promoted impact (> 0.4)
            all_pp = learning.compute_player_profiles(conn, persist=True)
            self.assertIn(("Utah", "Unknown Rookie"), all_pp)
            self.assertGreater(all_pp[("Utah", "Unknown Rookie")]["impact_points"], 1.0)
            # build_training_samples uses causal player profiles (recent_injury_edge == 0.4 default, NOT promoted)
            samples = learning.build_training_samples(conn)
            self.assertEqual(len(samples), 1)
            self.assertAlmostEqual(samples[0]["x"][3], 0.4, places=2)

    def test_no_single_anchor_plus_neg_ev_stabilizer_and_no_shared_game_across_plans(self):
        now = datetime(2026, 11, 10, 18, 0, tzinfo=BJ)
        with store.session(self.db) as conn:
            # Game A: single-open value anchor (edge +4.5 -> ~65% p_win, ev ~+14%)
            store.upsert_game(conn, "2026-11-10", {
                "home": "Charlotte", "away": "Washington", "matchnum": "周二401",
                "home_cn": "黄蜂", "away_cn": "奇才",
                "tip_at": "2026-11-11T08:00:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Charlotte", "away": "Washington", "matchnum": "周二401",
                "jc_line": 3.0, "jc_sp_home": 1.75, "jc_sp_away": 1.70,
                "single_spread": 1, "ref_line": -1.5,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            # Game B: mild-negative-EV ML stabilizer (0.83 * 1.18 - 1 = -0.0206)
            store.upsert_game(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二402",
                "home_cn": "凯尔特人", "away_cn": "篮网",
                "tip_at": "2026-11-11T08:30:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二402",
                "jc_line": -9.5, "jc_sp_home": 1.72, "jc_sp_away": 1.72,
                "jc_sp_ml_home": 1.18, "jc_sp_ml_away": 3.80, "single_ml": 0,
                "single_spread": 0, "ref_line": -9.5, "ref_ml_home_prob": 0.83,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            # Game C: another parlay-only value leg (+3.5 pts, single_spread=0) so a valid 2-leg exists with Game B
            store.upsert_game(conn, "2026-11-10", {
                "home": "Denver", "away": "Sacramento", "matchnum": "周二403",
                "home_cn": "掘金", "away_cn": "国王",
                "tip_at": "2026-11-11T09:00:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Denver", "away": "Sacramento", "matchnum": "周二403",
                "jc_line": 2.0, "jc_sp_home": 1.78, "jc_sp_away": 1.70,
                "single_spread": 0, "ref_line": -1.5,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")

            rec = recommend.build_buyable_plans(conn, "2026-11-10", now)
            self.assertEqual(len(rec["plans"]), 2)
            p1, p2 = rec["plans"]
            self.assertEqual(p1["type"], "单关")
            self.assertEqual(p2["type"], "2串1")
            g1 = {(l["home"], l["away"]) for l in p1["legs"]}
            g2 = {(l["home"], l["away"]) for l in p2["legs"]}
            self.assertFalse(g1 & g2, "首选与次选不得共享同一场比赛")
            # Verify Game A (single_open=True) was NOT paired with Game B negative-EV stabilizer
            self.assertNotIn(("Charlotte", "Washington"), g2)

            # record_ai_plans persists ONLY tier='首选'
            added_open = recommend.record_ai_plans(conn, "2026-11-10", "open", now)
            added_late = recommend.record_ai_plans(conn, "2026-11-10", "late", now + timedelta(hours=1))
            self.assertEqual((added_open, added_late), (1, 1))
            tiers = [r[0] for r in conn.execute("SELECT tier FROM ai_plans").fetchall()]
            self.assertEqual(tiers, ["首选", "首选"])

            # Settle and verify summarize_ai_plans deduplicates open/late identical ticket
            store.upsert_game(conn, "2026-11-10", {"home": "Charlotte", "away": "Washington", "home_score": 115, "away_score": 100, "state": "post"})
            recommend.settle_ai_plans(conn)
            all_plans = store.get_ai_plans(conn)
            self.assertEqual(len(all_plans), 2)
            dedup_summary = recommend.summarize_ai_plans(all_plans)
            self.assertEqual(dedup_summary["bets"], 1)
            self.assertEqual(dedup_summary["settled"], 1)
            self.assertEqual(dedup_summary["wins"], 1)

    def test_lottery_train_cli_outputs_pure_json(self):
        import subprocess
        env = dict(os.environ)
        env["LOTTERY_DB"] = self.db
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py"), "--lottery-train"],
            env=env, capture_output=True, text=True, encoding="utf-8", check=True,
        )
        parsed = json.loads(proc.stdout)
        self.assertIn("team_profiles_count", parsed)
        self.assertIn("model", parsed)
        self.assertNotIn("A股量化系统", proc.stdout)

    def test_api_jc_snaps_recognizes_moneyline_only_track_snapshot(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from web.routers import lottery as router

        app = FastAPI()
        app.include_router(router.router, prefix="/api")
        client = TestClient(app)
        with store.session(self.db) as conn:
            store.upsert_game(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二499",
                "home_cn": "凯尔特人", "away_cn": "篮网",
                "tip_at": "2026-11-11T08:30:00+08:00", "buy_end": "2026-11-10T23:00:00+08:00", "state": "pre",
            })
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二499",
                "jc_line": -9.5, "jc_sp_home": 1.72, "jc_sp_away": 1.72,
                "jc_sp_ml_home": 1.20, "jc_sp_ml_away": 3.60, "single_ml": 1,
                "ref_line": -9.5, "ref_ml_home_prob": 0.82,
            }, "picks", captured_at="2026-11-10T16:00:00+08:00")
            # ML-only track update (no jc_line, no jc_total)
            store.add_snapshot(conn, "2026-11-10", {
                "home": "Boston", "away": "Brooklyn", "matchnum": "周二499",
                "jc_sp_ml_home": 1.25, "jc_sp_ml_away": 3.30, "single_ml": 1,
            }, "track", captured_at="2026-11-10T18:00:00+08:00")

        with patch("lottery.store.LOTTERY_DB", self.db), \
             patch.object(router, "now_beijing", return_value=datetime(2026, 11, 10, 19, 0, tzinfo=BJ)):
            g = client.get("/api/lottery/games").json()["games"][0]
        self.assertIsNotNone(g["jc_latest"])
        self.assertEqual(g["jc_latest"]["jc_ml_odds"], [1.25, 3.30])


if __name__ == "__main__":
    unittest.main()
