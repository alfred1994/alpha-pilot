"""风格池内 pooled ML 分的历史滚动回放（只读复权日线库，不下单、不写交易库）。

用法：
    python scripts/replay_style_ml.py [--start 2024-01-01] [--retrain-every 20] [--jobs 2]

用途：不必等实盘攒 20 个信号日，直接回答“pooled ML 分能否在风格池内排序”。

口径：
- 每个交易日 t 收盘按 strategy.style_pools 重建实盘风格（STYLE_LIVE_STYLES）的候选池；
  收益口径与 style_shadow.evaluate 相同：t+1 开盘买入、持有 h 日后开盘卖出、扣双边成本。
- 模型每 retrain_every 个交易日在 T 日重训，只用 T 日已能看到标签的样本（再隔 1 日），
  只给 [T, 下次重训) 内的日期打分，因此不会用见过未来的模型给过去打分。
- 训练股票为 data/research_universe.json（与生产 pooled 模型相同），超参与生产相同。
- 变体：
  v1   生产特征：均线/MACD/ATR 是绝对价位（按 T 日不复权价缩放为前复权口径），标签为次日收盘涨跌；
  rel  同 12 个指标，但价位类改为相对收盘价的比值；标签同 v1；
  rel5 rel 特征 + “5 日扣费收益高于同日训练股票中位数”标签（与评估口径一致）；
  ref_reversal5  不训练模型，直接用 5 日反转（-5 日涨幅）排序，作为“简单规则”参照。
- 已知差异：历史 ST 名单与估值快照不可得，池子未剔除 ST/亏损股；停牌缺口处滚动指标
  为空（生产按单股连续 K 线计算），这类样本被跳过。
"""
import argparse
import json
import os
import sys
from contextlib import closing
from datetime import datetime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from config import DATA_DIR  # noqa: E402
from strategy import style_pools as sp  # noqa: E402
from strategy.pooled_ml import _build_model, _load_research_codes  # noqa: E402
from strategy.qlib_signal import FEATURE_COLS  # noqa: E402
from strategy.style_ml_v2 import ABS_COLS, relative_features, wide_features  # noqa: E402,F401
from strategy.style_shadow import ROUND_TRIP_COST  # noqa: E402

ABS_IDX = [FEATURE_COLS.index(c) for c in ABS_COLS]
VARIANTS = {"v1": ("abs", "next_up"), "rel": ("rel", "next_up"), "rel5": ("rel", "fwd5")}
LABEL_LAG = {"next_up": 1, "fwd5": 6}   # 信号日之后第几个交易日的收盘标签才可见
PURGE_DAYS = 1
MIN_CODES = 10
MIN_TRAIN_ROWS = 500
GATE_RANK_IC = 0.02
GATE_T_STAT = 2.0
HORIZONS = (5, 10, 20)


# ── 特征与标签（宽表：行=日期，列=股票） ─────────────────────────


def labels(panel, train_codes) -> dict:
    close = panel["close"]
    nxt = close.shift(-1)
    next_up = (nxt > close).astype(float).where(close.notna() & nxt.notna())
    fwd5 = sp.forward_returns(panel, 5)
    median = fwd5[train_codes].median(axis=1)
    above = fwd5.gt(median, axis=0).astype(float).where(fwd5.notna())
    return {"next_up": next_up, "fwd5": above}


def _long(frames, columns, codes) -> np.ndarray:
    """把若干宽表按 (日期, 股票) 展平为 N×K 矩阵，行序为 pos 优先、股票其次。"""
    return np.column_stack([frames[c][codes].to_numpy(dtype=np.float32).ravel() for c in columns])


# ── 回放 ───────────────────────────────────────────────────────


def build_pools(panel, factors, universe, positions, styles) -> dict:
    """{pos: {style: [codes]}}，与 style_shadow.run_daily 相同的选股参数。"""
    ic_fwd = sp.forward_returns(panel, sp.ICConfig().horizon)
    dates = list(panel["close"].index)
    result = {}
    for pos in positions:
        date = dates[pos]
        weights = sp.ic_weights(factors, universe, ic_fwd, pos)
        scores = sp.factor_scores(factors, universe, date, weights)
        pools = sp.select_pools(factors, universe, date, scores=scores)
        result[pos] = {s: list(pools[s]["code"]) for s in styles if s in pools and not pools[s].empty}
    return result


