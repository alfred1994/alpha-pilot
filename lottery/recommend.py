"""AI 高胜率直接可买方案推荐引擎与独立账本结算。

核心原则：
1. 仅基于当前未停售、未开赛的最新竞彩实盘 + 国际参照盘口动态计算；
2. 单关优先；未开单关严禁 3串1 及以上高方差串关，只组最高整票胜率 2串1；
3. 支持低抽水损耗的「胜负（独赢）」强队稳胆做 2串1 搭子腿，拉升整票命中率；
4. 命中 suspicious_veto 的异常/卡盘局一票否决；无达标方案时果断建议空仓观望。
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from lottery import injuries, learning, signals, stats, store
from lottery.teams import KEY2CN

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

PLAN_MIN_SINGLE_EV = 0.015
PLAN_MIN_PARLAY_EV = 0.01
SINGLE_MIN_PWIN = 0.575
SINGLE_ML_MIN_PWIN = 0.62
ANCHOR_MIN_PWIN = 0.56
STABILIZER_MIN_PWIN = 0.70
STABILIZER_MAX_PWIN = 0.90
STABILIZER_MIN_ODDS = 1.12
STABILIZER_MIN_EV = -0.045
PARLAY_MIN_PWIN = 0.36
MAX_PLANS = 2


def _num(value) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _game_id(leg: dict) -> Tuple[str, str]:
    return (leg.get("home") or "", leg.get("away") or "")


def _team_dates_from_conn(conn) -> Dict[str, set]:
    dates: Dict[str, set] = defaultdict(set)
    for row in conn.execute("SELECT sale_date, home, away FROM games"):
        dates[row["home"]].add(row["sale_date"])
        dates[row["away"]].add(row["sale_date"])
    return dates


def _latest_jc_snap(snaps: List[dict], buy_end: Optional[datetime]) -> dict:
    ordered = sorted(snaps or [], key=lambda s: injuries.parse_time(s.get("captured_at")) or _EPOCH)
    valid = [
        s for s in ordered
        if s.get("source") in ("picks", "track")
        and (s.get("jc_line") is not None or s.get("jc_total") is not None or s.get("jc_sp_ml_home") is not None)
        and (buy_end is None or (injuries.parse_time(s.get("captured_at")) or _EPOCH) < buy_end)
    ]
    return valid[-1] if valid else {}


def _latest_ref_from_snaps(game: dict, snaps: List[dict]) -> dict:
    ordered = sorted(snaps or [], key=lambda s: injuries.parse_time(s.get("captured_at")) or _EPOCH)
    ref_line = _num(game.get("close_ref_line"))
    ref_total = _num(game.get("close_ref_total"))
    ref_ml = _num(game.get("close_ref_ml_home_prob"))
    open_line = None
    open_total = None
    for s in ordered:
        if open_line is None and s.get("ref_open_line") is not None:
            open_line = _num(s["ref_open_line"])
        if open_total is None and s.get("ref_open_total") is not None:
            open_total = _num(s["ref_open_total"])
    if ref_line is None:
        for s in reversed(ordered):
            if s.get("ref_line") is not None:
                ref_line = _num(s["ref_line"])
                break
    if ref_total is None:
        for s in reversed(ordered):
            if s.get("ref_total") is not None:
                ref_total = _num(s["ref_total"])
                break
    if ref_ml is None:
        for s in reversed(ordered):
            if s.get("ref_ml_home_prob") is not None:
                ref_ml = _num(s["ref_ml_home_prob"])
                break
    return {
        "ref_line": ref_line,
        "ref_total": ref_total,
        "ref_ml_home_prob": ref_ml,
        "ref_open_line": open_line,
        "ref_open_total": open_total,
    }


def _adjust_prob_with_model_or_rules(p_style: float, market: str, anomaly: dict,
                                     inj_feats: dict, hours_to_close: float,
                                     promoted_model: Optional[dict]) -> Tuple[float, str]:
    """用已晋级 ML 模型校准概率；无晋级模型时回退到规则安全微调。"""
    if promoted_model and promoted_model.get("weights"):
        vec = learning.build_feature_vector(
            p_style, market, anomaly["steam_align"],
            inj_feats["confirmed_injury_edge"], inj_feats["gtd_star_risk"],
            anomaly["script_risk"], hours_to_close,
        )
        pred = learning.predict_from_weights(vec, promoted_model["weights"])
        if pred is not None:
            return pred, f"ml_v{promoted_model.get('id', 1)}"

    adj = 0.0
    if anomaly["against_steam"]:
        adj -= min(0.025, 0.008 * abs(anomaly["steam_align"]))
    if inj_feats["gtd_star_risk"] >= 2.0:
        adj -= min(0.025, 0.007 * inj_feats["gtd_star_risk"])
    if anomaly["backing_heavy_fav"] and anomaly["script_risk"] >= 0.7:
        adj -= 0.015
    return round(max(0.03, min(0.97, p_style + adj)), 4), "style_rule_baseline"


def _build_game_injury_detail(injury_history: Dict[str, List[dict]], home: str, away: str,
                              now: datetime) -> Optional[dict]:
    if not injury_history:
        return None
    out = {}
    for side, team in (("home", home), ("away", away)):
        reports = injury_history.get(team) or []
        valid = [r for r in reports if (injuries.parse_time(r.get("captured_at")) or _EPOCH) <= now]
        if valid:
            out[side] = valid[-1].get("items") or []
    return out if out else None


def _evaluate_candidate_leg(game: dict, jc_snap: dict, ref: dict, snaps: List[dict],
                            market: str, side: str, line: float, odds: float,
                            single_open: Optional[bool], raw_edge: float, p_base: float,
                            home_profile: Optional[dict], away_profile: Optional[dict],
                            player_profiles: Dict[tuple, dict], injury_detail: Optional[dict],
                            team_dates: Dict[str, set], now: datetime,
                            promoted_model: Optional[dict],
                            *, is_ml_prob_direct: bool = False) -> dict:
    home, away = game["home"], game["away"]
    home_cn = game.get("home_cn") or KEY2CN.get(home, home)
    away_cn = game.get("away_cn") or KEY2CN.get(away, away)

    if is_ml_prob_direct:
        p_style = max(0.03, min(0.97, p_base))
        d_eff = raw_edge
        _sigma, style_note = learning.style_game_sigma("让分", home_profile, away_profile)
    else:
        p_style, d_eff, style_note = learning.style_adjusted_prob(raw_edge, market, home_profile, away_profile)

    inj_feats = learning.compute_injury_features(
        injury_detail, home, away, side, market, now, player_profiles)

    backed_team = home if side == "主" else (away if side == "客" else None)
    backed_profile = (home_profile if side == "主" else away_profile) if backed_team else None
    backed_tanking = float((backed_profile or {}).get("tanking_score") or 0.34)
    prev_day = learning._prev_day_iso(game["sale_date"])
    backed_b2b = bool(backed_team and prev_day and prev_day in team_dates.get(backed_team, set()))

    jc_spread = _num(jc_snap.get("jc_line"))
    ref_val = ref["ref_total"] if market == "大小分" else ref["ref_line"]
    anomaly = learning.detect_market_anomaly(
        market, side, raw_edge, jc_spread if market != "大小分" else line, ref_val, snaps,
        ref_open_line=ref["ref_open_line"], ref_open_total=ref["ref_open_total"],
        ref_ml_home_prob=ref["ref_ml_home_prob"],
        backed_tanking=backed_tanking, backed_b2b=backed_b2b, injury_features=inj_feats,
    )

    buy_end_dt = injuries.parse_time(game.get("buy_end"))
    htc = 4.0
    if buy_end_dt is not None:
        htc = max(0.0, min(12.0, (buy_end_dt - now).total_seconds() / 3600.0))

    p_win, model_version = _adjust_prob_with_model_or_rules(
        p_style, market, anomaly, inj_feats, htc, promoted_model)
    ev = signals.expected_value(p_win, odds)

    tags = []
    if anomaly["steam_with_edge"]:
        tags.append("顺国际资金")
    if anomaly["against_steam"]:
        tags.append("逆资金回调")
    if anomaly["suspicious_veto"]:
        tags.append("疑似异常盘排雷")
    if backed_tanking >= 0.65 and backed_team:
        tags.append("末节卡盘高危")
    if inj_feats["gtd_star_risk"] >= 2.0:
        tags.append("核心出战成疑")
    if backed_b2b and backed_team:
        tags.append("背靠背")

    # 识别是否开出单关 / 是否调线
    base_pick_snap = next((s for s in sorted(snaps, key=lambda x: injuries.parse_time(x.get("captured_at")) or _EPOCH)
                           if s.get("source") == "picks"), {})
    line_changed = False
    if market == "让分" and base_pick_snap.get("jc_line") is not None:
        line_changed = (jc_snap.get("jc_line") != base_pick_snap.get("jc_line")
                        or jc_snap.get("jc_sp_home") != base_pick_snap.get("jc_sp_home")
                        or jc_snap.get("jc_sp_away") != base_pick_snap.get("jc_sp_away"))
    elif market == "大小分" and base_pick_snap.get("jc_total") is not None:
        line_changed = (jc_snap.get("jc_total") != base_pick_snap.get("jc_total")
                        or jc_snap.get("jc_sp_over") != base_pick_snap.get("jc_sp_over")
                        or jc_snap.get("jc_sp_under") != base_pick_snap.get("jc_sp_under"))
    elif market == "胜负" and base_pick_snap.get("jc_sp_ml_home") is not None:
        line_changed = (jc_snap.get("jc_sp_ml_home") != base_pick_snap.get("jc_sp_ml_home")
                        or jc_snap.get("jc_sp_ml_away") != base_pick_snap.get("jc_sp_ml_away"))

    return {
        "matchnum": game.get("matchnum"),
        "home": home, "away": away,
        "home_cn": home_cn, "away_cn": away_cn,
        "matchup": f"{away_cn}(客) VS {home_cn}(主)",
        "market": market, "side": side, "line": float(line),
        "selection": signals.describe(market, side, float(line), home_cn, away_cn),
        "shop_option": signals.shop_play(market, side),
        "odds": round(float(odds), 4),
        "ref_line": ref_val,
        "edge": round(float(raw_edge), 2),
        "d_eff": round(float(d_eff), 2),
        "p_base": round(float(p_base), 4),
        "p_style": round(float(p_style), 4),
        "p_win": round(float(p_win), 4),
        "ev": round(float(ev), 4),
        "single_open": None if single_open is None else bool(single_open),
        "buy_end": game.get("buy_end"),
        "sale_closed": False,
        "line_changed": bool(line_changed),
        "style_note": style_note,
        "injury_features": inj_feats,
        "anomaly": anomaly,
        "risk_tags": tags,
        "model_version": model_version,
        "backed_tanking": backed_tanking,
        "backed_b2b": backed_b2b,
    }


def _evaluate_all_legs_for_game(game: dict, jc_snap: dict, ref: dict, snaps: List[dict],
                                home_profile: Optional[dict], away_profile: Optional[dict],
                                player_profiles: Dict[tuple, dict], injury_detail: Optional[dict],
                                team_dates: Dict[str, set], now: datetime,
                                promoted_model: Optional[dict]) -> List[dict]:
    legs = []
    # 1. 让分胜负
    jc_line = _num(jc_snap.get("jc_line"))
    ref_line = ref.get("ref_line")
    if jc_line is not None and ref_line is not None:
        d = jc_line - ref_line
        if d != 0:
            side = "主" if d > 0 else "客"
            odds = _num(jc_snap.get("jc_sp_home" if side == "主" else "jc_sp_away"))
            if odds and odds > 1:
                p_base = signals.win_probability(abs(d), "让分")
                legs.append(_evaluate_candidate_leg(
                    game, jc_snap, ref, snaps, "让分", side, jc_line, odds,
                    jc_snap.get("single_spread"), abs(d), p_base,
                    home_profile, away_profile, player_profiles, injury_detail,
                    team_dates, now, promoted_model,
                ))
    # 2. 大小分
    jc_total = _num(jc_snap.get("jc_total"))
    ref_total = ref.get("ref_total")
    if jc_total is not None and ref_total is not None:
        d = ref_total - jc_total
        if d != 0:
            side = "大" if d > 0 else "小"
            odds = _num(jc_snap.get("jc_sp_over" if side == "大" else "jc_sp_under"))
            if odds and odds > 1:
                p_base = signals.win_probability(abs(d), "大小分")
                legs.append(_evaluate_candidate_leg(
                    game, jc_snap, ref, snaps, "大小分", side, jc_total, odds,
                    jc_snap.get("single_total"), abs(d), p_base,
                    home_profile, away_profile, player_profiles, injury_detail,
                    team_dates, now, promoted_model,
                ))
    # 3. 胜负（独赢）— 两侧都评估，以便强队稳胆做 2串1 搭子腿
    ml_home_sp = _num(jc_snap.get("jc_sp_ml_home"))
    ml_away_sp = _num(jc_snap.get("jc_sp_ml_away"))
    p_ml_home = ref.get("ref_ml_home_prob")
    if p_ml_home is None and ref_line is not None:
        p_ml_home = signals.win_probability(-ref_line, "让分")
    if p_ml_home is not None and (0.02 < p_ml_home < 0.98):
        for side, sp, p_side in (("主", ml_home_sp, p_ml_home), ("客", ml_away_sp, 1.0 - p_ml_home)):
            if not sp or sp <= 1:
                continue
            raw_edge = (p_side - (1.0 / sp)) * 10.0  # 等效分差提示
            legs.append(_evaluate_candidate_leg(
                game, jc_snap, ref, snaps, "胜负", side, 0.0, sp,
                jc_snap.get("single_ml"), raw_edge, p_side,
                home_profile, away_profile, player_profiles, injury_detail,
                team_dates, now, promoted_model, is_ml_prob_direct=True,
            ))
    return legs


def _leg_reasons_and_warnings(legs: List[dict], *, is_parlay: bool = False) -> Tuple[List[str], List[str]]:
    reasons = []
    warnings = []
    for leg in legs:
        prefix = f"{leg.get('matchnum') or leg['home_cn']} "
        if leg.get("companion") and leg["market"] == "胜负":
            reasons.append(f"{prefix}强队独赢稳胆（真实胜率 {leg['p_win']*100:.1f}%、损耗 {leg['ev']*100:+.1f}%），显著拉升整票命中率")
        elif leg["market"] == "胜负":
            reasons.append(f"{prefix}胜负独赢具备价格优势（胜率 {leg['p_win']*100:.1f}%、期望 {leg['ev']*100:+.1f}%）")
        else:
            reasons.append(f"{prefix}竞彩比国际盘便宜 {leg['edge']:.1f} 分（{leg['style_note']}）")
        if leg["anomaly"]["steam_with_edge"]:
            reasons.append(f"{prefix}国际资金同向移动（{leg['anomaly']['steam_align']:+.1f} 分），竞彩滞后建议尽早核对出票")
        if leg["injury_features"]["confirmed_injury_edge"] >= 1.5:
            reasons.append(f"{prefix}近期确认伤停带来 +{leg['injury_features']['confirmed_injury_edge']:.1f} 分净优势")
        if leg["anomaly"]["against_steam"]:
            warnings.append(f"{prefix}国际盘近期反向回调 {leg['anomaly']['steam_align']:+.1f} 分，已自动下修胜率")
        if leg["injury_features"]["gtd_star_risk"] >= 2.0:
            warnings.append(f"{prefix}我方核心出战成疑（权重 {leg['injury_features']['gtd_star_risk']:.1f}），存在停售后变阵风险")
        if leg["line_changed"]:
            warnings.append(f"{prefix}出单后竞彩盘口/SP 有变动，打票前请核对实体机实时盘口")
    if is_parlay:
        warnings.append("2串1 两场全中才算赢，任一场失利整票记 -1 单位；请勿自行升级为 3串1 及以上。")
    return reasons, warnings


def _format_plan(tier: str, kind: str, legs: List[dict], utility: float, model_version: str) -> dict:
    odds = 1.0
    p_win = 1.0
    buy_ends = []
    line_changed = False
    for leg in legs:
        odds *= leg["odds"]
        p_win *= leg["p_win"]
        if leg.get("buy_end"):
            dt = injuries.parse_time(leg["buy_end"])
            if dt is not None:
                buy_ends.append((dt, leg["buy_end"]))
        if leg.get("line_changed"):
            line_changed = True
    odds = round(odds, 4)
    p_win = round(p_win, 4)
    ev = round(p_win * odds - 1.0, 4)
    breakeven = round(1.0 / odds, 4)
    earliest_end = min(buy_ends, key=lambda pair: pair[0])[1] if buy_ends else None
    reasons, warnings = _leg_reasons_and_warnings(legs, is_parlay=len(legs) > 1)
    if earliest_end:
        parsed_end = injuries.parse_time(earliest_end)
        if parsed_end:
            warnings.insert(0, f"最晚打票时间：{parsed_end.strftime('%m-%d %H:%M')} 前（以体彩店终端机为准）")

    public_legs = [
        {
            "matchnum": leg["matchnum"], "home": leg["home"], "away": leg["away"],
            "home_cn": leg["home_cn"], "away_cn": leg["away_cn"],
            "matchup": leg["matchup"], "market": leg["market"], "side": leg["side"],
            "line": leg["line"], "selection": leg["selection"],
            "shop_option": leg["shop_option"], "odds": leg["odds"],
            "p_win": leg["p_win"], "ev": leg["ev"], "edge": leg["edge"],
            "single_open": leg["single_open"], "companion": bool(leg.get("companion")),
            "buy_end": leg["buy_end"], "line_changed": leg["line_changed"],
            "risk_tags": leg["risk_tags"],
        }
        for leg in legs
    ]
    return {
        "tier": tier,
        "type": kind,
        "play_mode": signals.ticket_play_mode(public_legs),
        "label": " × ".join(f"{l['matchnum'] or ''} {l['selection']}".strip() for l in public_legs),
        "leg_key": store.ai_plan_leg_key(public_legs),
        "legs": public_legs,
        "odds": odds,
        "p_win": p_win,
        "breakeven": breakeven,
        "ev": ev,
        "score": round(utility, 4),
        "buy_end": earliest_end,
        "sale_closed": False,
        "line_changed": line_changed,
        "reasons": reasons,
        "warnings": warnings,
        "model_version": model_version,
    }


def _collect_vetoed(all_legs: List[dict]) -> List[dict]:
    seen = set()
    vetoed = []
    for leg in all_legs:
        if not leg["anomaly"]["suspicious_veto"]:
            continue
        key = (leg["matchnum"], leg["home"], leg["away"], leg["market"], leg["side"])
        if key in seen:
            continue
        seen.add(key)
        vetoed.append({
            "matchnum": leg["matchnum"],
            "matchup": leg["matchup"],
            "market": leg["market"],
            "selection": leg["selection"],
            "reasons": leg["anomaly"]["veto_reasons"],
        })
    return vetoed


def evaluate_game_insights(conn, sale_date: str, games: List[dict],
                           snapshots_by_game: Dict[Tuple[str, str], List[dict]],
                           now: datetime) -> Dict[Tuple[str, str], dict]:
    """为当日所有场次生成 style_note、risk_tags 和 ref_ml_home_prob（供列表页展示）。"""
    team_profiles = store.get_team_profiles(conn)
    player_profiles = store.get_player_profiles(conn)
    team_dates = _team_dates_from_conn(conn)
    promoted = store.get_latest_ml_model(conn, promoted_only=True)
    inj_hist = store.injury_history(conn, {t for g in games for t in (g["home"], g["away"])}) \
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='injury_reports'").fetchone() else {}
    out = {}
    for g in games:
        key = (g["home"], g["away"])
        snaps = snapshots_by_game.get(key, [])
        buy_end = injuries.parse_time(g.get("buy_end"))
        jc_snap = _latest_jc_snap(snaps, buy_end)
        ref = _latest_ref_from_snaps(g, snaps)
        hp = team_profiles.get(g["home"])
        ap = team_profiles.get(g["away"])
        _sigma, style_note = learning.style_game_sigma("让分", hp, ap)
        inj_detail = _build_game_injury_detail(inj_hist, g["home"], g["away"], now)
        legs = _evaluate_all_legs_for_game(
            g, jc_snap, ref, snaps, hp, ap, player_profiles, inj_detail, team_dates, now, promoted)
        tags = []
        for leg in legs:
            for t in leg["risk_tags"]:
                if t not in tags:
                    tags.append(t)
        out[key] = {
            "style_note": style_note,
            "risk_tags": tags,
            "ref_ml_home_prob": ref.get("ref_ml_home_prob"),
            "jc_ml_odds": [jc_snap.get("jc_sp_ml_home"), jc_snap.get("jc_sp_ml_away")]
            if (jc_snap.get("jc_sp_ml_home") is not None or jc_snap.get("jc_sp_ml_away") is not None) else None,
            "single_ml": None if jc_snap.get("single_ml") is None else bool(jc_snap["single_ml"]),
        }
    return out


def build_buyable_plans(conn, sale_date: str, now: datetime,
                        *, recorded_plans: Optional[List[dict]] = None) -> dict:
    """动态构建当前未停售场次的高胜率直接可买推荐方案（严禁 >=3串1）。"""
    games = [dict(r) for r in conn.execute(
        "SELECT * FROM games WHERE sale_date=? ORDER BY matchnum", (sale_date,))]
    snaps_by_game: Dict[Tuple[str, str], List[dict]] = defaultdict(list)
    for row in conn.execute("SELECT * FROM snapshots WHERE sale_date=? ORDER BY captured_at", (sale_date,)):
        snaps_by_game[(row["home"], row["away"])].append(dict(row))

    team_profiles = store.get_team_profiles(conn)
    player_profiles = store.get_player_profiles(conn)
    team_dates = _team_dates_from_conn(conn)
    promoted = store.get_latest_ml_model(conn, promoted_only=True)
    model_version = f"ml_v{promoted['id']}" if promoted else "style_rule_baseline"
    model_badge = "AI 概率校准模型（已通过样本外晋级）" if promoted else "风格校准 + 异常排雷规则模型（冷启动积累中）"

    has_inj = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='injury_reports'").fetchone()
    inj_hist = store.injury_history(conn, {t for g in games for t in (g["home"], g["away"])}) if has_inj else {}

    open_games = []
    for g in games:
        buy_end = injuries.parse_time(g.get("buy_end"))
        tip_at = injuries.parse_time(g.get("tip_at"))
        is_closed = (buy_end is not None and buy_end <= now)
        is_started = (g.get("state") not in (None, "", "pre")) or (tip_at is not None and tip_at <= now) or (g.get("home_score") is not None)
        if not is_closed and not is_started:
            open_games.append(g)

    if not open_games:
        hist_plans = recorded_plans if recorded_plans is not None else store.get_ai_plans(conn, sale_date)
        return {
            "status": "all_closed",
            "as_of": now.isoformat(timespec="seconds"),
            "model_badge": model_badge,
            "model_version": model_version,
            "plans": [],
            "recorded_plans": hist_plans,
            "vetoed_games": [],
            "empty_reason": "当日所有场次均已停售或开赛，以下为停售前已记录的推荐方案（如有）。" if hist_plans else "当日所有场次均已停售或开赛，停售前未产生符合门槛的推荐方案。",
            "closest_watched": [],
        }

    all_legs: List[dict] = []
    for g in open_games:
        snaps = snaps_by_game.get((g["home"], g["away"]), [])
        buy_end = injuries.parse_time(g.get("buy_end"))
        jc_snap = _latest_jc_snap(snaps, buy_end)
        ref = _latest_ref_from_snaps(g, snaps)
        inj_detail = _build_game_injury_detail(inj_hist, g["home"], g["away"], now)
        all_legs.extend(_evaluate_all_legs_for_game(
            g, jc_snap, ref, snaps,
            team_profiles.get(g["home"]), team_profiles.get(g["away"]),
            player_profiles, inj_detail, team_dates, now, promoted,
        ))

    vetoed = _collect_vetoed(all_legs)
    safe_legs = [leg for leg in all_legs if not leg["anomaly"]["suspicious_veto"]]

    # 优先级 1：单关高胜率直买
    singles = []
    for leg in safe_legs:
        min_p = SINGLE_ML_MIN_PWIN if leg["market"] == "胜负" else SINGLE_MIN_PWIN
        if leg["single_open"] is True and leg["ev"] >= PLAN_MIN_SINGLE_EV and leg["p_win"] >= min_p:
            utility = leg["p_win"] + 0.45 * leg["ev"]
            singles.append((utility, leg))
    singles.sort(key=lambda item: item[0], reverse=True)

    # 优先级 2：高胜率 2串1（严禁 >=3串1）
    anchors = [leg for leg in safe_legs if leg["ev"] >= PLAN_MIN_SINGLE_EV and leg["p_win"] >= ANCHOR_MIN_PWIN]
    stabilizers = [
        leg for leg in safe_legs
        if (
            (leg["ev"] >= PLAN_MIN_SINGLE_EV and leg["p_win"] >= ANCHOR_MIN_PWIN)
            or (
                leg["market"] == "胜负"
                and STABILIZER_MIN_PWIN <= leg["p_win"] <= STABILIZER_MAX_PWIN
                and leg["odds"] >= STABILIZER_MIN_ODDS
                and leg["ev"] >= STABILIZER_MIN_EV
                and not (leg["backed_b2b"] and leg["backed_tanking"] >= 0.55)
            )
        )
    ]

    parlays = []
    seen_pairs = set()
    for anchor in anchors:
        for comp in stabilizers:
            if _game_id(anchor) == _game_id(comp):
                continue
            # 负期望稳胆腿仅用于解锁未开单关的锚点腿；已开单关的锚点不得与负期望稳胆串关
            if anchor["single_open"] is True and comp["ev"] < PLAN_MIN_SINGLE_EV:
                continue
            pair_id = tuple(sorted([
                (anchor["matchnum"] or "", anchor["home"], anchor["away"], anchor["market"], anchor["side"]),
                (comp["matchnum"] or "", comp["home"], comp["away"], comp["market"], comp["side"]),
            ]))
            if pair_id in seen_pairs:
                continue
            seen_pairs.add(pair_id)
            p_combo = anchor["p_win"] * comp["p_win"]
            o_combo = anchor["odds"] * comp["odds"]
            ev_combo = p_combo * o_combo - 1.0
            if ev_combo < PLAN_MIN_PARLAY_EV or p_combo < PARLAY_MIN_PWIN:
                continue
            utility = p_combo + 0.40 * ev_combo
            is_comp_stabilizer = comp["market"] == "胜负" and comp["ev"] < PLAN_MIN_SINGLE_EV
            parlays.append((utility, [{**anchor, "companion": False}, {**comp, "companion": is_comp_stabilizer}]))
    parlays.sort(key=lambda item: item[0], reverse=True)

    plans = []
    used_keys = set()
    used_games = set()
    for utility, leg in singles:
        if len(plans) >= MAX_PLANS:
            break
        gid = _game_id(leg)
        if gid in used_games:
            continue
        tier = "首选" if not plans else "次选"
        plan = _format_plan(tier, "单关", [leg], utility, model_version)
        if plan["leg_key"] not in used_keys:
            plans.append(plan)
            used_keys.add(plan["leg_key"])
            used_games.add(gid)

    for utility, pair_legs in parlays:
        if len(plans) >= MAX_PLANS:
            break
        pair_gids = {_game_id(l) for l in pair_legs}
        if pair_gids & used_games:
            continue
        tier = "首选" if not plans else "次选"
        plan = _format_plan(tier, "2串1", pair_legs, utility, model_version)
        if plan["leg_key"] not in used_keys:
            plans.append(plan)
            used_keys.add(plan["leg_key"])
            used_games.update(pair_gids)

    closest = []
    if not plans:
        ranked = sorted(
            [l for l in safe_legs if l["market"] != "胜负" or l["ev"] > -0.05],
            key=lambda l: l["ev"],
            reverse=True,
        )[:2]
        for l in ranked:
            gap_note = (
                f"估算胜率 {l['p_win']*100:.1f}%、期望 {l['ev']*100:+.1f}%（未达 +{PLAN_MIN_SINGLE_EV*100:.1f}% 门槛）"
                if l["ev"] < PLAN_MIN_SINGLE_EV
                else f"未开单关且暂无满足正期望的 2串1 稳胆搭子"
            )
            closest.append({
                "matchnum": l["matchnum"], "matchup": l["matchup"],
                "selection": l["selection"], "odds": l["odds"],
                "p_win": l["p_win"], "ev": l["ev"], "note": gap_note,
            })
        return {
            "status": "empty_position",
            "as_of": now.isoformat(timespec="seconds"),
            "model_badge": model_badge,
            "model_version": model_version,
            "plans": [],
            "vetoed_games": vetoed,
            "empty_reason": "当前无高把握正期望方案，建议空仓观望（不强凑负期望票）。",
            "closest_watched": closest,
        }

    return {
        "status": "recommended",
        "as_of": now.isoformat(timespec="seconds"),
        "model_badge": model_badge,
        "model_version": model_version,
        "plans": plans,
        "vetoed_games": vetoed,
        "empty_reason": "",
        "closest_watched": closest,
    }


def record_ai_plans(conn, sale_date: str, slot: str, now: datetime) -> int:
    """在指定时段（open / late）仅持久化当日首选（tier='首选'）AI 高胜率推荐方案。"""
    rec = build_buyable_plans(conn, sale_date, now)
    added = 0
    for plan in rec.get("plans") or []:
        if plan.get("tier") != "首选":
            continue
        if store.save_ai_plan(conn, sale_date, slot, plan):
            added += 1
    return added


def summarize_ai_plans(plans: List[dict]) -> dict:
    """按 (sale_date, leg_key) 去重（同日 open/late 重复推荐仅计最早一条）后汇总统计。"""
    ordered = sorted(
        plans or [],
        key=lambda p: (injuries.parse_time(p.get("created_at")) or _EPOCH, p.get("id") or 0),
    )
    seen = set()
    deduped = []
    for p in ordered:
        key = (p.get("sale_date"), p.get("leg_key"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(p)
    return stats.summarize(deduped)


def settle_ai_plans(conn) -> int:
    """根据 games 完赛比分自动结算 ai_plans 表中所有待结算方案（含胜负/让分/大小分）。"""
    rows = conn.execute("SELECT * FROM ai_plans WHERE result IS NULL").fetchall()
    settled = 0
    for row in rows:
        try:
            legs = json.loads(row["legs_json"])
        except (TypeError, ValueError):
            continue
        if not legs:
            continue
        graded_legs = []
        pending = False
        for leg in legs:
            game = conn.execute(
                "SELECT home_score, away_score FROM games WHERE sale_date=? AND home=? AND away=?",
                (row["sale_date"], leg.get("home"), leg.get("away")),
            ).fetchone()
            if not game or game["home_score"] is None or game["away_score"] is None:
                pending = True
                break
            res, _leg_pnl = signals.grade(
                leg["market"], leg["side"], float(leg.get("line") or 0.0),
                int(game["home_score"]), int(game["away_score"]), float(leg["odds"]),
            )
            graded_legs.append({**leg, "result": res})
        if pending:
            continue
        result, pnl = signals.grade_ticket(graded_legs)
        if result is None:
            continue
        conn.execute(
            "UPDATE ai_plans SET result=?, pnl=?, settled_at=?, legs_json=? WHERE id=?",
            (result, pnl, store._now(), json.dumps(graded_legs, ensure_ascii=False), row["id"]),
        )
        settled += 1
    return settled
