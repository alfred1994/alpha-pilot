"""风格池 ML 影子 v2：相对价位特征 + 5 日超额标签（只记录分数，不参与选股或交易）。

来源：``scripts/replay_style_ml.py`` 的历史回放（2024-01 ~ 2026-11，风格池内，扣双边成本）。
- 生产 v1（绝对价位特征，次日涨跌标签）：5 日 RankIC -0.014；
- 只把特征改成相对价位：-0.022；
- 相对价位 + “5 日扣费收益高于同日训练股票中位数”标签（本模块）：5 日 +0.046，10 日 +0.058
  （不重叠 t=2.9），但 2026 年两个半年都只有约 +0.01。

因此只做前向影子。门槛事先定在 10 日口径（见 ``style_shadow``），不按结果事后调整。

口径：
- 训练股票为 data/research_universe.json，超参与生产 pooled 模型相同（``pooled_ml._build_model``）；
- 特征由复权日线宽表计算：价位类指标除以当日收盘价，其余 12 维特征公式与生产一致；
- 标签在信号日之后第 6 个交易日收盘才可见，训练只用 ``pos <= asof - 6 - 1`` 的样本；
- 每 ``RETRAIN_EVERY`` 个交易日重训一次，模型缓存在 ``data/ml/style_ml_v2.pkl``。
"""
from __future__ import annotations

import logging
import os
import pickle
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from config import DATA_DIR
from strategy import style_pools as sp
from strategy.qlib_signal import FEATURE_COLS, _compute_macd, _compute_rsi

logger = logging.getLogger("strategy.style_ml_v2")

MODEL_VERSION = "style-rel5-lgbm-v2"
MODEL_PATH = os.path.join(DATA_DIR, "ml", "style_ml_v2.pkl")
RETRAIN_EVERY = 20
LABEL_LAG = 6        # forward_returns(5)：t+1 开盘买入、t+6 开盘卖出，t+6 收盘后才可作为标签
PURGE_DAYS = 1
MIN_TRAIN_ROWS = 500
ABS_COLS = ("ma5", "ma10", "ma20", "ma60", "macd_dif", "macd_dea", "macd_hist", "atr14")
ABS_IDX = [FEATURE_COLS.index(c) for c in ABS_COLS]


def wide_features(panel) -> Dict[str, pd.DataFrame]:
    """与 qlib_signal.build_features 同公式的宽表版本（行=日期，列=股票）；价位类为复权价位。"""
    close, high, low, vol = panel["close"], panel["high"], panel["low"], panel["volume"]
    pct = close.pct_change(fill_method=None) * 100
    out = {f"ma{n}": close.rolling(n).mean() for n in (5, 10, 20, 60)}
    out["rsi14"] = _compute_rsi(close, 14)
    out["macd_dif"], out["macd_dea"], out["macd_hist"] = _compute_macd(close)
    prev = close.shift(1)
    tr = np.fmax(np.fmax((high - low).to_numpy(), (high - prev).abs().to_numpy()), (low - prev).abs().to_numpy())
    out["atr14"] = pd.DataFrame(tr, index=close.index, columns=close.columns).ewm(span=14, min_periods=14).mean()
    out["volume_ratio"] = vol / vol.rolling(20).mean().replace(0, np.nan)
    out["pctChg_5d_mean"] = pct.rolling(5).mean()
    out["pctChg_10d_std"] = pct.rolling(10).std()
    return out