def replay(panel, *, start, end=None, train_codes, styles, retrain_every=20, variants=tuple(VARIANTS),
           model_factory=None, jobs=None, log=print) -> pd.DataFrame:
    """返回逐日池成员打分：列 date, code, styles, <各变体分>。"""
    dates = list(panel["close"].index)
    positions = [p for p, d in enumerate(dates) if d >= start and (end is None or d <= end)]
    if not positions:
        raise ValueError("回放区间内没有交易日")
    factors = sp.compute_factors(panel)
    universe = sp.universe_mask(panel, factors)
    log(f"重建风格池 {len(positions)} 天…")
    pools = build_pools(panel, factors, universe, positions, styles)

    train_codes = [c for c in train_codes if c in panel["close"].columns]
    need = sorted(set(train_codes) | {c for p in pools.values() for codes in p.values() for c in codes})
    sub = {k: panel[k][need] for k in ("close", "high", "low", "volume", "raw_close")}
    base = wide_features(sub)
    feats = {"abs": base, "rel": relative_features(base, sub["close"])}
    scale = (sub["raw_close"] / sub["close"]).replace([np.inf, -np.inf], np.nan)
    scale_ffill = scale.ffill()
    labs = labels(panel, train_codes)

    n_codes = len(train_codes)
    pos_arr = np.repeat(np.arange(len(dates)), n_codes)
    code_idx = np.tile(np.arange(n_codes), len(dates))
    X = {kind: _long(frames, FEATURE_COLS, train_codes) for kind, frames in feats.items()}
    valid = {kind: np.isfinite(m).all(axis=1) for kind, m in X.items()}
    Y = {name: frame[train_codes].to_numpy(dtype=np.float32).ravel() for name, frame in labs.items()}
    log(f"训练股票 {n_codes} 只，样本行 {int(valid['abs'].sum())}（v1）/{int(valid['rel'].sum())}（rel）")

    def fit(variant, pos):
        kind, label = VARIANTS[variant]
        mask = valid[kind] & np.isfinite(Y[label]) & (pos_arr <= pos - LABEL_LAG[label] - PURGE_DAYS)
        if mask.sum() < MIN_TRAIN_ROWS or len(np.unique(Y[label][mask])) < 2:
            return None
        x = X[kind][mask]
        if kind == "abs":
            x = x.copy()
            x[:, ABS_IDX] *= scale_ffill.iloc[pos][train_codes].to_numpy(dtype=np.float32)[code_idx[mask]][:, None]
        model = _build_model(model_factory)
        if jobs and "n_jobs" in model.get_params():
            model.set_params(n_jobs=jobs)
        model.fit(x, Y[label][mask].astype(int))
        return model

    def features_at(kind, pos, codes):
        x = np.column_stack([feats[kind][c].iloc[pos][codes].to_numpy(dtype=float) for c in FEATURE_COLS])
        if kind == "abs":
            x[:, ABS_IDX] *= scale.iloc[pos][codes].to_numpy(dtype=float)[:, None]
        return x

    reversal5 = factors["reversal5"]
    rows, models = [], {}
    for i, pos in enumerate(positions):
        if i % retrain_every == 0:
            models = {v: fit(v, pos) for v in variants}
            log(f"{dates[pos]} 重训：" + ", ".join(f"{v}={'ok' if m is not None else '样本不足'}"
                                                 for v, m in models.items()))
        members = {}
        for style, codes in pools[pos].items():
            for code in codes:
                members.setdefault(code, []).append(style)
        if not members:
            continue
        codes = list(members)
        frame = pd.DataFrame({"date": dates[pos], "code": codes, "styles": [",".join(members[c]) for c in codes]})
        frame["ref_reversal5"] = reversal5.iloc[pos][codes].to_numpy(dtype=float)
        for variant, model in models.items():
            kind = VARIANTS[variant][0]
            x = features_at(kind, pos, codes)
            ok = np.isfinite(x).all(axis=1)
            score = np.full(len(codes), np.nan)
            if model is not None and ok.any():
                score[ok] = model.predict_proba(x[ok])[:, 1] * 100
            frame[variant] = score
        rows.append(frame)
    return pd.concat(rows, ignore_index=True)


