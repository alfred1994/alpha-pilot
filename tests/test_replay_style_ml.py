"""风格池 ML 历史回放：特征与生产公式一致、无未来数据、评估口径可复现。"""
import os
import sys
import tempfile
import unittest
from contextlib import closing

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts import replay_style_ml as rp
from strategy import style_pools as sp
from strategy import style_shadow as ss
from strategy.qlib_signal import FEATURE_COLS, build_features
from tests.test_style_pools import synthetic_panel

STYLES = ("oversold_rebound", "low_vol_defensive", "factor_top")


def fast_model():
    return make_pipeline(StandardScaler(), LogisticRegression(max_iter=300))


class FeatureTests(unittest.TestCase):
    def test_wide_features_match_production_formula(self):
        panel = synthetic_panel(n_codes=3, n_days=200)
        wide = rp.wide_features(panel)
        code = panel["close"].columns[1]
        frame = pd.DataFrame({c: panel[c][code].to_numpy() for c in ("open", "high", "low", "close", "volume")})
        frame["pctChg"] = frame["close"].pct_change() * 100
        single = build_features(frame)
        for column in FEATURE_COLS:
            np.testing.assert_allclose(wide[column][code].to_numpy(), single[column].to_numpy(),
                                       rtol=1e-9, equal_nan=True, err_msg=column)

    def test_relative_features_ignore_price_level(self):
        panel = synthetic_panel(n_codes=3, n_days=200)
        tripled = {**panel, **{k: panel[k] * 3 for k in ("close", "high", "low")}}
        a = rp.relative_features(rp.wide_features(panel), panel["close"])
        b = rp.relative_features(rp.wide_features(tripled), tripled["close"])
        for column in FEATURE_COLS:
            pd.testing.assert_frame_equal(a[column], b[column], check_exact=False, rtol=1e-9)
        self.assertFalse(np.allclose(rp.wide_features(tripled)["ma5"].iloc[-1], rp.wide_features(panel)["ma5"].iloc[-1]),
                         "v1 的价位特征随股价变化（这正是要对照的问题）")


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.panel = synthetic_panel(n_codes=40, n_days=420)
        self.dates = list(self.panel["close"].index)
        self.codes = list(self.panel["close"].columns)

    def run_replay(self, panel):
        return rp.replay(panel, start=self.dates[330], train_codes=self.codes, styles=STYLES,
                         retrain_every=10, model_factory=fast_model, log=lambda *_: None)

    def test_scores_before_tamper_date_do_not_change(self):
        scores = self.run_replay(self.panel)
        self.assertTrue(set(rp.VARIANTS) | {"ref_reversal5"} <= set(scores.columns))
        for variant in rp.VARIANTS:
            self.assertGreater(scores[variant].notna().mean(), 0.9, variant)

        cut = self.dates[365]
        rng = np.random.default_rng(7)
        tampered = {k: v.copy() for k, v in self.panel.items()}
        noise = pd.DataFrame(1 + rng.normal(0, 0.05, size=tampered["close"].loc[cut:].shape),
                             index=tampered["close"].loc[cut:].index, columns=self.codes)
        for key in ("close", "open", "high", "low", "raw_close", "raw_open"):
            tampered[key].loc[cut:] = tampered[key].loc[cut:] * noise
        again = self.run_replay(tampered)
        before, before_again = scores[scores["date"] < cut], again[again["date"] < cut]
        pd.testing.assert_frame_equal(before.reset_index(drop=True), before_again.reset_index(drop=True))
        after = scores[scores["date"] >= cut].reset_index(drop=True)
        after_again = again[again["date"] >= cut].reset_index(drop=True)
        self.assertFalse(after.equals(after_again), "截断日之后的数据确实影响了打分（测试有效）")

    def test_training_window_respects_label_lag(self):
        seen = []

        class Recorder:
            def __init__(self):
                self.model = fast_model()

            def get_params(self):
                return {}

            def fit(self, x, y):
                seen.append(len(x))
                return self.model.fit(x, y)

            def predict_proba(self, x):
                return self.model.predict_proba(x)

        rp.replay(self.panel, start=self.dates[330], end=self.dates[331], train_codes=self.codes, styles=STYLES,
                  variants=("v1", "rel5"), model_factory=Recorder, log=lambda *_: None)
        base = rp.wide_features(self.panel)
        labels = rp.labels(self.panel, self.codes)
        pos = np.repeat(np.arange(len(self.dates)), len(self.codes))

        def rows(features, label, last):
            x = rp._long(features, FEATURE_COLS, self.codes)
            y = labels[label][self.codes].to_numpy().ravel()
            return int((np.isfinite(x).all(axis=1) & np.isfinite(y) & (pos <= last)).sum())
        rel = rp.relative_features(base, self.panel["close"])
        # 在 pos 330 重训：次日标签滞后 1 + 隔离 1 → 最多用到 328；5 日标签滞后 6 + 1 → 323
        self.assertEqual(seen, [rows(base, "next_up", 328), rows(rel, "fwd5", 323)])
        self.assertGreater(rows(base, "next_up", 329), seen[0])