def relative_features(base: dict, close: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """价位类指标除以当日收盘价，消除股价高低的影响；其余指标不变。"""
    out = dict(base)
    for name in ABS_COLS:
        out[name] = base[name] / close - (1 if name.startswith("ma") else 0)
    return out


def fwd5_above_median(panel, train_codes: List[str]) -> pd.DataFrame:
    """5 日前瞻收益是否高于同日训练股票中位数（1/0，标签不可得为 NaN）。"""
    fwd5 = sp.forward_returns(panel, 5)
    median = fwd5[train_codes].median(axis=1)
    return fwd5.gt(median, axis=0).astype(float).where(fwd5.notna())


def _features(panel, codes: List[str]) -> Dict[str, pd.DataFrame]:
    sub = {k: panel[k][codes] for k in ("close", "high", "low", "volume")}
    return relative_features(wide_features(sub), sub["close"])


def train(panel, asof: str, train_codes: Iterable[str], *, model_factory=None, jobs: Optional[int] = None):
    """用截至 asof 已可见的标签训练；样本不足返回 None。"""
    from strategy.pooled_ml import _build_model
    dates = list(panel["close"].index)
    last = dates.index(asof) - LABEL_LAG - PURGE_DAYS
    codes = [c for c in train_codes if c in panel["close"].columns]
    if last < 0 or not codes:
        return None
    feats = _features(panel, codes)
    label = fwd5_above_median(panel, codes)[codes]
    rows = slice(0, last + 1)
    x = np.column_stack([feats[c].iloc[rows].to_numpy(dtype=np.float32).ravel() for c in FEATURE_COLS])
    y = label.iloc[rows].to_numpy(dtype=np.float32).ravel()
    ok = np.isfinite(x).all(axis=1) & np.isfinite(y)
    if ok.sum() < MIN_TRAIN_ROWS or len(np.unique(y[ok])) < 2:
        return None
    model = _build_model(model_factory)
    if jobs and "n_jobs" in model.get_params():
        model.set_params(n_jobs=jobs)
    model.fit(x[ok], y[ok].astype(int))
    return {"model": model, "model_version": MODEL_VERSION, "trained_asof": asof,
            "label_end": dates[last], "rows": int(ok.sum()), "train_codes": len(codes)}


def score(bundle: dict, panel, asof: str, codes: Iterable[str]) -> Dict[str, float]:
    codes = [c for c in codes if c in panel["close"].columns]
    if not codes:
        return {}
    feats = _features(panel, codes)
    x = np.column_stack([feats[c].loc[asof, codes].to_numpy(dtype=float) for c in FEATURE_COLS])
    ok = np.isfinite(x).all(axis=1)
    if not ok.any():
        return {}
    proba = bundle["model"].predict_proba(x[ok])[:, 1] * 100
    return {code: float(p) for code, p in zip(np.asarray(codes)[ok], proba)}


def _load(path: str) -> Optional[dict]:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as f:
            return pickle.load(f)  # 本机训练产物，非外部输入
    except Exception as exc:  # noqa: BLE001 - 缓存损坏时重训
        logger.warning("风格池 ML v2 模型缓存不可读，将重训: %s", exc)
        return None


def _save(bundle: dict, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump(bundle, f)
    os.replace(tmp, path)


def record(conn, panel, asof: str, codes: Iterable[str], *, model_path: str = None,
           train_codes: Iterable[str] = None, model_factory=None, jobs: Optional[int] = 2) -> dict:
    """为风格池成员记录 v2 分数到 ``ml_scores_v2``；只在 asof 为面板最新日时运行。"""
    dates = list(panel["close"].index)
    if asof != dates[-1]:
        return {"status": "skipped", "reason": "not_latest_date"}
    path = model_path or MODEL_PATH
    bundle = _load(path)
    if bundle is not None and str(bundle.get("trained_asof") or "") > asof:
        return {"status": "skipped", "reason": f"model_trained_after_asof({bundle['trained_asof']})"}
    stale = (bundle is None or bundle.get("model_version") != MODEL_VERSION
             or bundle.get("trained_asof") not in dates
             or dates.index(asof) - dates.index(bundle["trained_asof"]) >= RETRAIN_EVERY)
    if stale:
        if train_codes is None:
            from strategy.pooled_ml import _load_research_codes
            train_codes = _load_research_codes()
        bundle = train(panel, asof, train_codes, model_factory=model_factory, jobs=jobs)
        if bundle is None:
            return {"status": "unavailable", "reason": "insufficient_training_rows"}
        _save(bundle, path)
    scores = score(bundle, panel, asof, codes)
    if not scores:
        return {"status": "unavailable", "reason": "no_scores"}
    conn.execute("DELETE FROM ml_scores_v2 WHERE date=?", (asof,))
    conn.executemany("INSERT INTO ml_scores_v2 VALUES (?,?,?,?)",
                     [(asof, code, value, MODEL_VERSION) for code, value in scores.items()])
    return {"status": "ok", "scored": len(scores), "model_version": MODEL_VERSION,
            "trained_asof": bundle["trained_asof"], "label_end": bundle["label_end"], "retrained": stale}