# ── 评估 ───────────────────────────────────────────────────────


def _ic_stats(daily: pd.DataFrame, horizon: int) -> dict:
    """daily: index=date, 列 ic/spread。t 值只取每 horizon 天一个样本，避免持有期重叠夸大显著性。"""
    if daily.empty:
        return {}
    ic = daily["ic"]
    sparse = ic.iloc[::horizon]
    t_stat = float(sparse.mean() / sparse.std() * np.sqrt(len(sparse))) if len(sparse) > 2 and sparse.std() > 0 else None
    return {"signal_days": int(len(ic)), "mean_rank_ic": float(ic.mean()),
            "ic_ir": float(ic.mean() / ic.std()) if ic.std() > 0 else None,
            "positive_share": float((ic > 0).mean()), "t_nonoverlap": t_stat,
            "top_minus_bottom": float(daily["spread"].mean())}


def _daily_ic(merged: pd.DataFrame, column: str) -> pd.DataFrame:
    out = {}
    for date, group in merged.dropna(subset=[column, "ret"]).groupby("date"):
        if len(group) < MIN_CODES or group[column].nunique() < 2:
            continue
        ic = group[column].corr(group["ret"], method="spearman")
        if pd.isna(ic):
            continue
        top = group[column] >= group[column].median()
        out[date] = {"ic": ic, "spread": group.loc[top, "ret"].mean() - group.loc[~top, "ret"].mean()}
    return pd.DataFrame.from_dict(out, orient="index").sort_index()


def evaluate(scores: pd.DataFrame, panel, horizons=HORIZONS) -> dict:
    columns = [c for c in scores.columns if c not in ("date", "code", "styles")]
    report = {"columns": columns, "horizons": list(horizons), "overall": {}, "by_style": {}, "by_half": {},
              "first_date": str(scores["date"].min()), "last_date": str(scores["date"].max())}
    exploded = scores.assign(style=scores["styles"].str.split(",")).explode("style")
    for h in horizons:
        fwd = (sp.forward_returns(panel, h) - ROUND_TRIP_COST).stack().rename("ret").reset_index()
        fwd.columns = ["date", "code", "ret"]
        merged = scores.merge(fwd, on=["date", "code"], how="inner")
        for column in columns:
            daily = _daily_ic(merged, column)
            report["overall"].setdefault(column, {})[f"{h}d"] = _ic_stats(daily, h)
            if h != 5 or daily.empty:
                continue
            idx = daily.index.to_series()
            half = idx.str[:4] + np.where(idx.str[5:7] <= "06", "H1", "H2")
            report["by_half"][column] = {k: round(float(v), 4) for k, v in daily["ic"].groupby(half).mean().items()}
            report.setdefault("daily_ic_5d", {})[column] = {d: round(float(v), 4) for d, v in daily["ic"].items()}
        if h == 5:
            style_merged = exploded.merge(fwd, on=["date", "code"], how="inner")
            for style, group in style_merged.groupby("style"):
                report["by_style"][style] = {c: _ic_stats(_daily_ic(group, c), h) for c in columns}
    for column in columns:
        m = report["overall"][column].get("5d") or {}
        report["overall"][column]["gate"] = bool(m.get("mean_rank_ic", 0) >= GATE_RANK_IC
                                                and (m.get("t_nonoverlap") or 0) >= GATE_T_STAT)
    return report


def pool_overlap(scores: pd.DataFrame, styles, db_path=None) -> dict:
    """与实盘 style_shadow.db 中同日池子的重合度（Jaccard），用于确认重建口径一致。"""
    from strategy import style_shadow as ss
    try:
        with closing(ss.connect(db_path, readonly=True)) as conn:
            live = pd.read_sql_query("SELECT date, code, style FROM style_candidates", conn)
    except Exception as exc:  # noqa: BLE001 - 参照项，库不可用不影响回放
        return {"status": "unavailable", "reason": type(exc).__name__}
    live = live[live["style"].isin(styles)]
    out = {}
    for date, group in live.groupby("date"):
        mine = set(scores.loc[scores["date"] == date, "code"])
        if mine:
            theirs = set(group["code"])
            out[date] = round(len(mine & theirs) / len(mine | theirs), 3)
    return {"status": "ok", "jaccard": out}


