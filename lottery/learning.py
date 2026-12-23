"""体彩 NBA 自学习画像、异常资金/卡盘识别与在线概率校准模块。

只使用标准库 + numpy + scikit-learn（零新增重依赖、无 pickle 反序列化）。
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
from sklearn.linear_model import LogisticRegression

from lottery import injuries, signals, store

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MAX_UTC = datetime(9999, 12, 31, tzinfo=timezone.utc)

# 经验贝叶斯收缩先验与虚拟样本权重
SHRINKAGE_K = 10.0
PRIOR_PACE = 99.0
PRIOR_THREE_RATE = 0.39
PRIOR_MARGIN_STD = 12.2
PRIOR_TOTAL_STD = 17.7
PRIOR_Q4_COLLAPSE = 0.08
PRIOR_CLOSE_SHAVE = 0.22
PRIOR_B2B_LOSS = 0.56
PRIOR_BLOWOUT_LOSS = 0.10

SPREAD_STD_BOUNDS = (9.5, 16.0)
TOTAL_STD_BOUNDS = (14.0, 22.5)

# ML 概率校准与晋级闸门
FEATURE_NAMES = (
    "base_logit",
    "is_total",
    "steam_align",
    "recent_injury_edge",
    "gtd_star_risk",
    "script_risk",
    "hours_to_close",
)
MIN_TRAIN_SAMPLES = 60
MIN_OOS_SAMPLES = 25
MIN_BRIER_GAIN = 0.0005
MIN_BASE_LOGIT_COEF = 0.2
HGB_MIN_SAMPLES = 300

CONFIRMED_INJURY_STATUSES = {"Out", "Suspension", "Doubtful"}
GTD_INJURY_STATUSES = {"Questionable", "Day-To-Day", "Game-Time Decision"}
RECENT_INJURY_HOURS = 48.0
LONG_TERM_INJURY_DAYS = 14.0

# 冷启动 NBA 核心球星影响力先验（单位：分差影响力）
STAR_PRIOR: Dict[str, float] = {
    # Tier-1 巨星 (3.5 ~ 4.5)
    "nikola jokic": 4.5, "shai gilgeous-alexander": 4.3, "giannis antetokounmpo": 4.3,
    "luka doncic": 4.2, "jayson tatum": 3.9, "anthony edwards": 3.7,
    "stephen curry": 3.8, "lebron james": 3.6, "anthony davis": 3.8,
    "kevin durant": 3.7, "joel embiid": 4.1, "victor wembanyama": 4.0,
    "jalen brunson": 3.5, "donovan mitchell": 3.5, "devin booker": 3.5,
    "ja morant": 3.4, "tyrese maxey": 3.3, "kawhi leonard": 3.6,
    "damian lillard": 3.4, "kyrie irving": 3.3, "jaylen brown": 3.3,
    "paolo banchero": 3.2, "cade cunningham": 3.3, "tyrese haliburton": 3.2,
    "domantas sabonis": 3.2, "karl-anthony towns": 3.3,
    # Tier-2 主力/全明星 (1.8 ~ 3.1)
    "de'aaron fox": 3.0, "bam adebayo": 2.9, "jimmy butler": 3.0,
    "trae young": 3.0, "zion williamson": 3.1, "alperen sengun": 2.9,
    "jalen williams": 2.8, "chet holmgren": 2.9, "evan mobley": 2.8,
    "darius garland": 2.6, "franz wagner": 2.9, "scottie barnes": 2.8,
    "lauri markkanen": 2.8, "jamal murray": 2.7, "james harden": 3.0,
    "lamelo ball": 2.9, "jaren jackson jr.": 2.7, "desmond bane": 2.5,
    "derrick white": 2.4, "kristaps porzingis": 2.6, "mikal bridges": 2.2,
    "og anunoby": 2.3, "josh hart": 2.0, "fred vanvleet": 2.3,
    "jalen green": 2.3, "amen thompson": 2.2, "zach lavine": 2.4,
    "demar derozan": 2.3, "nikola vucevic": 2.2, "pascal siakam": 2.7,
    "myles turner": 2.2, "jarrett allen": 2.3, "tyler herro": 2.5,
    "brandon ingram": 2.6, "dejounte murray": 2.4, "cj mccollum": 2.1,
    "paul george": 2.7, "bradley beal": 2.2, "julius randle": 2.6,
    "rudy gobert": 2.5, "naz reid": 1.9, "khris middleton": 2.1,
    "austin reaves": 2.2, "draymond green": 2.2, "ivica zubac": 2.1,
    "norman powell": 2.1, "aaron gordon": 2.0, "michael porter jr.": 2.1,
    "jalen johnson": 2.5, "cam thomas": 2.2, "anfernee simons": 2.1,
    "shaedon sharpe": 2.0, "deni avdija": 2.0, "jordan poole": 2.0,
    "coby white": 2.1, "josh giddey": 2.0, "stephon castle": 1.8,
    "jalen suggs": 2.1, "dyson daniels": 2.0, "rj barrett": 2.2,
    "immanuel quickley": 2.1, "brandon miller": 2.3, "miles bridges": 2.2,
    "cooper flagg": 2.6,
}


def _clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def eb_shrink(n: int, mean: Optional[float], prior: float, k: float = SHRINKAGE_K) -> float:
    if n <= 0 or mean is None or not math.isfinite(mean):
        return prior
    return (n * mean + k * prior) / (n + k)


def logit(p: float) -> float:
    p = _clip(p, 1e-5, 1.0 - 1e-5)
    return math.log(p / (1.0 - p))


def sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 35.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -35.0))
    return z / (1.0 + z)


def _parse_json(value, default):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def brier_score(y_true: List[int], probs: List[float]) -> float:
    if not y_true:
        return 0.25
    return sum((float(y) - float(p)) ** 2 for y, p in zip(y_true, probs)) / len(y_true)


def log_loss(y_true: List[int], probs: List[float]) -> float:
    if not y_true:
        return math.log(2.0)
    total = 0.0
    for y, p in zip(y_true, probs):
        pc = _clip(p, 1e-6, 1.0 - 1e-6)
        total += -(y * math.log(pc) + (1 - y) * math.log(1.0 - pc))
    return total / len(y_true)


def _prev_day_iso(sale_date: str) -> Optional[str]:
    try:
        dt = datetime.strptime(sale_date[:10], "%Y-%m-%d")
        return (dt - timedelta(days=1)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _rat_to_impact(rat: float) -> float:
    return round(_clip((rat - 18.0) * 0.13 + 1.0, 0.6, 4.5), 2)


def _tier_for_impact(impact: float) -> str:
    if impact >= 3.2:
        return "tier1"
    if impact >= 1.8:
        return "tier2"
    return "rotation"


def compute_team_profiles(conn, *, before_date: str = None, persist: bool = True) -> Dict[str, dict]:
    """从已完赛 games 统计并做经验贝叶斯收缩，输出 30 支球队的风格与演戏/卡盘画像。"""
    params = ()
    where = "WHERE home_score IS NOT NULL AND away_score IS NOT NULL"
    if before_date:
        where += " AND sale_date < ?"
        params = (before_date,)
    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM games {where} ORDER BY sale_date, matchnum", params)]

    seen_dates: Dict[str, set] = defaultdict(set)
    for g in conn.execute("SELECT sale_date, home, away FROM games"):
        if before_date and g["sale_date"] >= before_date:
            continue
        seen_dates[g["home"]].add(g["sale_date"])
        seen_dates[g["away"]].add(g["sale_date"])

    buckets = defaultdict(lambda: {
        "games": 0, "paces": [], "three_rates": [], "margin_res": [], "total_res": [],
        "q4_opp": 0, "q4_collapse": 0,
        "shave_opp": 0, "shave_hit": 0,
        "b2b_opp": 0, "b2b_loss": 0,
        "blowout_losses": 0,
    })

    for g in rows:
        sale_date = g["sale_date"]
        h_score, a_score = float(g["home_score"]), float(g["away_score"])
        margin_home = h_score - a_score
        total_pts = h_score + a_score
        close_line = g.get("close_ref_line")
        close_total = g.get("close_ref_total")
        box = _parse_json(g.get("box_stats"), {}) or {}
        h_q = _parse_json(g.get("home_quarters"), None)
        a_q = _parse_json(g.get("away_quarters"), None)
        prev_day = _prev_day_iso(sale_date)

        for side, opp_side, team, t_margin in (
            ("home", "away", g["home"], margin_home),
            ("away", "home", g["away"], -margin_home),
        ):
            b = buckets[team]
            b["games"] += 1
            if t_margin <= -18:
                b["blowout_losses"] += 1

            team_box = box.get(side) if isinstance(box, dict) else None
            if isinstance(team_box, dict):
                if team_box.get("poss") is not None:
                    b["paces"].append(float(team_box["poss"]))
                if team_box.get("three_rate") is not None:
                    b["three_rates"].append(float(team_box["three_rate"]))

            team_spread = None
            if close_line is not None:
                team_spread = float(close_line) if side == "home" else -float(close_line)
                ats_res = t_margin + team_spread
                b["margin_res"].append(ats_res)
                if team_spread <= -5.5:
                    b["shave_opp"] += 1
                    if t_margin > 0 and t_margin < abs(team_spread):
                        b["shave_hit"] += 1

            if close_total is not None:
                b["total_res"].append(total_pts - float(close_total))

            # 第四节崩盘/放水：前三节结束领先 >= 8，第四节净负 >= 10 且最终输盘/输球
            t_q = h_q if side == "home" else a_q
            o_q = a_q if side == "home" else h_q
            if isinstance(t_q, list) and isinstance(o_q, list) and len(t_q) >= 4 and len(o_q) >= 4:
                q3_lead = sum(t_q[:3]) - sum(o_q[:3])
                q4_diff = t_q[3] - o_q[3]
                if q3_lead >= 8:
                    b["q4_opp"] += 1
                    failed_cover = (t_margin + team_spread < 0) if team_spread is not None else (t_margin < 0)
                    if q4_diff <= -10 and failed_cover:
                        b["q4_collapse"] += 1

            if prev_day and prev_day in seen_dates.get(team, set()):
                b["b2b_opp"] += 1
                lost = (t_margin + team_spread < 0) if team_spread is not None else (t_margin < 0)
                if lost:
                    b["b2b_loss"] += 1

    profiles: Dict[str, dict] = {}
    all_teams = sorted(set(store.ALL_TEAMS) | set(buckets.keys()))
    for team in all_teams:
        b = buckets.get(team)
        if not b or b["games"] == 0:
            profile = {
                "team": team, "games_count": 0,
                "pace": PRIOR_PACE, "margin_std": PRIOR_MARGIN_STD, "total_std": PRIOR_TOTAL_STD,
                "three_rate": PRIOR_THREE_RATE, "ats_residual_mean": 0.0,
                "q4_collapse_rate": PRIOR_Q4_COLLAPSE, "close_shave_rate": PRIOR_CLOSE_SHAVE,
                "b2b_loss_rate": PRIOR_B2B_LOSS, "tanking_score": 0.34,
                "detail": {"q4_opp": 0, "q4_collapse": 0, "shave_opp": 0, "shave_hit": 0, "b2b_opp": 0},
            }
        else:
            pace = eb_shrink(len(b["paces"]), sum(b["paces"]) / len(b["paces"]) if b["paces"] else None, PRIOR_PACE)
            three_rate = eb_shrink(len(b["three_rates"]),
                                   sum(b["three_rates"]) / len(b["three_rates"]) if b["three_rates"] else None,
                                   PRIOR_THREE_RATE)
            m_std_raw = float(np.std(b["margin_res"], ddof=1)) if len(b["margin_res"]) >= 2 else None
            t_std_raw = float(np.std(b["total_res"], ddof=1)) if len(b["total_res"]) >= 2 else None
            margin_std = _clip(eb_shrink(len(b["margin_res"]), m_std_raw, PRIOR_MARGIN_STD), *SPREAD_STD_BOUNDS)
            total_std = _clip(eb_shrink(len(b["total_res"]), t_std_raw, PRIOR_TOTAL_STD), *TOTAL_STD_BOUNDS)
            ats_mean = eb_shrink(len(b["margin_res"]),
                                 sum(b["margin_res"]) / len(b["margin_res"]) if b["margin_res"] else None, 0.0)
            q4_rate = eb_shrink(b["q4_opp"], b["q4_collapse"] / b["q4_opp"] if b["q4_opp"] else None, PRIOR_Q4_COLLAPSE)
            shave_rate = eb_shrink(b["shave_opp"], b["shave_hit"] / b["shave_opp"] if b["shave_opp"] else None,
                                   PRIOR_CLOSE_SHAVE)
            b2b_rate = eb_shrink(b["b2b_opp"], b["b2b_loss"] / b["b2b_opp"] if b["b2b_opp"] else None, PRIOR_B2B_LOSS)
            blowout_rate = eb_shrink(b["games"], b["blowout_losses"] / b["games"], PRIOR_BLOWOUT_LOSS)
            tanking = _clip(
                0.45 * min(1.0, q4_rate / 0.35)
                + 0.35 * min(1.0, shave_rate / 0.45)
                + 0.20 * min(1.0, blowout_rate / 0.30),
                0.0, 1.0,
            )
            profile = {
                "team": team, "games_count": b["games"],
                "pace": round(pace, 2), "margin_std": round(margin_std, 3), "total_std": round(total_std, 3),
                "three_rate": round(three_rate, 4), "ats_residual_mean": round(ats_mean, 3),
                "q4_collapse_rate": round(q4_rate, 4), "close_shave_rate": round(shave_rate, 4),
                "b2b_loss_rate": round(b2b_rate, 4), "tanking_score": round(tanking, 4),
                "detail": {
                    "q4_opp": b["q4_opp"], "q4_collapse": b["q4_collapse"],
                    "shave_opp": b["shave_opp"], "shave_hit": b["shave_hit"],
                    "b2b_opp": b["b2b_opp"], "blowout_losses": b["blowout_losses"],
                },
            }
        profiles[team] = profile
        if persist:
            store.upsert_team_profile(conn, profile)
    return profiles


def compute_player_profiles(conn, *, before_date: Optional[str] = None,
                            persist: bool = True) -> Dict[Tuple[str, str], dict]:
    """根据 games.leaders_json 中的领军表现与 RAT 评分，结合冷启动先验更新球员影响力。"""
    params = ()
    where = "WHERE leaders_json IS NOT NULL"
    if before_date:
        where += " AND sale_date < ?"
        params = (before_date,)
    stats_map: Dict[Tuple[str, str], dict] = defaultdict(lambda: {"appearances": 0, "rats": []})
    for row in conn.execute(f"SELECT home, away, leaders_json FROM games {where}", params):
        leaders = _parse_json(row["leaders_json"], {}) or {}
        if not isinstance(leaders, dict):
            continue
        for side, team in (("home", row["home"]), ("away", row["away"])):
            side_data = leaders.get(side)
            if not isinstance(side_data, dict):
                continue
            seen_in_game = set()
            for cat, entries in side_data.items():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    player = (entry.get("player") or "").strip()
                    if not player:
                        continue
                    key = (team, player)
                    if key not in seen_in_game:
                        stats_map[key]["appearances"] += 1
                        seen_in_game.add(key)
                    val = entry.get("value")
                    if cat == "rating" and val is not None:
                        try:
                            stats_map[key]["rats"].append(float(val))
                        except (TypeError, ValueError):
                            pass

    profiles: Dict[Tuple[str, str], dict] = {}
    for (team, player), item in stats_map.items():
        appearances = item["appearances"]
        rats = item["rats"]
        avg_rat = (sum(rats) / len(rats)) if rats else None
        prior = STAR_PRIOR.get(player.lower())
        obs_impact = _rat_to_impact(avg_rat) if avg_rat is not None else (1.5 if appearances >= 3 else 0.8)
        if prior is not None:
            impact = eb_shrink(len(rats) if rats else max(0, appearances - 2), obs_impact, prior, k=8.0)
        else:
            impact = eb_shrink(appearances, obs_impact, 0.8, k=10.0)
        impact = round(_clip(impact, 0.4, 4.5), 2)
        profile = {
            "team": team, "player": player, "appearances": appearances,
            "avg_rat": round(avg_rat, 2) if avg_rat is not None else None,
            "impact_points": impact, "tier": _tier_for_impact(impact),
        }
        profiles[(team, player)] = profile
        if persist:
            store.upsert_player_profile(conn, profile)
    return profiles


def player_impact(player_name: str, team: str = None,
                  player_profiles: Optional[Dict[Tuple[str, str], dict]] = None) -> float:
    """获取球员影响分值：DB 自学习画像优先 -> 冷启动球星先验 -> 替补默认 0.4。"""
    clean = (player_name or "").strip()
    if not clean:
        return 0.4
    if player_profiles and team and (team, clean) in player_profiles:
        val = player_profiles[(team, clean)].get("impact_points")
        if val is not None:
            return _clip(float(val), 0.4, 4.5)
    prior = STAR_PRIOR.get(clean.lower())
    if prior is not None:
        return prior
    return 0.4


def _diminished_sum(values: List[float], cap: float = 7.5) -> float:
    if not values:
        return 0.0
    total = 0.0
    for idx, val in enumerate(sorted(values, reverse=True)):
        weight = max(0.45, 1.0 - 0.15 * idx)
        total += val * weight
    return min(cap, total)


def compute_injury_features(injury_detail: Optional[dict], home: str, away: str,
                            side: str, market: str, reference_time: Optional[datetime],
                            player_profiles: Optional[Dict[Tuple[str, str], dict]] = None) -> dict:
    """计算伤停净优势、出战成疑核心风险及是否存在近期核心伤停。"""
    if not isinstance(injury_detail, dict):
        return {
            "confirmed_injury_edge": 0.0,
            "gtd_star_risk": 0.0,
            "has_recent_core_injury": False,
            "recent_core_players": [],
        }

    ref_time = reference_time
    team_recent_out = {"home": [], "away": []}
    team_gtd = {"home": [], "away": []}
    recent_core_players = []

    for team_side, team_key in (("home", home), ("away", away)):
        rows = injury_detail.get(team_side) or []
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            player = entry.get("player") or ""
            status = entry.get("status") or ""
            impact = player_impact(player, team_key, player_profiles)
            updated = injuries.parse_time(entry.get("updated"))
            is_recent = False
            is_long_term = False
            if ref_time is not None and updated is not None:
                age_hours = (ref_time - updated).total_seconds() / 3600.0
                if -2.0 <= age_hours <= RECENT_INJURY_HOURS:
                    is_recent = True
                elif age_hours > LONG_TERM_INJURY_DAYS * 24.0:
                    is_long_term = True
            elif updated is None and status in CONFIRMED_INJURY_STATUSES:
                # 缺失更新时间时保守对待，不把未知时间老伤号当成错价确认优势
                is_recent = False

            if status in CONFIRMED_INJURY_STATUSES and is_recent and not is_long_term:
                team_recent_out[team_side].append(impact)
                if impact >= 1.8:
                    recent_core_players.append(f"{player}({impact:.1f})")
            elif status in GTD_INJURY_STATUSES and impact >= 2.0:
                team_gtd[team_side].append(impact)

    home_out = _diminished_sum(team_recent_out["home"])
    away_out = _diminished_sum(team_recent_out["away"])
    home_gtd = min(5.0, sum(team_gtd["home"]))
    away_gtd = min(5.0, sum(team_gtd["away"]))

    if market == "大小分":
        confirmed_edge = 0.0
        gtd_risk = round(min(5.0, 0.5 * max(home_gtd, away_gtd)), 3)
    elif side == "主":
        confirmed_edge = round(_clip(away_out - home_out, -5.0, 5.0), 3)
        gtd_risk = round(home_gtd, 3)
    elif side == "客":
        confirmed_edge = round(_clip(home_out - away_out, -5.0, 5.0), 3)
        gtd_risk = round(away_gtd, 3)
    else:
        confirmed_edge = 0.0
        gtd_risk = 0.0

    return {
        "confirmed_injury_edge": confirmed_edge,
        "gtd_star_risk": gtd_risk,
        "has_recent_core_injury": bool(recent_core_players),
        "recent_core_players": recent_core_players,
    }


def style_game_sigma(market: str, home_profile: Optional[dict],
                     away_profile: Optional[dict]) -> Tuple[float, str]:
    """根据主客队收缩后的风格画像计算本场残差波动率 sigma_game 与简评。"""
    hp = home_profile or {}
    ap = away_profile or {}
    pace = 0.5 * (float(hp.get("pace") or PRIOR_PACE) + float(ap.get("pace") or PRIOR_PACE))
    three_rate = 0.5 * (float(hp.get("three_rate") or PRIOR_THREE_RATE) + float(ap.get("three_rate") or PRIOR_THREE_RATE))
    pace_ratio = pace / PRIOR_PACE
    three_ratio = three_rate / PRIOR_THREE_RATE
    tilt = 1.0 + 0.15 * (pace_ratio - 1.0) + 0.20 * (three_ratio - 1.0)

    if market == "大小分":
        base = 0.5 * (float(hp.get("total_std") or PRIOR_TOTAL_STD) + float(ap.get("total_std") or PRIOR_TOTAL_STD))
        sigma = _clip(base * tilt, *TOTAL_STD_BOUNDS)
    else:
        base = 0.5 * (float(hp.get("margin_std") or PRIOR_MARGIN_STD) + float(ap.get("margin_std") or PRIOR_MARGIN_STD))
        sigma = _clip(base * tilt, *SPREAD_STD_BOUNDS)

    if pace < 96.5 and three_rate < 0.37:
        note = "慢节奏低三分防守局（分差收敛，优势放大）"
    elif pace > 101.5 or three_rate > 0.42:
        note = "快节奏高三分对轰局（波动偏大，胜率折减）"
    else:
        note = "节奏与波动接近联盟均值"
    return round(sigma, 3), note


def style_adjusted_prob(edge: float, market: str, home_profile: Optional[dict],
                        away_profile: Optional[dict]) -> Tuple[float, float, str]:
    """风格波动率校准后的胜率：(p_style, d_eff, style_note)。"""
    sigma_0 = PRIOR_TOTAL_STD if market == "大小分" else PRIOR_MARGIN_STD
    sigma_game, note = style_game_sigma(market, home_profile, away_profile)
    d_eff = float(edge) * (sigma_0 / sigma_game)
    prob_market = "大小分" if market == "大小分" else "让分"
    return signals.win_probability(d_eff, prob_market), round(d_eff, 3), note


def _whipsaw_stats(snapshots: List[dict], market: str) -> Tuple[int, float]:
    """统计快照时间线中国际盘方向反转次数与累计振幅。"""
    key = "ref_total" if market == "大小分" else "ref_line"
    ordered = sorted(snapshots or [], key=lambda s: injuries.parse_time(s.get("captured_at")) or _EPOCH)
    vals = [float(s[key]) for s in ordered if s.get(key) is not None]
    if len(vals) < 3:
        return 0, 0.0
    diffs = [b - a for a, b in zip(vals, vals[1:]) if abs(b - a) >= 0.49]
    if not diffs:
        return 0, 0.0
    reversals = 0
    for d1, d2 in zip(diffs, diffs[1:]):
        if (d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0):
            reversals += 1
    swing = sum(abs(d) for d in diffs)
    return reversals, round(swing, 2)


def detect_market_anomaly(market: str, side: str, edge: float,
                          jc_line: Optional[float], ref_line: Optional[float],
                          snapshots: List[dict],
                          *, ref_open_line: Optional[float] = None,
                          ref_open_total: Optional[float] = None,
                          ref_ml_home_prob: Optional[float] = None,
                          backed_tanking: float = 0.34,
                          backed_b2b: bool = False,
                          injury_features: Optional[dict] = None) -> dict:
    """赛前盘口异动与疑似妖赛/卡盘检测器。"""
    inj = injury_features or {}
    has_core_inj = bool(inj.get("has_recent_core_injury"))
    gtd_risk = float(inj.get("gtd_star_risk") or 0.0)

    ordered = sorted(snapshots or [], key=lambda s: injuries.parse_time(s.get("captured_at")) or _EPOCH)
    line_key = "ref_total" if market == "大小分" else "ref_line"
    open_val = ref_open_total if market == "大小分" else ref_open_line
    if open_val is None:
        for s in ordered:
            if s.get(line_key) is not None:
                open_val = float(s[line_key])
                break
    latest_val = float(ref_line) if ref_line is not None else None
    if latest_val is None:
        for s in reversed(ordered):
            if s.get(line_key) is not None:
                latest_val = float(s[line_key])
                break

    intl_move = (latest_val - open_val) if (open_val is not None and latest_val is not None) else 0.0
    if market == "大小分":
        steam_align = intl_move if side == "大" else -intl_move
    elif market in ("让分", "胜负"):
        if open_val is not None and latest_val is not None:
            steam_align = (-intl_move) if side == "主" else intl_move
        else:
            ml_vals = [float(s["ref_ml_home_prob"]) for s in ordered if s.get("ref_ml_home_prob") is not None]
            if len(ml_vals) >= 2:
                delta_p = ml_vals[-1] - ml_vals[0]
                steam_align = (delta_p * 15.0) if side == "主" else (-delta_p * 15.0)
            else:
                steam_align = 0.0
    else:
        steam_align = 0.0
    steam_align = round(_clip(steam_align, -4.0, 4.0), 3)

    threshold = 2.5 if market == "大小分" else 1.5
    steam_with_edge = steam_align >= threshold
    against_steam = steam_align <= -threshold

    reversals, total_swing = _whipsaw_stats(ordered, market)
    whipsaw = reversals >= 2 and total_swing >= 3.5

    veto_reasons = []
    # (a) 无伤病解释极端偏离
    gap_limit = 8.0 if market == "大小分" else 6.5
    if abs(float(edge or 0.0)) > gap_limit and not has_core_inj:
        veto_reasons.append(f"竞彩与国际盘偏离达 {abs(float(edge)):.1f} 分且无近期核心伤停可解释")
    # (b) 国际盘剧烈来回抽风
    if whipsaw:
        veto_reasons.append(f"国际盘口反转 {reversals} 次、累计振幅 {total_swing:.1f} 分（疑似抽风）")
    # (c) 高危卡盘/放水组合：深盘热门 + 高 tanking_score + (背靠背 或 核心 GTD)
    backing_heavy_fav = False
    if market == "让分" and jc_line is not None:
        backing_heavy_fav = (side == "主" and float(jc_line) <= -7.5) or (side == "客" and float(jc_line) >= 7.5)
    elif market == "胜负":
        check_line = jc_line if jc_line is not None else ref_line
        if check_line is not None:
            backing_heavy_fav = (side == "主" and float(check_line) <= -7.5) or (side == "客" and float(check_line) >= 7.5)
    if backing_heavy_fav and backed_tanking >= 0.65 and (backed_b2b or gtd_risk >= 2.5):
        extra = "背靠背作战" if backed_b2b else f"核心出战成疑({gtd_risk:.1f})"
        veto_reasons.append(f"深盘热门命中卡盘高危（放水评分 {backed_tanking:.2f}）且{extra}")

    script_risk = _clip(
        0.55 * backed_tanking
        + (0.25 if backed_b2b else 0.0)
        + (0.20 if backing_heavy_fav else 0.0)
        + (0.15 if whipsaw else 0.0),
        0.0, 1.0,
    )

    return {
        "intl_move": round(intl_move, 2),
        "steam_align": steam_align,
        "steam_with_edge": steam_with_edge,
        "against_steam": against_steam,
        "whipsaw": whipsaw,
        "reversals": reversals,
        "total_swing": total_swing,
        "backing_heavy_fav": backing_heavy_fav,
        "script_risk": round(script_risk, 4),
        "suspicious_veto": bool(veto_reasons),
        "veto_reasons": veto_reasons,
    }


def build_feature_vector(base_prob: float, market: str, steam_align: float,
                         recent_injury_edge: float, gtd_star_risk: float,
                         script_risk: float, hours_to_close: float) -> List[float]:
    return [
        logit(base_prob),
        1.0 if market == "大小分" else 0.0,
        _clip(steam_align, -4.0, 4.0),
        _clip(recent_injury_edge, -5.0, 5.0),
        _clip(gtd_star_risk, 0.0, 5.0),
        _clip(script_risk, 0.0, 1.0),
        _clip(hours_to_close, 0.0, 12.0),
    ]


def _hours_to_close(created_at: Optional[str], buy_end: Optional[str]) -> float:
    t0 = injuries.parse_time(created_at)
    t1 = injuries.parse_time(buy_end)
    if not t0 or not t1:
        return 4.0
    return _clip((t1 - t0).total_seconds() / 3600.0, 0.0, 12.0)


def build_training_samples(conn) -> List[dict]:
    """从已结算 picks 构造严格因果、按 (sale_date, home, away, market) 去重的训练样本。"""
    rows = [dict(r) for r in conn.execute(
        """SELECT p.*, g.buy_end, g.tip_at FROM picks p
           LEFT JOIN games g ON g.sale_date=p.sale_date AND g.home=p.home AND g.away=p.away
           WHERE p.result IN ('赢', '输') AND p.strategy IN ('all_games', 'sharp')
           ORDER BY p.sale_date, CASE p.strategy WHEN 'all_games' THEN 0 ELSE 1 END, p.id""")]
    dedup = {}
    for r in rows:
        key = (r["sale_date"], r["home"], r["away"], r["market"])
        if key not in dedup:
            dedup[key] = r
    ordered_rows = sorted(dedup.values(), key=lambda r: (r["sale_date"], r["id"]))

    # 预加载快照与赛程日期以零泄漏构建因果特征
    snaps_by_game: Dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
    for s in conn.execute("SELECT * FROM snapshots ORDER BY captured_at"):
        snaps_by_game[(s["sale_date"], s["home"], s["away"])].append(dict(s))

    team_dates: Dict[str, set] = defaultdict(set)
    for g in conn.execute("SELECT sale_date, home, away FROM games"):
        team_dates[g["home"]].add(g["sale_date"])
        team_dates[g["away"]].add(g["sale_date"])

    profile_cache: Dict[str, Dict[str, dict]] = {}
    player_profile_cache: Dict[str, Dict[Tuple[str, str], dict]] = {}

    samples = []
    for r in ordered_rows:
        p_base = r.get("p_win")
        edge = r.get("edge")
        if p_base is None or not (0.01 < float(p_base) < 0.99):
            continue
        sale_date = r["sale_date"]
        if sale_date not in profile_cache:
            profile_cache[sale_date] = compute_team_profiles(conn, before_date=sale_date, persist=False)
        if sale_date not in player_profile_cache:
            player_profile_cache[sale_date] = compute_player_profiles(conn, before_date=sale_date, persist=False)
        t_profiles = profile_cache[sale_date]
        player_profiles = player_profile_cache[sale_date]
        hp = t_profiles.get(r["home"])
        ap = t_profiles.get(r["away"])

        if edge is not None:
            p_style, _deff, _note = style_adjusted_prob(float(edge), r["market"], hp, ap)
        else:
            p_style = float(p_base)

        created = injuries.parse_time(r.get("created_at"))
        all_snaps = snaps_by_game.get((sale_date, r["home"], r["away"]), [])
        causal_snaps = [s for s in all_snaps
                        if not created or (injuries.parse_time(s.get("captured_at")) or _MAX_UTC) <= created]

        inj_detail = _parse_json(r.get("injury_detail"), None)
        inj_feats = compute_injury_features(
            inj_detail, r["home"], r["away"], r["side"], r["market"], created, player_profiles)

        backed_team = r["home"] if r["side"] == "主" else (r["away"] if r["side"] == "客" else None)
        backed_tanking = float((t_profiles.get(backed_team) or {}).get("tanking_score") or 0.34) if backed_team else 0.34
        prev_day = _prev_day_iso(sale_date)
        backed_b2b = bool(backed_team and prev_day and prev_day in team_dates.get(backed_team, set()))

        open_line = next((s.get("ref_open_line") for s in causal_snaps if s.get("ref_open_line") is not None), None)
        open_total = next((s.get("ref_open_total") for s in causal_snaps if s.get("ref_open_total") is not None), None)
        anomaly = detect_market_anomaly(
            r["market"], r["side"], float(edge or 0.0), r.get("line"), r.get("ref_line"),
            causal_snaps, ref_open_line=open_line, ref_open_total=open_total,
            backed_tanking=backed_tanking, backed_b2b=backed_b2b, injury_features=inj_feats,
        )
        htc = _hours_to_close(r.get("created_at"), r.get("buy_end"))
        vec = build_feature_vector(
            p_style, r["market"], anomaly["steam_align"],
            inj_feats["confirmed_injury_edge"], inj_feats["gtd_star_risk"],
            anomaly["script_risk"], htc,
        )
        samples.append({
            "sale_date": sale_date,
            "y": 1 if r["result"] == "赢" else 0,
            "p_baseline": float(p_base),
            "p_style": float(p_style),
            "x": vec,
        })
    return samples


def _fit_logistic(X: np.ndarray, y: np.ndarray):
    means = X[:, 1:].mean(axis=0)
    stds = X[:, 1:].std(axis=0)
    stds = np.where(stds < 1e-6, 1.0, stds)
    Xs = np.column_stack([X[:, 0], (X[:, 1:] - means) / stds])
    clf = LogisticRegression(C=0.25, max_iter=500)
    clf.fit(Xs, y)
    return clf, means, stds


def _predict_logistic(clf, means: np.ndarray, stds: np.ndarray, X: np.ndarray) -> np.ndarray:
    Xs = np.column_stack([X[:, 0], (X[:, 1:] - means) / stds])
    return clf.predict_proba(Xs)[:, 1]


def predict_from_weights(features: List[float], weights: dict) -> Optional[float]:
    """用存储在 ml_models.weights_json 中的线性权重安全推理（零 pickle）。"""
    coef = weights.get("coef")
    intercept = weights.get("intercept")
    means = weights.get("scaler_mean")
    stds = weights.get("scaler_scale")
    if not coef or intercept is None or len(coef) != len(features):
        return None
    if means and stds and len(means) == len(features) - 1 and len(stds) == len(features) - 1:
        x_scaled = [features[0]] + [
            (features[i + 1] - means[i]) / (stds[i] if abs(stds[i]) >= 1e-6 else 1.0)
            for i in range(len(means))
        ]
    else:
        x_scaled = features
    z = float(intercept) + sum(float(w) * float(x) for w, x in zip(coef, x_scaled))
    return round(_clip(sigmoid(z), 0.02, 0.98), 4)


def train_and_evaluate_model(conn, *, persist: bool = True) -> dict:
    """按 sale_date 时间顺序 Walk-Forward 验证并执行 Champion/Challenger 晋级闸门。"""
    samples = build_training_samples(conn)
    n = len(samples)
    if n < MIN_TRAIN_SAMPLES:
        result = {
            "model_kind": "logistic_calibrator",
            "sample_size": n,
            "oos_samples": 0,
            "brier_model": None,
            "brier_baseline": None,
            "logloss_model": None,
            "logloss_baseline": None,
            "promoted": False,
            "reason": f"样本不足（当前 {n}/{MIN_TRAIN_SAMPLES}）",
            "weights": {},
            "metrics": {"oos_samples": 0, "min_required": MIN_TRAIN_SAMPLES, "reason": "insufficient_samples"},
        }
        if persist:
            store.add_ml_model(conn, result)
        return result

    init_end = max(40, n // 2)
    unique_dates = sorted({s["sale_date"] for s in samples[init_end:]})
    oos_y: List[int] = []
    oos_base: List[float] = []
    oos_pred: List[float] = []
    oos_hgb_pred: List[float] = []
    eval_hgb = n >= HGB_MIN_SAMPLES

    hgb_cls = None
    if eval_hgb:
        try:
            from sklearn.ensemble import HistGradientBoostingClassifier
            hgb_cls = HistGradientBoostingClassifier
        except Exception:  # noqa: BLE001
            eval_hgb = False

    for day in unique_dates:
        train = [s for s in samples if s["sale_date"] < day]
        test = [s for s in samples if s["sale_date"] == day]
        if len(train) < 30 or not test:
            continue
        X_tr = np.array([s["x"] for s in train], dtype=float)
        y_tr = np.array([s["y"] for s in train], dtype=int)
        if len(set(y_tr.tolist())) < 2:
            continue
        X_te = np.array([s["x"] for s in test], dtype=float)
        clf, means, stds = _fit_logistic(X_tr, y_tr)
        preds = _predict_logistic(clf, means, stds, X_te)
        oos_y.extend(s["y"] for s in test)
        oos_base.extend(s["p_baseline"] for s in test)
        oos_pred.extend(float(p) for p in preds)
        if eval_hgb and hgb_cls is not None:
            hgb = hgb_cls(
                max_depth=2, min_samples_leaf=25, l2_regularization=2.0,
                monotonic_cst=[1, 0, 1, 1, -1, -1, 0], random_state=42,
            )
            hgb.fit(X_tr, y_tr)
            oos_hgb_pred.extend(float(p) for p in hgb.predict_proba(X_te)[:, 1])

    oos_n = len(oos_y)
    if oos_n < MIN_OOS_SAMPLES:
        result = {
            "model_kind": "logistic_calibrator",
            "sample_size": n,
            "oos_samples": oos_n,
            "brier_model": None,
            "brier_baseline": None,
            "logloss_model": None,
            "logloss_baseline": None,
            "promoted": False,
            "reason": f"样本外验证数不足（当前 {oos_n}/{MIN_OOS_SAMPLES}）",
            "weights": {},
            "metrics": {"oos_samples": oos_n, "min_oos_required": MIN_OOS_SAMPLES, "reason": "insufficient_oos"},
        }
        if persist:
            store.add_ml_model(conn, result)
        return result

    b_model = brier_score(oos_y, oos_pred)
    b_base = brier_score(oos_y, oos_base)
    l_model = log_loss(oos_y, oos_pred)
    l_base = log_loss(oos_y, oos_base)

    # 全量重拟合并检查单调约束
    X_all = np.array([s["x"] for s in samples], dtype=float)
    y_all = np.array([s["y"] for s in samples], dtype=int)
    base_coef = 0.0
    weights = {}
    if len(set(y_all.tolist())) >= 2:
        clf_all, means_all, stds_all = _fit_logistic(X_all, y_all)
        base_coef = float(clf_all.coef_[0][0])
        weights = {
            "feature_names": list(FEATURE_NAMES),
            "coef": [round(float(c), 6) for c in clf_all.coef_[0]],
            "intercept": round(float(clf_all.intercept_[0]), 6),
            "scaler_mean": [round(float(m), 6) for m in means_all],
            "scaler_scale": [round(float(s), 6) for s in stds_all],
        }

    brier_gain = b_base - b_model
    promoted = (
        base_coef > MIN_BASE_LOGIT_COEF
        and b_model < b_base - MIN_BRIER_GAIN
        and l_model < l_base
    )
    if base_coef <= MIN_BASE_LOGIT_COEF:
        reason = f"base_logit 权重退化（{base_coef:.3f} <= {MIN_BASE_LOGIT_COEF}），拒绝晋级"
    elif promoted:
        reason = f"通过 Walk-Forward 晋级闸门（Brier 改善 {brier_gain:.4f}）"
    else:
        reason = f"未优于基线（Brier 差值 {brier_gain:+.4f}，LogLoss 差值 {l_base - l_model:+.4f}）"

    metrics = {
        "oos_samples": oos_n,
        "brier_gain": round(brier_gain, 6),
        "logloss_gain": round(l_base - l_model, 6),
        "base_logit_coef": round(base_coef, 4),
        "reason": reason,
    }
    if oos_hgb_pred and len(oos_hgb_pred) == oos_n:
        metrics["hgb_challenger"] = {
            "brier": round(brier_score(oos_y, oos_hgb_pred), 6),
            "logloss": round(log_loss(oos_y, oos_hgb_pred), 6),
        }

    result = {
        "model_kind": "logistic_calibrator",
        "sample_size": n,
        "oos_samples": oos_n,
        "brier_model": round(b_model, 6),
        "brier_baseline": round(b_base, 6),
        "logloss_model": round(l_model, 6),
        "logloss_baseline": round(l_base, 6),
        "promoted": promoted,
        "reason": reason,
        "weights": weights,
        "metrics": metrics,
    }
    if persist:
        store.add_ml_model(conn, result)
    return result


def refresh_profiles_and_model(conn) -> dict:
    """刷新球队画像、球员影响力画像并执行一次 ML Walk-Forward 训练与晋级评估。"""
    team_profiles = compute_team_profiles(conn, persist=True)
    player_profiles = compute_player_profiles(conn, persist=True)
    model = train_and_evaluate_model(conn, persist=True)
    high_tanking = sorted(
        [
            {"team": p["team"], "tanking_score": p["tanking_score"],
             "q4_collapse_rate": p["q4_collapse_rate"], "close_shave_rate": p["close_shave_rate"],
             "games_count": p["games_count"]}
            for p in team_profiles.values()
            if p["games_count"] > 0
        ],
        key=lambda x: x["tanking_score"],
        reverse=True,
    )[:5]
    return {
        "team_profiles_count": len(team_profiles),
        "player_profiles_count": len(player_profiles),
        "model": {
            "model_kind": model["model_kind"],
            "sample_size": model["sample_size"],
            "oos_samples": model["oos_samples"],
            "brier_model": model["brier_model"],
            "brier_baseline": model["brier_baseline"],
            "logloss_model": model["logloss_model"],
            "logloss_baseline": model["logloss_baseline"],
            "promoted": model["promoted"],
            "reason": model["reason"],
        },
        "high_tanking_teams": high_tanking,
    }


def ml_learning_status(conn) -> dict:
    """供 API 展示的只读脱敏自学习状态摘要。"""
    t_profiles = store.get_team_profiles(conn)
    p_profiles = store.get_player_profiles(conn)
    latest = store.get_latest_ml_model(conn, promoted_only=False)
    promoted = store.get_latest_ml_model(conn, promoted_only=True)
    active = promoted if promoted else None
    high_tanking = sorted(
        [
            {"team": p["team"], "tanking_score": p.get("tanking_score"),
             "q4_collapse_rate": p.get("q4_collapse_rate"),
             "close_shave_rate": p.get("close_shave_rate"),
             "games_count": p.get("games_count") or 0}
            for p in t_profiles.values()
            if (p.get("games_count") or 0) > 0 and (p.get("tanking_score") or 0) >= 0.55
        ],
        key=lambda x: x["tanking_score"] or 0,
        reverse=True,
    )[:5]
    source_model = active or latest
    metrics = (source_model or {}).get("metrics") or {}
    return {
        "active_mode": "ml_calibrated" if active else "style_rule_baseline",
        "promoted": bool(active),
        "sample_size": (latest or {}).get("sample_size") or 0,
        "oos_samples": ((latest or {}).get("metrics") or {}).get("oos_samples") or 0,
        "brier_model": (source_model or {}).get("brier_model"),
        "brier_baseline": (source_model or {}).get("brier_baseline"),
        "logloss_model": (source_model or {}).get("logloss_model"),
        "logloss_baseline": (source_model or {}).get("logloss_baseline"),
        "last_trained_at": (latest or {}).get("trained_at"),
        "reason": metrics.get("reason") or "",
        "team_profiles_count": len(t_profiles),
        "player_profiles_count": len(p_profiles),
        "high_tanking_teams": high_tanking,
    }
