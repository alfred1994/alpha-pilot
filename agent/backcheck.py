"""新经验量化条件本地历史回验闸门（纯本地只读计算，无网络请求）。

对反思生成的选股规律 rule = {"where": [[field, op, value], ...], "horizon": 1|5|10}，
在 <= trade_date 的复权日线上做非重叠截面回放，拦截大样本显著跑输市场的错觉经验。
"""
import sqlite3
from datetime import date, timedelta
from typing import Dict, Optional, Tuple

import numpy as np

from agent.llm import _number
from agent.screen import OPS

REPLAY_FIELDS = {"ret5", "ret20", "vol20", "pos60", "ma20_bias", "atr_pct", "avg_amount20_yi"}
VALID_HORIZONS = (1, 5, 10)
MAX_CONDITIONS = 4
LOOKBACK_CALENDAR_DAYS = 260
MAX_SIGNAL_DAYS = 120
MIN_HISTORY_ROWS = 35
MIN_HITS = 20
REJECT_EXCESS_PCT = -0.5
ROUND_TRIP_FEE = 0.0018
LIMIT_UP_FILTER = 1.095
CHINEXT_LIMIT_UP_FILTER = 1.195


def parse_rule(raw) -> Tuple[Optional[dict], Optional[str]]:
    """校验可选的 rule；为空或无 where 时返回 (None, None)，非法时返回 (None, 原因)。"""
    if raw is None or (isinstance(raw, dict) and (not raw or not raw.get("where"))):
        return None, None
    if not isinstance(raw, dict):
        return None, "rule 不是对象"
    where_raw = raw.get("where")
    if not isinstance(where_raw, list) or not (1 <= len(where_raw) <= MAX_CONDITIONS):
        return None, f"rule.where 须为 1~{MAX_CONDITIONS} 条条件"
    where = []
    for cond in where_raw:
        if not (isinstance(cond, list) and len(cond) == 3 and str(cond[0]) in REPLAY_FIELDS and str(cond[1]) in OPS):
            return None, f"rule 条件非法: {cond}"
        val = _number(cond[2])
        if val is None:
            return None, f"rule 数值非法: {cond}"
        where.append([str(cond[0]), str(cond[1]), val])
    horizon = raw.get("horizon", 5)
    if isinstance(horizon, bool) or horizon not in VALID_HORIZONS:
        return None, f"rule.horizon 须为 {VALID_HORIZONS}"
    return {"where": where, "horizon": int(horizon)}, None


def load_replay_panel(trade_date: str, *, adjusted_db: str = None) -> Optional[dict]:
    """读取 [trade_date - 260d, trade_date] 复权日线并向量化计算 7 个可回放特征（严格 <= trade_date）。"""
    from data import adjusted_daily

    try:
        start = (date.fromisoformat(trade_date) - timedelta(days=LOOKBACK_CALENDAR_DAYS)).isoformat()
        panel = adjusted_daily.load_panel(start, trade_date, db_path=adjusted_db)
    except (FileNotFoundError, sqlite3.Error, ValueError, TypeError):
        return None
    close, open_ = panel.get("close"), panel.get("open")
    high, low, amount = panel.get("high"), panel.get("low"), panel.get("amount")
    if close is None or open_ is None or high is None or low is None or amount is None:
        return None
    if len(close) < MIN_HISTORY_ROWS:
        return None

    prev_c = close.shift(1)
    tr = np.fmax(np.fmax(high - low, (high - prev_c).abs()), (low - prev_c).abs())
    win_lo = close.rolling(60, min_periods=21).min()
    win_hi = close.rolling(60, min_periods=21).max()
    pos60 = ((close - win_lo) / (win_hi - win_lo).replace(0, np.nan) * 100.0).where(win_hi != win_lo, 50.0)
    pos60 = pos60.where(win_lo.notna() & win_hi.notna())
    avg_amount20 = amount.rolling(20, min_periods=1).mean()
    features = {
        "ret5": (close / close.shift(5) - 1) * 100,
        "ret20": (close / close.shift(20) - 1) * 100,
        "vol20": (close / close.shift(1) - 1).rolling(20, min_periods=20).std() * 100,
        "pos60": pos60,
        "ma20_bias": (close / close.rolling(20, min_periods=20).mean() - 1) * 100,
        "atr_pct": tr.rolling(14, min_periods=1).mean() / close * 100,
        "avg_amount20_yi": avg_amount20 / 1e8,
    }
    limit_mult = np.where(close.columns.astype(str).str.startswith(("300", "301", "302")),
                          CHINEXT_LIMIT_UP_FILTER, LIMIT_UP_FILTER)
    buyable_next = open_.shift(-1) < (close * limit_mult)
    return {"features": features, "open": open_, "avg_amount20": avg_amount20,
            "buyable_next": buyable_next, "fwd": {}}


def verify_rule(rule: dict, trade_date: str, *, adjusted_db: str = None,
                min_amount: float = 2e7, preloaded: dict = None) -> dict:
    """在本地复权日线上回验单条 rule，返回 {status, horizon, hits, mean_excess_pct, win_rate, passed}。"""
    panel = preloaded if preloaded is not None else load_replay_panel(trade_date, adjusted_db=adjusted_db)
    if panel is None:
        return {"status": "unavailable"}
    horizon = int(rule.get("horizon", 5))
    open_, avg_amount20, buyable_next = panel["open"], panel["avg_amount20"], panel["buyable_next"]
    fwd = panel["fwd"].get(horizon)
    if fwd is None:
        fwd = (open_.shift(-(1 + horizon)) / open_.shift(-1) - 1 - ROUND_TRIP_FEE) * 100
        panel["fwd"][horizon] = fwd

    elig = buyable_next & (avg_amount20 >= min_amount) & fwd.notna()
    matured_idx = [i for i in range(len(elig)) if elig.iloc[i].any()]
    if not matured_idx:
        return {"status": "ok", "horizon": horizon, "hits": 0,
                "mean_excess_pct": None, "win_rate": None, "passed": True}
    sample_idx = matured_idx[-MAX_SIGNAL_DAYS:][::max(1, horizon)]
    elig_s = elig.iloc[sample_idx]
    fwd_s = fwd.iloc[sample_idx]
    cond_mask = elig_s.copy()
    for field, op, val in rule["where"]:
        feat = panel["features"][field].iloc[sample_idx]
        cond_mask &= feat.notna() & OPS[op](feat, val)

    bench = fwd_s.where(elig_s).mean(axis=1)
    excess = fwd_s.sub(bench, axis=0).where(cond_mask)
    vals = excess.to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    hits = int(vals.size)
    if hits == 0:
        return {"status": "ok", "horizon": horizon, "hits": 0,
                "mean_excess_pct": None, "win_rate": None, "passed": True}
    mean_excess = float(vals.mean())
    win_rate = float((vals > 0).mean())
    passed = not (hits >= MIN_HITS and mean_excess <= REJECT_EXCESS_PCT)
    return {
        "status": "ok", "horizon": horizon, "hits": hits,
        "mean_excess_pct": round(mean_excess, 2), "win_rate": round(win_rate, 4), "passed": passed,
    }