def format_report(report: dict, overlap: dict = None) -> str:
    names = {"v1": "v1 生产特征", "rel": "rel 相对价位", "rel5": "rel5 相对价位+5日标签",
             "ref_reversal5": "参照: 5日反转"}
    lines = [f"风格池内 ML 历史回放 {report['first_date']} ~ {report['last_date']}"
             f"（t+1开盘买入，持有h日开盘卖出，扣双边成本 {ROUND_TRIP_COST:.2%}）"]
    for column in report["columns"]:
        parts = []
        for h in report["horizons"]:
            m = report["overall"][column].get(f"{h}d") or {}
            if m:
                t = m["t_nonoverlap"]
                parts.append(f"{h}日 IC{m['mean_rank_ic']:+.3f} t{t if t is None else round(t, 1)} "
                             f"为正{m['positive_share']:.0%} 高低差{m['top_minus_bottom'] * 100:+.2f}%")
        gate = " ✅" if report["overall"][column].get("gate") else ""
        lines.append(f"- {names.get(column, column)}{gate}: " + " | ".join(parts)
                     + (f"（{m.get('signal_days', 0)}天）" if parts else ""))
    lines.append(f"门槛: 5日 RankIC≥{GATE_RANK_IC} 且不重叠 t≥{GATE_T_STAT}；✅仅表示可以讨论晋级，需人工确认。")
    lines.append("分半年 5日 IC: " + "; ".join(
        f"{names.get(c, c)} " + " ".join(f"{k}{v:+.3f}" for k, v in halves.items())
        for c, halves in report["by_half"].items()))
    for style, stats in report["by_style"].items():
        lines.append(f"- 风格 {sp.STYLE_LABELS.get(style, style)} 5日 IC: " + " ".join(
            f"{c}{m['mean_rank_ic']:+.3f}" for c, m in stats.items() if m))
    if overlap and overlap.get("status") == "ok" and overlap["jaccard"]:
        values = list(overlap["jaccard"].values())
        lines.append(f"与实盘池子重合度（{len(values)}天）: 平均 {np.mean(values):.0%}，最低 {min(values):.0%}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", default="2024-01-01")
    parser.add_argument("--end")
    parser.add_argument("--panel-start", default="2016-01-01", help="训练历史起点（生产模型使用全部历史）")
    parser.add_argument("--retrain-every", type=int, default=20)
    parser.add_argument("--variants", nargs="+", default=list(VARIANTS), choices=list(VARIANTS))
    parser.add_argument("--jobs", type=int, default=None, help="LightGBM 线程数；生产服务器上建议 2")
    parser.add_argument("--out", default=os.path.join(DATA_DIR, "ml_replay"))
    args = parser.parse_args()

    from data import adjusted_daily
    started = datetime.now()
    panel = adjusted_daily.load_panel(args.panel_start, args.end)
    if not panel:
        raise SystemExit("复权日线库为空，请先运行 python main.py --adjusted-daily-sync")
    train_codes = _load_research_codes()
    if not train_codes:
        raise SystemExit("data/research_universe.json 缺失或为空")
    styles = tuple(config.STYLE_LIVE_STYLES)
    scores = replay(panel, start=args.start, end=args.end, train_codes=train_codes, styles=styles,
                    retrain_every=args.retrain_every, variants=tuple(args.variants), jobs=args.jobs)
    report = evaluate(scores, panel)
    overlap = pool_overlap(scores, styles)
    report["pool_overlap"] = overlap
    report["config"] = {**vars(args), "styles": list(styles), "train_codes": len(train_codes),
                        "elapsed_seconds": round((datetime.now() - started).total_seconds(), 1)}
    os.makedirs(args.out, exist_ok=True)
    stamp = started.strftime("%Y%m%d-%H%M%S")
    with open(os.path.join(args.out, f"style_ml_replay_{stamp}.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    scores.to_csv(os.path.join(args.out, f"style_ml_scores_{stamp}.csv.gz"), index=False)
    print(format_report(report, overlap))
    print(f"耗时 {report['config']['elapsed_seconds']}s，结果: {args.out}")


if __name__ == "__main__":
    main()
