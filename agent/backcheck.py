"""经验的历史回验闸门（纯本地只读计算，无网络请求）。

对复盘写出的选股规律 rule = {"where": [[字段, 比较, 数值], ...], "horizon": 1|5|10, "avoid": 可选}，
在 WINDOWS 两段互不重叠的历史上做截面回放：每一段都要跑赢（avoid 则是跑输）全市场平均至少 MIN_EXCESS_PCT 才算通过。
实测（2018-2026 复权日线、600 条随机规则）：两段都过的只有 9%，它们在之后的 2025-2026 年仍平均 +0.32%/5日；
只看最近半年、仅拦截明显亏损的旧闸门会放过 93%。
"""
import sqlite3
from datetime import date, timedelta
from typing import Dict, Optional, Tuple

import numpy as np

from agent.llm import _number
from agent.screen import OPS

REPLAY_FIELDS = {"ret5", "ret20", "vol20", "pos60", "ma20_bias", "atr_pct", "avg_amount20_yi"}   # 估值与财报没有逐日历史，不能回放
VALID_HORIZONS = (1, 5, 10)
MAX_CONDITIONS = 6
WINDOWS = (("2018-01-01", "2021-12-31"), ("2022-01-01", "2024-12-31"))
WARMUP_CALENDAR_DAYS, TAIL_CALENDAR_DAYS = 120, 40
SAMPLE_STEP = 5            # 每 5 个交易日取一个信号日；持有期更长时按持有期取，避免样本重叠
MIN_HITS = 200             # 每段窗口的最少命中数
MIN_EXCESS_PCT = 0.2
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
    return {"where": where, "horizon": int(horizon), "avoid": raw.get("avoid") is True}, None


def load_replay_panel(*, adjusted_db: str = None) -> Optional[dict]:
    """读取覆盖 WINDOWS 的复权日线并计算可回放特征；日线库不可用返回 None。"""
    from data import adjusted_daily

    start = (date.fromisoformat(WINDOWS[0][0]) - timedelta(days=WARMUP_CALENDAR_DAYS)).isoformat()
    end = (date.fromisoformat(WINDOWS[-1][1]) + timedelta(days=TAIL_CALENDAR_DAYS)).isoformat()
    try:
        panel = adjusted_daily.load_panel(start, end, db_path=adjusted_db)
    except (FileNotFoundError, sqlite3.Error, ValueError, TypeError):
        return None
    if not panel or len(panel["close"]) == 0:
        return None
    close, open_, high, low, amount = (panel[k].astype("float32") for k in ("close", "open", "high", "low", "amount"))
    prev_c = close.shift(1)
    tr = np.fmax(np.fmax(high - low, (high - prev_c).abs()), (low - prev_c).abs())
    win_lo = close.rolling(60, min_periods=21).min()
    win_hi = close.rolling(60, min_periods=21).max()
    avg_amount20 = amount.rolling(20, min_periods=1).mean()
    features = {
        "ret5": (close / close.shift(5) - 1) * 100,
        "ret20": (close / close.shift(20) - 1) * 100,
        "vol20": (close / prev_c - 1).rolling(20, min_periods=20).std() * 100,
        "pos60": ((close - win_lo) / (win_hi - win_lo).replace(0, np.nan) * 100.0).where(win_hi != win_lo, 50.0).where(win_lo.notna()),
        "ma20_bias": (close / close.rolling(20, min_periods=20).mean() - 1) * 100,
        "atr_pct": tr.rolling(14, min_periods=1).mean() / close * 100,
        "avg_amount20_yi": avg_amount20 / 1e8,
    }
    limit = np.where(close.columns.astype(str).str.startswith(("300", "301", "302")), CHINEXT_LIMIT_UP_FILTER, LIMIT_UP_FILTER)
    return {"features": features, "open": open_, "avg_amount20": avg_amount20, "buyable_next": open_.shift(-1) < (close * limit)}


def verify_rule(rule: dict, panel: Optional[dict], *, min_amount: float = 2e7) -> dict:
    """返回 {status, verified, windows: [{hits, excess_pct}]}；次日开盘买入、持有 horizon 日后开盘卖出，扣来回费用。"""
    if panel is None:
        return {"status": "unavailable", "verified": False, "windows": []}
    horizon, open_ = rule["horizon"], panel["open"]
    fwd = (open_.shift(-(1 + horizon)) / open_.shift(-1) - 1 - ROUND_TRIP_FEE) * 100
    elig = panel["buyable_next"] & (panel["avg_amount20"] >= min_amount) & fwd.notna()
    days = np.asarray(open_.index.astype(str))
    windows = []
    for start, end in WINDOWS:
        idx = np.flatnonzero((days >= start) & (days <= end))[::max(SAMPLE_STEP, horizon)]
        ok = elig.iloc[idx]
        gains = fwd.iloc[idx].where(ok)
        mask = ok.copy()
        for field, op, val in rule["where"]:
            feat = panel["features"][field].iloc[idx]
            mask &= feat.notna() & OPS[op](feat, val)
        vals = gains.sub(gains.mean(axis=1), axis=0).where(mask).to_numpy(dtype=float)
        vals = vals[np.isfinite(vals)]
        windows.append({"hits": int(vals.size), "excess_pct": round(float(vals.mean()), 2) if vals.size else None})
    sign = -1 if rule.get("avoid") else 1
    verified = all(w["hits"] >= MIN_HITS and sign * w["excess_pct"] >= MIN_EXCESS_PCT for w in windows)
    return {"status": "ok", "verified": verified, "windows": windows}