class EvaluateTests(unittest.TestCase):
    def test_planted_signal_passes_gate_and_noise_does_not(self):
        panel = synthetic_panel(n_codes=40, n_days=300)
        dates = list(panel["close"].index)[150:250]
        fwd = sp.forward_returns(panel, 5)
        rng = np.random.default_rng(3)
        rows = []
        for date in dates:
            for code in panel["close"].columns[:30]:
                rows.append({"date": date, "code": code, "styles": "low_vol_defensive,factor_top",
                             "perfect": fwd.loc[date, code] + rng.normal(0, 0.005), "noise": rng.normal()})
        report = rp.evaluate(pd.DataFrame(rows), panel, horizons=(5,))
        perfect, noise = report["overall"]["perfect"], report["overall"]["noise"]
        self.assertGreater(perfect["5d"]["mean_rank_ic"], 0.8)
        self.assertGreater(perfect["5d"]["top_minus_bottom"], 0)
        self.assertTrue(perfect["gate"])
        self.assertLess(abs(noise["5d"]["mean_rank_ic"]), 0.05)
        self.assertFalse(noise["gate"])
        self.assertEqual(perfect["5d"]["signal_days"], 100)
        self.assertIn("factor_top", report["by_style"])
        self.assertEqual(set(report["by_half"]["perfect"]), {d[:4] + ("H1" if d[5:7] <= "06" else "H2") for d in dates})
        self.assertIn("门槛", rp.format_report(report))

    def test_pool_overlap_against_live_db(self):
        scores = pd.DataFrame({"date": ["2026-11-04"] * 3, "code": ["a", "b", "c"], "styles": ["factor_top"] * 3})
        with tempfile.TemporaryDirectory() as folder:
            db = os.path.join(folder, "s.db")
            with closing(ss.connect(db)) as conn:
                conn.executemany("INSERT INTO style_candidates VALUES (?,?,?,?,?,?)", [
                    ("2026-11-04", "factor_top", "b", 1, 1.0, "{}"), ("2026-11-04", "factor_top", "c", 2, 1.0, "{}"),
                    ("2026-11-04", "trend_strength", "z", 1, 1.0, "{}"), ("2026-11-04", "factor_top", "d", 3, 1.0, "{}")])
                conn.commit()
            overlap = rp.pool_overlap(scores, STYLES, db_path=db)
            self.assertEqual(overlap["jaccard"], {"2026-11-04": 0.5})
            self.assertEqual(rp.pool_overlap(scores, STYLES, db_path=os.path.join(folder, "none", "x.db"))["status"],
                             "unavailable")


if __name__ == "__main__":
    unittest.main()
