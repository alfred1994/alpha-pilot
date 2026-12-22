"""风格池 ML v2 影子：训练不看未来标签、按期重训、只记录不交易、门槛按 10 日不重叠口径。"""
import os
import sys
import tempfile
import unittest
from contextlib import closing

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from strategy import style_ml_v2 as v2
from strategy import style_pools as sp
from strategy import style_shadow as ss
from tests.test_style_pools import synthetic_panel


def fast_model():
    return make_pipeline(StandardScaler(), LogisticRegression(max_iter=300))


def cut(panel, date):
    return {k: frame.loc[:date] for k, frame in panel.items()}


class TrainingTests(unittest.TestCase):
    def setUp(self):
        self.panel = synthetic_panel(n_codes=30, n_days=260)
        self.dates = list(self.panel["close"].index)
        self.codes = list(self.panel["close"].columns)

    def test_training_ignores_data_after_asof(self):
        asof = self.dates[200]
        full = v2.train(self.panel, asof, self.codes, model_factory=fast_model)
        truncated = v2.train(cut(self.panel, asof), asof, self.codes, model_factory=fast_model)
        self.assertEqual(full["label_end"], self.dates[200 - v2.LABEL_LAG - v2.PURGE_DAYS])
        self.assertEqual(full["rows"], truncated["rows"])
        a = v2.score(full, self.panel, asof, self.codes)
        b = v2.score(truncated, cut(self.panel, asof), asof, self.codes)
        self.assertEqual(sorted(a), sorted(b))
        np.testing.assert_allclose([a[c] for c in sorted(a)], [b[c] for c in sorted(b)], rtol=1e-9)

    def test_relative_features_ignore_price_level(self):
        scaled = dict(self.panel)
        for k in ("open", "high", "low", "close"):
            scaled[k] = self.panel[k] * 7.0
        base = v2._features(self.panel, self.codes)
        other = v2._features(scaled, self.codes)
        for name in v2.ABS_COLS + ("rsi14", "pctChg_5d_mean"):
            np.testing.assert_allclose(base[name].to_numpy(), other[name].to_numpy(), rtol=1e-6, atol=1e-9,
                                       equal_nan=True, err_msg=name)

    def test_too_little_history_returns_none(self):
        self.assertIsNone(v2.train(self.panel, self.dates[3], self.codes, model_factory=fast_model))

    def test_train_codes_subset_of_panel(self):
        # 生产中训练股票只是面板的一部分；标签宽表必须与特征按同一组股票对齐
        bundle = v2.train(self.panel, self.dates[200], self.codes[:10] + ["999999"], model_factory=fast_model)
        self.assertEqual(bundle["train_codes"], 10)
        self.assertEqual(len(v2.score(bundle, self.panel, self.dates[200], self.codes)), len(self.codes))


class RecordTests(unittest.TestCase):
    def test_record_retrains_on_schedule_and_skips_history(self):
        panel = synthetic_panel(n_codes=30, n_days=260)
        dates = list(panel["close"].index)
        codes = list(panel["close"].columns)
        with tempfile.TemporaryDirectory() as folder:
            model_path = os.path.join(folder, "v2.pkl")
            kw = dict(model_path=model_path, train_codes=codes, model_factory=fast_model)
            with closing(ss.connect(os.path.join(folder, "shadow.db"))) as conn:
                first = v2.record(conn, cut(panel, dates[200]), dates[200], codes[:12], **kw)
                self.assertEqual((first["status"], first["retrained"], first["scored"]), ("ok", True, 12))
                again = v2.record(conn, cut(panel, dates[205]), dates[205], codes[:12], **kw)
                self.assertFalse(again["retrained"])
                self.assertEqual(again["trained_asof"], dates[200])
                later = v2.record(conn, cut(panel, dates[200 + v2.RETRAIN_EVERY]), dates[200 + v2.RETRAIN_EVERY],
                                  codes[:12], **kw)
                self.assertTrue(later["retrained"])
                self.assertEqual(v2.record(conn, panel, dates[210], codes, **kw)["reason"], "not_latest_date")
                # 模型训练日晚于要记录的日期时不能给过去打分
                self.assertEqual(v2.record(conn, cut(panel, dates[210]), dates[210], codes, **kw)["status"],
                                 "skipped")
                conn.commit()
                rows = conn.execute("SELECT date, COUNT(*), MIN(model_version) FROM ml_scores_v2 GROUP BY 1").fetchall()
                self.assertEqual(rows, [(dates[200], 12, v2.MODEL_VERSION), (dates[205], 12, v2.MODEL_VERSION),
                                        (dates[220], 12, v2.MODEL_VERSION)])
                self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='ml_scores'").fetchone(), "不再建 v1 表")


class ReportTests(unittest.TestCase):
    def test_gate_uses_ten_day_nonoverlapping_t(self):
        panel = synthetic_panel()
        dates = list(panel["close"].index)
        codes = list(panel["close"].columns)
        fwd10 = sp.forward_returns(panel, 10)
        noise = np.random.default_rng(7).normal(0, float(np.nanstd(fwd10.to_numpy())) * 0.7, size=fwd10.shape)
        noisy = fwd10 + noise  # 带噪声的真实信号：逐日 IC 有波动，t 值才有定义
        with tempfile.TemporaryDirectory() as folder:
            db = os.path.join(folder, "shadow.db")
            with closing(ss.connect(db)) as conn:
                conn.execute("INSERT INTO style_candidates VALUES (?,?,?,?,?,?)",
                             (dates[-80], "factor_top", codes[0], 1, 1.0, "{}"))
                conn.executemany("INSERT INTO ml_scores_v2 VALUES (?,?,?,?)",
                                 [(d, c, float(noisy.loc[d, c]), "v2") for d in dates[-80:-20] for c in codes])
                conn.commit()
            report = ss.evaluate(db_path=db, main_db=os.path.join(folder, "none.db"), panel=panel, horizons=(5,),
                                 laya_dir=os.path.join(folder, "no-laya"))
            self.assertEqual(report["ml_v2"]["10d"]["signal_days"], 60)
            self.assertGreater(report["ml_v2"]["10d"]["mean_rank_ic"], 0.3)
            self.assertGreater(report["ml_v2"]["10d"]["t_nonoverlap"], 2)
            self.assertTrue(report["ml_v2"]["promotion_ready"])
            self.assertIn("ML v2", ss.format_report(report))

            with closing(ss.connect(db)) as conn:  # 只有 12 天：不够 20 天门槛
                conn.execute("DELETE FROM ml_scores_v2 WHERE date < ?", (dates[-32],))
                conn.commit()
            report = ss.evaluate(db_path=db, main_db=os.path.join(folder, "none.db"), panel=panel, horizons=(5,),
                                 laya_dir=os.path.join(folder, "no-laya"))
            self.assertFalse(report["ml_v2"]["promotion_ready"])


if __name__ == "__main__":
    unittest.main()
