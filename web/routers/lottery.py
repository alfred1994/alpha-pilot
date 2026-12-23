"""体彩 NBA 纸面验证的只读接口。

注单在出单时即公开（选边、赔率、偏离、估算胜率与期望值），赛后补结果与收盘价差；
场次页同样在开赛前展示偏离与期望值。
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from lottery import injuries, learning, recommend, signals, stats, store
from lottery.sources import now_beijing
from lottery.teams import KEY2CN
from web.api_errors import unavailable

router = APIRouter()
DISCLAIMER = "纸面预测记录，不构成投注建议；不代购、不下单。理性购彩，未满 18 周岁禁止购彩。"
RUN_DETAIL_KEYS = ("date", "games", "with_ref", "open_games", "new_picks", "picks_today",
                   "new_full_card", "full_card_today", "games_updated", "close_lines", "settled",
                   "tracked", "jc_errors", "new_late_picks", "injuries_available", "injury_teams_changed")
SUMMARY_STRATEGIES = ("sharp", "sharp_late", "all_games", "model_legacy")
LIVE_STRATEGIES = ("sharp", "sharp_late", "all_games")
SNAPSHOT_LABELS = {"picks": "出单", "track": "竞彩跟踪", "capture": "国际线"}
TIMELINE_FIELDS = ("jc_line", "jc_sp_home", "jc_sp_away", "jc_total", "jc_sp_over", "jc_sp_under", "ref_line", "ref_total")
JC_FIELDS = TIMELINE_FIELDS[:6]
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@contextmanager
def _open():
    from lottery.store import LOTTERY_DB
    path = Path(LOTTERY_DB).resolve()
    if not path.is_file():
        yield None
        return
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def _started(tip_at: Optional[str], now: datetime) -> bool:
    try:
        return bool(tip_at) and datetime.fromisoformat(tip_at) <= now
    except ValueError:
        return False


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _time(value) -> datetime:
    return injuries.parse_time(value) or _EPOCH


def _injury_rows(items) -> list:
    return [{"player": i["player"], "status": injuries.status_cn(i["status"]), "type": i.get("type"),
             "uncertain": i["status"] not in injuries.CERTAIN_STATUSES} for i in items or []]


def _tags(value: Optional[str]):
    return None if value is None else [t for t in value.split(",") if t]


def _pick_view(row: dict) -> dict:
    home_cn = row.get("home_cn") or KEY2CN.get(row["home"], row["home"])
    away_cn = row.get("away_cn") or KEY2CN.get(row["away"], row["away"])
    return {
        "id": row["id"], "sale_date": row["sale_date"], "matchnum": row.get("matchnum"),
        "matchup": f"{away_cn} @ {home_cn}", "strategy": row["strategy"],
        "strategy_label": stats.STRATEGY_LABELS.get(row["strategy"], row["strategy"]),
        "market": row["market"], "side": row.get("side"), "line": row.get("line"),
        "selection": signals.describe(row["market"], row["side"], row["line"], home_cn, away_cn),
        "shop_option": signals.shop_play(row["market"], row.get("side")),
        "odds": row["odds"], "ref_line": row.get("ref_line"), "edge": row.get("edge"),
        "p_win": row.get("p_win"), "ev": row.get("ev"),
        "single_open": None if row.get("single_open") is None else bool(row["single_open"]),
        "created_at": row.get("created_at"), "result": row.get("result"), "pnl": row.get("pnl"),
        "score": (f"{row['away_score']}-{row['home_score']}" if row.get("home_score") is not None else None),
        "close_ref": row.get("close_ref"), "clv": row.get("clv"), "source": row.get("source"),
        "injury_tags": _tags(row.get("injury_tags")),
    }


def _all_picks(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM picks ORDER BY sale_date, id")]


def _stored_tickets(conn) -> list:
    if not _has_table(conn, "tickets"):
        return []
    out = []
    for row in conn.execute("SELECT * FROM tickets ORDER BY id"):
        item = dict(row)
        try:
            item["legs"] = json.loads(item.pop("legs"))
        except (TypeError, ValueError):
            item["legs"] = []
        item["type"] = item.pop("kind")
        item["label"] = " × ".join(
            f"{leg.get('matchnum') or ''} {leg.get('selection') or ''}".strip() for leg in item["legs"])
        out.append(item)
    return out


def _leg_latest(game: Optional[dict], market: Optional[str], side: Optional[str]):
    latest = (game or {}).get("jc_latest")
    if not latest:
        return None, None
    if market == "胜负":
        odds = latest.get("jc_ml_odds") or [None, None]
        sp = odds[0] if side == "主" else odds[1] if side == "客" else None
        return 0.0, sp
    if market == "让分":
        odds = latest.get("jc_odds") or [None, None]
        sp = odds[0] if side == "主" else odds[1] if side == "客" else None
        return latest.get("jc_line"), sp
    if market == "大小分":
        odds = latest.get("jc_total_odds") or [None, None]
        sp = odds[0] if side == "大" else odds[1] if side == "小" else None
        return latest.get("jc_total"), sp
    return None, None


def _public_ticket(ticket: dict, *, games_by_key: Optional[dict] = None) -> dict:
    fields = ("matchnum", "selection", "market", "side", "line", "odds", "p_win", "ev", "companion", "result", "single_open")
    games_by_key = games_by_key or {}
    legs_out = []
    buy_ends = []
    closed_flags = []
    line_changed = False
    for leg in ticket.get("legs") or []:
        game = games_by_key.get((leg.get("home"), leg.get("away"))) or games_by_key.get(leg.get("matchnum"))
        home_cn = leg.get("home_cn") or (game or {}).get("home") or KEY2CN.get(leg.get("home") or "")
        away_cn = leg.get("away_cn") or (game or {}).get("away") or KEY2CN.get(leg.get("away") or "")
        matchup = f"{away_cn}(客) VS {home_cn}(主)" if home_cn and away_cn else None
        latest_line, latest_odds = _leg_latest(game, leg.get("market"), leg.get("side"))
        changed = (
            (latest_line is not None and leg.get("line") is not None and latest_line != leg.get("line"))
            or (latest_odds is not None and leg.get("odds") is not None and latest_odds != leg.get("odds"))
        )
        if changed:
            line_changed = True
        buy_end = (game or {}).get("buy_end")
        if buy_end:
            parsed = injuries.parse_time(buy_end)
            if parsed is not None:
                buy_ends.append((parsed, buy_end))
        sale_closed = (game or {}).get("sale_closed")
        if sale_closed is not None:
            closed_flags.append(bool(sale_closed))
        row = {key: leg.get(key) for key in fields}
        row.update({
            "home_cn": home_cn, "away_cn": away_cn, "matchup": matchup,
            "shop_option": signals.shop_play(leg.get("market"), leg.get("side")),
            "buy_end": buy_end, "sale_closed": sale_closed,
            "latest_line": latest_line if changed else None,
            "latest_odds": latest_odds if changed else None,
        })
        legs_out.append(row)
    earliest_end = min(buy_ends, key=lambda pair: pair[0])[1] if buy_ends else None
    ticket_closed = True if any(closed_flags) else (False if closed_flags else None)
    return {
        "sale_date": ticket.get("sale_date"), "strategy": ticket.get("strategy"),
        "type": ticket.get("type"), "role": ticket.get("role"),
        "play_mode": signals.ticket_play_mode(legs_out), "label": ticket.get("label"),
        "legs": legs_out, "buy_end": earliest_end, "sale_closed": ticket_closed,
        "line_changed": line_changed,
        "odds": ticket.get("odds"), "p_win": ticket.get("p_win"), "ev": ticket.get("ev"),
        "breakeven": ticket.get("breakeven"), "note": ticket.get("note"),
        "result": ticket.get("result"), "pnl": ticket.get("pnl"),
    }


def _research_view(picks: list, stored: list):
    tickets = signals.collect_tickets(picks, stored)
    return tickets, signals.research_records(tickets, picks)


@router.get("/lottery/summary")
def lottery_summary():
    now = now_beijing()
    try:
        with _open() as conn:
            if conn is None:
                return {"success": True, "available": False, "disclaimer": DISCLAIMER}
            rows = _all_picks(conn)
            stored = _stored_tickets(conn)
            last_game_day = conn.execute("SELECT MAX(sale_date) FROM games").fetchone()[0]
            ai_plans = store.get_ai_plans(conn)
            ml_info = learning.ml_learning_status(conn)
        tickets, research = _research_view(rows, stored)
        strategies = []
        for key in SUMMARY_STRATEGIES:
            if key in signals.RESEARCH_STRATEGIES:
                subset = [r for r in research if r["strategy"] == key]
                markets = ("让分", "大小分", "串关")
            else:
                subset = [r for r in rows if r["strategy"] == key]
                markets = ("让分", "大小分")
            if not subset and key != "sharp":
                continue
            by_market = {m: stats.summarize([r for r in subset if r.get("market") == m]) for m in markets}
            if "串关" in by_market and not by_market["串关"]["bets"]:
                del by_market["串关"]
            strategies.append({"key": key, "label": stats.STRATEGY_LABELS[key],
                               "overall": stats.summarize(subset), "by_market": by_market})
        injury_groups = []
        for key in LIVE_STRATEGIES:
            subset = [r for r in rows if r["strategy"] == key]
            if any(r.get("injury_tags") is not None for r in subset):
                injury_groups.append({"key": key, "label": stats.STRATEGY_LABELS[key], "groups": stats.by_injury_tag(subset)})
        latest_rows = [r for r in rows if r["sale_date"] == last_game_day and r["strategy"] in LIVE_STRATEGIES]
        latest_research = [r for r in research if r.get("sale_date") == last_game_day]
        curve_rows = [r for r in rows if r["strategy"] not in signals.RESEARCH_STRATEGIES] + research
        return {
            "success": True, "available": True, "as_of": now.isoformat(timespec="seconds"),
            "latest_sale_date": last_game_day, "strategies": strategies,
            "latest_day_picks": {
                "sharp": sum(r["strategy"] == "sharp" for r in latest_research),
                "sharp_late": sum(r["strategy"] == "sharp_late" for r in latest_research),
                "all_games": sum(r["strategy"] == "all_games" for r in latest_rows),
            },
            "injury_groups": injury_groups,
            "stop_rules": stats.stop_status([r for r in research if r["strategy"] == "sharp"]),
            "curve": stats.curve(curve_rows),
            "ai_plan_summary": recommend.summarize_ai_plans(ai_plans),
            "ml_learning": ml_info,
            "thresholds": {
                "min_ev": signals.MIN_EV, "max_picks_per_day": signals.MAX_PICKS_PER_DAY,
                "late_window_minutes": signals.LATE_WINDOW_MINUTES,
                "required_edge_at_1_70": {m: signals.required_edge(1.70, m) for m in ("让分", "大小分")},
                "breakeven_at_1_70": round(signals.breakeven(1.70), 4),
            },
            "disclaimer": DISCLAIMER,
        }
    except Exception:
        return unavailable()


@router.get("/lottery/games")
def lottery_games(sale_date: Optional[date] = None):
    now = now_beijing()
    try:
        with _open() as conn:
            if conn is None:
                return {"success": True, "available": False, "games": [], "disclaimer": DISCLAIMER}
            latest_day = conn.execute("SELECT MAX(sale_date) FROM games").fetchone()[0]
            if not latest_day:
                return {"success": True, "available": False, "games": [], "disclaimer": DISCLAIMER}
            day = sale_date.isoformat() if sale_date else latest_day
            prev_day = conn.execute("SELECT MAX(sale_date) FROM games WHERE sale_date < ?", (day,)).fetchone()[0]
            next_day = conn.execute("SELECT MIN(sale_date) FROM games WHERE sale_date > ?", (day,)).fetchone()[0]
            games = [dict(r) for r in conn.execute("SELECT * FROM games WHERE sale_date=? ORDER BY matchnum", (day,))]
            snapshots = {}
            for row in conn.execute("SELECT * FROM snapshots WHERE sale_date=?", (day,)):
                snapshots.setdefault((row["home"], row["away"]), []).append(dict(row))
            day_picks = [dict(row) for row in conn.execute("SELECT * FROM picks WHERE sale_date=? ORDER BY id", (day,))]
            stored = [t for t in _stored_tickets(conn) if t["sale_date"] == day]
            picks = {}
            for row in day_picks:
                picks.setdefault((row["home"], row["away"]), []).append(row)
            history = {}
            if _has_table(conn, "injury_reports"):
                from lottery.store import injury_history
                history = injury_history(conn, {team for g in games for team in (g["home"], g["away"])})
            rec_plan = recommend.build_buyable_plans(conn, day, now)
            insights = recommend.evaluate_game_insights(conn, day, games, snapshots, now)
        out = []
        for game in games:
            key = (game["home"], game["away"])
            snaps = sorted(snapshots.get(key, []), key=lambda s: _time(s.get("captured_at")))
            picked = [s for s in snaps if s["source"] == "picks"]
            snap = picked[-1] if picked else {}
            buy_end = injuries.parse_time(game.get("buy_end"))
            # 停售后竞彩页面上的盘口买不到：“最新竞彩”只取停售前的快照
            jc_snaps = [s for s in snaps if s["source"] in ("picks", "track")
                        and (s.get("jc_line") is not None or s.get("jc_total") is not None or s.get("jc_sp_ml_home") is not None)
                        and _before(s, buy_end)]
            latest = jc_snaps[-1] if jc_snaps else {}
            started = _started(game.get("tip_at"), now) or game.get("home_score") is not None
            insight = insights.get(key) or {}
            jc_ml_odds = ([snap.get("jc_sp_ml_home"), snap.get("jc_sp_ml_away")]
                          if (snap.get("jc_sp_ml_home") is not None or snap.get("jc_sp_ml_away") is not None)
                          else insight.get("jc_ml_odds"))
            single_ml = (bool(snap["single_ml"]) if snap.get("single_ml") is not None
                         else insight.get("single_ml"))
            latest_ml_odds = ([latest.get("jc_sp_ml_home"), latest.get("jc_sp_ml_away")]
                              if latest and (latest.get("jc_sp_ml_home") is not None or latest.get("jc_sp_ml_away") is not None)
                              else None)
            item = {
                "matchnum": game.get("matchnum"), "home": game.get("home_cn") or KEY2CN.get(game["home"]),
                "away": game.get("away_cn") or KEY2CN.get(game["away"]), "tip_at": game.get("tip_at"),
                "buy_end": game.get("buy_end"), "state": game.get("state"), "started": started,
                "sale_closed": buy_end is not None and buy_end <= now,
                "score": f"{game['away_score']}-{game['home_score']}" if game.get("home_score") is not None else None,
                "home_score": game.get("home_score"), "away_score": game.get("away_score"),
                "jc_line": snap.get("jc_line"), "jc_odds": [snap.get("jc_sp_home"), snap.get("jc_sp_away")],
                "jc_total": snap.get("jc_total"), "jc_total_odds": [snap.get("jc_sp_over"), snap.get("jc_sp_under")],
                "jc_ml_odds": jc_ml_odds,
                "single_ml": single_ml,
                "jc_latest": ({"captured_at": latest.get("captured_at"), "jc_line": latest.get("jc_line"),
                               "jc_odds": [latest.get("jc_sp_home"), latest.get("jc_sp_away")],
                               "jc_total": latest.get("jc_total"),
                               "jc_total_odds": [latest.get("jc_sp_over"), latest.get("jc_sp_under")],
                               "jc_ml_odds": latest_ml_odds,
                               "single_ml": None if latest.get("single_ml") is None else bool(latest["single_ml"])}
                              if latest and latest is not snap else None),
                "single_spread": None if snap.get("single_spread") is None else bool(snap["single_spread"]),
                "single_total": None if snap.get("single_total") is None else bool(snap["single_total"]),
                "ref_provider": snap.get("ref_provider"), "ref_line": snap.get("ref_line"), "ref_total": snap.get("ref_total"),
                "ref_ml_home_prob": snap.get("ref_ml_home_prob") if snap.get("ref_ml_home_prob") is not None else insight.get("ref_ml_home_prob"),
                "close_ref_line": game.get("close_ref_line"),
                "close_ref_total": game.get("close_ref_total"),
                "captured_at": snap.get("captured_at"),
                "style_note": insight.get("style_note") or "",
                "risk_tags": insight.get("risk_tags") or [],
                "timeline": _timeline(snaps, game.get("tip_at"), game.get("buy_end")),
                "injuries": _game_injuries(game, snap or (snaps[0] if snaps else {}), history, now),
                "analysis": None, "picks": [],
            }
            cands = signals.full_card(snap) if snap else []
            item["analysis"] = [{k: c[k] for k in ("market", "side", "edge", "odds", "p_win", "ev")} for c in cands]
            item["picks"] = [_pick_view(p) for p in sorted(picks.get(key, []), key=lambda p: (p["strategy"], p["market"]))]
            out.append(item)
        tickets, research = _research_view(day_picks, stored)
        day_summary = []
        for key in SUMMARY_STRATEGIES:
            if key in signals.RESEARCH_STRATEGIES:
                subset = [r for r in research if r["strategy"] == key]
            else:
                subset = [r for r in day_picks if r["strategy"] == key]
            if subset:
                day_summary.append({"key": key, "label": stats.STRATEGY_LABELS[key], **stats.summarize(subset)})
        games_by_key = {}
        for game, item in zip(games, out):
            games_by_key[(game["home"], game["away"])] = item
            if game.get("matchnum"):
                games_by_key[game["matchnum"]] = item
        public_tickets = [_public_ticket(t, games_by_key=games_by_key) for t in tickets if t.get("strategy") == "sharp"]
        return {"success": True, "available": True, "sale_date": day, "latest_sale_date": latest_day,
                "prev_sale_date": prev_day, "next_sale_date": next_day, "games": out,
                "day_summary": day_summary, "tickets": public_tickets,
                "parlay_recommendations": public_tickets,
                "recommended_plan": rec_plan,
                "thresholds": {"min_ev": signals.MIN_EV}, "disclaimer": DISCLAIMER}
    except Exception:
        return unavailable()


def _before(snap: dict, moment: Optional[datetime]) -> bool:
    return moment is None or _time(snap.get("captured_at")) < moment


def _timeline(snaps: list, tip_at: Optional[str], buy_end: Optional[str] = None) -> list:
    """开赛前的盘口快照，去掉与上一条完全相同的记录。

    出单/竞彩跟踪快照同时带竞彩与国际线；停售后只看国际线，竞彩一栏为空
    （历史上停售后误记的竞彩跟踪也按此处理）。
    """
    tip = injuries.parse_time(tip_at)
    end = injuries.parse_time(buy_end)
    out, last = [], None
    for s in snaps:
        if tip and _time(s.get("captured_at")) >= tip:
            continue
        closed = not _before(s, end)
        values = tuple(None if closed and k in JC_FIELDS else s.get(k) for k in TIMELINE_FIELDS)
        if values == last:
            continue
        last = values
        source = SNAPSHOT_LABELS["capture"] if closed else SNAPSHOT_LABELS.get(s["source"], s["source"])
        out.append({"at": s.get("captured_at"), "source": source, **dict(zip(TIMELINE_FIELDS, values))})
    return out


def _game_injuries(game: dict, first_snap: dict, history: dict, now: datetime) -> Optional[dict]:
    """出单时双方伤停名单，以及出单后到开赛（或现在）之间的名单变化。"""
    if not history:
        return None
    start = _time(first_snap.get("captured_at"))
    tip = injuries.parse_time(game.get("tip_at"))
    end = min(now, tip) if tip else now
    out = {"home": None, "away": None, "changes": []}
    for side in ("home", "away"):
        team = game[side]
        reports = history.get(team) or []
        before = [r for r in reports if _time(r["captured_at"]) <= start]
        if before:
            out[side] = _injury_rows(before[-1]["items"])
        previous = before[-1]["items"] if before else None
        for report in reports:
            at = _time(report["captured_at"])
            if not (start < at <= end):
                continue
            if previous is not None:
                for change in injuries.diff(previous, report["items"]):
                    out["changes"].append({
                        "at": report["captured_at"], "team": KEY2CN.get(team, team), "player": change["player"],
                        "from": injuries.status_cn(change["from"]) if change["from"] else "未在名单",
                        "to": injuries.status_cn(change["to"]) if change["to"] else "移出名单",
                        "type": change.get("type")})
            previous = report["items"]
    out["changes"].sort(key=lambda c: _time(c["at"]))
    return out


@router.get("/lottery/ledger")
def lottery_ledger(strategy: Optional[str] = None, market: Optional[str] = None,
                   single_open: Optional[bool] = None,
                   limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    if strategy and strategy not in stats.STRATEGY_LABELS:
        raise HTTPException(422, "未知策略")
    if market and market not in ("让分", "大小分"):
        raise HTTPException(422, "未知玩法")
    now = now_beijing()
    try:
        with _open() as conn:
            if conn is None:
                return {"success": True, "available": False, "items": [], "total": 0, "disclaimer": DISCLAIMER}
            all_rows = _all_picks(conn)
            stored = _stored_tickets(conn)
        tickets, _research = _research_view(all_rows, stored)
        rows = [r for r in all_rows if (not strategy or r["strategy"] == strategy) and (not market or r["market"] == market)]
        if single_open is not None:
            rows = [r for r in rows if bool(r.get("single_open")) is single_open]
        rows.sort(key=lambda r: (r["sale_date"], r["id"]), reverse=True)
        items = [{**_pick_view(r), "started": _started(r.get("tip_at"), now)} for r in rows[offset:offset + limit]]
        focus = strategy if strategy in signals.RESEARCH_STRATEGIES else "sharp"
        show_tickets = strategy in (None, *signals.RESEARCH_STRATEGIES)
        dated = [t for t in tickets if t.get("strategy") == focus and t.get("sale_date")]
        latest_day = max((t["sale_date"] for t in dated), default=None)
        public_tickets = [_public_ticket(t) for t in dated if show_tickets and t.get("sale_date") == latest_day]
        return {"success": True, "available": True, "total": len(rows), "items": items,
                "tickets": public_tickets, "parlay_recommendations": public_tickets, "disclaimer": DISCLAIMER}
    except Exception:
        return unavailable()


@router.get("/lottery/health")
def lottery_health():
    try:
        with _open() as conn:
            if conn is None:
                return {"success": True, "available": False}
            jobs = {}
            for job in ("picks", "capture"):
                row = conn.execute("SELECT started_at, finished_at, status, detail FROM runs WHERE job=? ORDER BY id DESC LIMIT 1",
                                   (job,)).fetchone()
                ok = conn.execute("SELECT MAX(finished_at) FROM runs WHERE job=? AND status='ok'", (job,)).fetchone()[0]
                fails = conn.execute("SELECT COUNT(*) FROM runs WHERE job=? AND status='failed' AND started_at >= datetime('now','-7 day')",
                                     (job,)).fetchone()[0]
                detail = {}
                if row and row["detail"]:
                    try:
                        parsed = json.loads(row["detail"])
                        detail = {k: parsed[k] for k in RUN_DETAIL_KEYS if k in parsed}
                    except ValueError:
                        detail = {}
                jobs[job] = {"last_started_at": row["started_at"] if row else None,
                             "last_status": row["status"] if row else None,
                             "last_success_at": ok, "failures_7d": fails, "detail": detail}
            latest = conn.execute("SELECT MAX(captured_at) FROM snapshots").fetchone()[0]
            single = conn.execute(
                """SELECT COUNT(*), SUM(single_spread=1), SUM(single_total=1) FROM snapshots
                   WHERE source='picks' AND sale_date >= date('now','-7 day')""").fetchone()
            coverage = conn.execute(
                """SELECT COUNT(*), SUM(ref_line IS NOT NULL) FROM snapshots
                   WHERE source='picks' AND sale_date >= date('now','-7 day')""").fetchone()
            movement = _jc_movement(conn, now_beijing())
            injury_reports = conn.execute("SELECT COUNT(*), MAX(captured_at) FROM injury_reports").fetchone() \
                if _has_table(conn, "injury_reports") else (0, None)
            ai_plans = store.get_ai_plans(conn)
            ml_info = learning.ml_learning_status(conn)
        return {"success": True, "available": True, "jobs": jobs, "latest_snapshot_at": latest,
                "single_bet_7d": {"snapshots": single[0] or 0, "spread_open": single[1] or 0, "total_open": single[2] or 0},
                "reference_coverage_7d": {"snapshots": coverage[0] or 0, "with_reference": coverage[1] or 0},
                "jc_movement_30d": movement,
                "injuries": {"reports": injury_reports[0] or 0, "latest_change_at": injury_reports[1]},
                "ai_plan_summary": recommend.summarize_ai_plans(ai_plans),
                "ml_learning": ml_info,
                "sources": [{"name": "竞彩盘口", "detail": "500.com 竞彩篮球（官方 SP 镜像），16:00 出单后每 30 分钟跟踪到停售"},
                            {"name": "国际盘口与赛果", "detail": "ESPN 计分板内嵌盘口（通常为 DraftKings）"},
                            {"name": "伤停名单", "detail": "ESPN 伤停名单（汇总自球队与联盟伤停报告），名单变化时记录"}]}
    except Exception:
        return unavailable()


def _jc_movement(conn, now: datetime) -> dict:
    """近 30 天竞彩在首次抓取后到停售前的调线统计。"""
    since = (now - timedelta(days=30)).date().isoformat()
    rows = conn.execute(
        """SELECT s.*, g.buy_end AS game_buy_end FROM snapshots s
           JOIN games g ON g.sale_date=s.sale_date AND g.home=s.home AND g.away=s.away
           WHERE s.source IN ('picks','track') AND s.sale_date >= ?""", (since,)).fetchall()
    grouped = {}
    for row in rows:
        row = dict(row)
        end = injuries.parse_time(row.get("game_buy_end"))
        if end and _time(row.get("captured_at")) >= end:
            continue
        grouped.setdefault((row["sale_date"], row["home"], row["away"]), []).append(row)
    return stats.jc_movement(grouped.values())
