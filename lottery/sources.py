"""数据源：竞彩篮球盘口（500.com 官方 SP 镜像）与 ESPN 赛程/盘口/比分。

- 竞彩：``trade.500.com/jclq/?date=<销售日>&playid=275|277|274``（275 让分胜负，277 大小分，274 胜负独赢）。
  每行 ``data-subactive`` 标明单关/过关是否开售，例如 ``rfsfdg:0,rfsfgg:1`` 表示让分只开过关。
- ESPN：``scoreboard?dates=<美国日期>``，内嵌一家国际博彩公司的让分与总分（通常为
  DraftKings），只是抓取时点的快照；开赛前多次抓取的最后一条作为“收盘线”近似。
- ESPN 伤停：``injuries``，全联盟当前伤停名单（球员、状态、伤病部位、最近更新时间），
  汇总自球队与联盟官方伤停报告；只是抓取时点的名单，历史由本库按变化追加保存。
竞彩销售日（北京时间）与 ESPN 的美国比赛日相同：北京 D 日销售的场次在美国 D 日开打。
"""
from __future__ import annotations

import math
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

from lottery.teams import ABBR2KEY, CN2KEY

BEIJING = ZoneInfo("Asia/Shanghai")
JC_URL = "https://trade.500.com/jclq/"
# site.api 的 Akamai 边缘会对部分机房 IP 返回 403（2026-12 起生产机被拦），同一接口的
# site.web.api 走另一套入口且未被拦，所以它在前；任一主机 HTTP 报错就换下一个。
ESPN_HOSTS = ("site.web.api.espn.com", "site.api.espn.com")
ESPN_NBA_PATH = "/apis/site/v2/sports/basketball/nba"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0"}
TIMEOUT = 25
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 3
PLAY_SPREAD, PLAY_TOTAL, PLAY_MONEYLINE = 275, 277, 274


def _float(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_home_line(title: str) -> Optional[float]:
    """把“主队让3.5分 / 客队受让1.5分”转成主队让分（负数=主队让分）。"""
    match = re.match(r"(主队|客队)(让|受让)([\d.]+)分", title or "")
    if not match:
        return None
    who, kind, num = match.group(1), match.group(2), float(match.group(3))
    gives = kind == "让"
    if who == "主队":
        return -num if gives else num
    return num if gives else -num


def parse_subactive(text: str) -> Dict[str, bool]:
    out = {}
    for part in (text or "").split(","):
        key, _, value = part.partition(":")
        if key:
            out[key.strip()] = value.strip() == "1"
    return out


def parse_jc_page(html: str) -> List[dict]:
    """解析竞彩篮球列表页，只保留 NBA（美职篮且双方都能映射到 NBA 球队）。"""
    rows = re.findall(r'<tr class="bet-tb-tr[^"]*"(.*?)</tr>', html or "", re.S)
    out = []
    for row in rows:
        def attr(name):
            match = re.search(rf'data-{name}="([^"]*)"', row)
            return match.group(1) if match else None

        if "美职" not in (attr("simpleleague") or ""):
            continue
        home_cn, away_cn = attr("homesxname"), attr("awaysxname")
        home, away = CN2KEY.get(home_cn or ""), CN2KEY.get(away_cn or "")
        if not home or not away:
            continue
        odds = {(typ, val): float(sp) for typ, val, sp in
                re.findall(r'data-type="(\w+)" data-value="(\d)" data-sp="([\d.]+)"', row)}
        message = re.search(r'<p class="betmsg">(.*?)</p>', row, re.S)
        title = re.search(r'title="([^"]*)"', message.group(1)) if message else None
        out.append({
            "matchnum": attr("matchnum"), "home": home, "away": away,
            "home_cn": home_cn, "away_cn": away_cn,
            "tip_at": f"{attr('matchdate')}T{attr('matchtime')}:00+08:00",
            "buy_end": (attr("buyendtime") or "").replace(" ", "T") + "+08:00" if attr("buyendtime") else None,
            "line_title": title.group(1) if title else "",
            "yszf": _float(attr("yszf")),
            "subactive": parse_subactive(attr("subactive") or ""),
            "odds": odds,
        })
    return out


def _get(url: str, params: dict, session=None, attempts: int = RETRY_ATTEMPTS):
    """GET 带有限重试：只重试超时/连接错误/5xx，最坏耗时需低于定时任务的 300 秒上限。"""
    for attempt in range(1, attempts + 1):
        try:
            response = (session or requests).get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
            if response.status_code < 500 or attempt == attempts:
                response.raise_for_status()
                return response
        except (requests.Timeout, requests.ConnectionError):
            if attempt == attempts:
                raise
        time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    raise RuntimeError("unreachable")


def fetch_jc(day: str, playid: int, session=None) -> List[dict]:
    response = _get(JC_URL, {"date": day, "playid": playid}, session)
    response.encoding = "gbk"
    return parse_jc_page(response.text)


def merge_jc(spread_rows: List[dict], total_rows: List[dict],
             moneyline_rows: Optional[List[dict]] = None) -> List[dict]:
    """合并让分页、大小分页与可选胜负（独赢）页为每场一行。"""
    totals = {row["matchnum"]: row for row in total_rows}
    moneylines = {row["matchnum"]: row for row in (moneyline_rows or [])}
    games = []
    for row in spread_rows:
        total = totals.get(row["matchnum"], {})
        ml = moneylines.get(row["matchnum"], {})
        active = row["subactive"]
        ml_active = ml.get("subactive") or {}
        single_ml = ml_active.get("sfdg") if "sfdg" in ml_active else active.get("sfdg")
        games.append({
            "matchnum": row["matchnum"], "home": row["home"], "away": row["away"],
            "home_cn": row["home_cn"], "away_cn": row["away_cn"],
            "tip_at": row["tip_at"], "buy_end": row["buy_end"],
            "jc_line": parse_home_line(row["line_title"]),
            "jc_sp_home": row["odds"].get(("rfsf", "1")), "jc_sp_away": row["odds"].get(("rfsf", "2")),
            "jc_total": total.get("yszf"),
            "jc_sp_over": (total.get("odds") or {}).get(("dxf", "1")),
            "jc_sp_under": (total.get("odds") or {}).get(("dxf", "2")),
            "jc_sp_ml_home": (ml.get("odds") or {}).get(("sf", "1")),
            "jc_sp_ml_away": (ml.get("odds") or {}).get(("sf", "2")),
            "single_spread": active.get("rfsfdg"), "single_total": active.get("dxfdg"),
            "single_ml": single_ml,
        })
    return games


def american_to_prob(value) -> Optional[float]:
    """把美式赔率（如 '-121', '+102', 'EVEN', 'PK'）转换为未去水隐含概率。"""
    if value is None:
        return None
    text = str(value).strip().upper()
    if not text:
        return None
    if text in ("EVEN", "EV", "PK"):
        return 0.5
    odds = _float(text)
    if odds is None or odds == 0:
        return None
    if odds < 0:
        return (-odds) / (-odds + 100.0)
    return 100.0 / (odds + 100.0)


def _parse_open_line(value) -> Optional[float]:
    """提取盘口开盘线数字，剥离可能存在的 o/u 前缀。"""
    if value is None:
        return None
    text = re.sub(r"^[ouOU]\s*", "", str(value).strip())
    return _float(text)


def _parse_linescores(competitor: dict) -> Optional[List[int]]:
    scores = []
    for entry in competitor.get("linescores") or []:
        val = _float(entry.get("value") if isinstance(entry, dict) else entry)
        if val is not None:
            scores.append(int(round(val)))
    return scores or None


def _parse_competitor_stats(competitor: dict) -> Optional[dict]:
    """提取 ESPN 单队技术统计并派生近似回合数与三分出手占比。"""
    raw = {}
    for entry in competitor.get("statistics") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        abbr = str(entry.get("abbreviation") or "").strip().upper()
        display = str(entry.get("displayValue") or "").strip()
        num = _float(display)
        if "-" in display and num is None:
            parts = display.split("-", 1)
            made, att = _float(parts[0]), _float(parts[1])
            if made is not None and att is not None:
                if "three" in name.lower() or abbr == "3PT":
                    raw["3PM"], raw["3PA"] = made, att
                elif "fieldgoal" in name.lower() or abbr == "FG":
                    raw["FGM"], raw["FGA"] = made, att
                elif "freethrow" in name.lower() or abbr == "FT":
                    raw["FTM"], raw["FTA"] = made, att
                continue
        if num is None:
            continue
        key_map = {
            "fieldgoalsattempted": "FGA", "fga": "FGA",
            "fieldgoalsmade": "FGM", "fgm": "FGM",
            "freethrowsattempted": "FTA", "fta": "FTA",
            "freethrowsmade": "FTM", "ftm": "FTM",
            "threepointfieldgoalsattempted": "3PA", "3pa": "3PA",
            "threepointfieldgoalsmade": "3PM", "3pm": "3PM",
            "rebounds": "REB", "reb": "REB",
            "assists": "AST", "ast": "AST",
            "points": "PTS", "pts": "PTS",
        }
        mapped = key_map.get(name.lower()) or key_map.get(abbr.lower())
        if mapped:
            raw[mapped] = num
    if not raw:
        return None
    if "PTS" not in raw:
        score = _float(competitor.get("score"))
        if score is not None:
            raw["PTS"] = score
    if "FGA" in raw:
        fga = raw["FGA"]
        fta = raw.get("FTA", 0.0)
        raw["poss"] = round(fga + 0.44 * fta, 2)
        if "3PA" in raw:
            raw["three_rate"] = round(raw["3PA"] / max(fga, 1.0), 4)
    return raw


def _parse_competitor_leaders(competitor: dict) -> Optional[dict]:
    """提取 ESPN 单队领军球员数据（points/rebounds/assists/rating）。"""
    wanted = {"points", "rebounds", "assists", "rating"}
    out = {}
    for group in competitor.get("leaders") or []:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "").strip().lower()
        if name not in wanted:
            continue
        entries = []
        for leader in group.get("leaders") or []:
            if not isinstance(leader, dict):
                continue
            athlete = leader.get("athlete") or {}
            player = (athlete.get("displayName") or athlete.get("fullName") or athlete.get("shortName") or "").strip()
            value = _float(leader.get("value"))
            if player:
                entries.append({"player": player, "value": value})
        if entries:
            out[name] = entries
    return out or None


def _extract_ref_ml_home_prob(odds: dict) -> Optional[float]:
    """从 ESPN odds 提取国际独赢去水主胜概率。"""
    ml = odds.get("moneyline") or {}
    home_raw = ((ml.get("home") or {}).get("close") or {}).get("odds")
    away_raw = ((ml.get("away") or {}).get("close") or {}).get("odds")
    if home_raw is None:
        home_raw = (odds.get("homeTeamOdds") or {}).get("moneyLine")
    if away_raw is None:
        away_raw = (odds.get("awayTeamOdds") or {}).get("moneyLine")
    p_home = american_to_prob(home_raw)
    p_away = american_to_prob(away_raw)
    if p_home is None or p_away is None or p_home + p_away <= 0:
        return None
    return round(p_home / (p_home + p_away), 4)


def parse_espn(payload: dict) -> List[dict]:
    out = []
    for event in (payload or {}).get("events", []):
        competition = (event.get("competitions") or [{}])[0]
        teams = competition.get("competitors") or []
        home = next((x for x in teams if x.get("homeAway") == "home"), None)
        away = next((x for x in teams if x.get("homeAway") == "away"), None)
        if not home or not away:
            continue
        home_key = ABBR2KEY.get((home.get("team") or {}).get("abbreviation", ""))
        away_key = ABBR2KEY.get((away.get("team") or {}).get("abbreviation", ""))
        if not home_key or not away_key:
            continue
        status = (competition.get("status") or event.get("status") or {}).get("type") or {}
        home_stats = _parse_competitor_stats(home)
        away_stats = _parse_competitor_stats(away)
        box_stats = {"home": home_stats, "away": away_stats} if (home_stats or away_stats) else None
        home_leaders = _parse_competitor_leaders(home)
        away_leaders = _parse_competitor_leaders(away)
        leaders = {"home": home_leaders, "away": away_leaders} if (home_leaders or away_leaders) else None
        item = {
            "home": home_key, "away": away_key, "state": status.get("state") or "",
            "completed": bool(status.get("completed")),
            "tip_utc": competition.get("date") or event.get("date"),
            "home_score": None, "away_score": None,
            "ref_provider": None, "ref_line": None, "ref_total": None, "ref_details": "",
            "ref_ml_home_prob": None, "ref_open_line": None, "ref_open_total": None,
            "home_quarters": _parse_linescores(home), "away_quarters": _parse_linescores(away),
            "box_stats": box_stats, "leaders": leaders,
        }
        if item["completed"]:
            try:
                item["home_score"] = int(float(home.get("score")))
                item["away_score"] = int(float(away.get("score")))
            except (TypeError, ValueError):
                item["completed"] = False
        odds = (competition.get("odds") or [None])[0]
        if odds:
            details = (odds.get("details") or "").strip()
            line = None
            match = re.match(r"([A-Z]{2,4})\s+(-?[\d.]+)", details)
            if match:
                favorite, number = ABBR2KEY.get(match.group(1)), abs(float(match.group(2)))
                line = -number if favorite == home_key else number if favorite == away_key else None
            elif details.upper().startswith(("PK", "EVEN")):
                line = 0.0
            open_line_raw = (((odds.get("pointSpread") or {}).get("home") or {}).get("open") or {}).get("line")
            open_total_raw = (((odds.get("total") or {}).get("over") or {}).get("open") or {}).get("line")
            item.update(
                ref_provider=((odds.get("provider") or {}).get("name") or "ESPN"),
                ref_line=line,
                ref_total=_float(odds.get("overUnder")),
                ref_details=details,
                ref_ml_home_prob=_extract_ref_ml_home_prob(odds),
                ref_open_line=_parse_open_line(open_line_raw),
                ref_open_total=_parse_open_line(open_total_raw),
            )
        out.append(item)
    return out


def _get_espn(endpoint: str, params: dict, session=None):
    for index, host in enumerate(ESPN_HOSTS):
        try:
            return _get(f"https://{host}{ESPN_NBA_PATH}/{endpoint}", params, session)
        except requests.HTTPError:
            if index == len(ESPN_HOSTS) - 1:
                raise


def fetch_espn(day: str, session=None) -> List[dict]:
    return parse_espn(_get_espn("scoreboard", {"dates": day.replace("-", "")}, session).json())


def parse_injuries(payload: dict) -> List[dict]:
    """把 ESPN 伤停名单转成 ``{team, player, status, type, updated, return_date}``；只保留能映射的球队。"""
    out = []
    for team in (payload or {}).get("injuries", []):
        for entry in team.get("injuries") or []:
            athlete = entry.get("athlete") or {}
            key = ABBR2KEY.get(((athlete.get("team") or {}).get("abbreviation") or "").upper())
            player = (athlete.get("displayName") or "").strip()
            status = (entry.get("status") or "").strip()
            if not key or not player or not status:
                continue
            details = entry.get("details") or {}
            out.append({"team": key, "player": player, "status": status,
                        "type": (details.get("type") or "").strip() or None,
                        "updated": entry.get("date"), "return_date": details.get("returnDate")})
    return out


def fetch_injuries(session=None) -> List[dict]:
    return parse_injuries(_get_espn("injuries", {}, session).json())


def now_beijing() -> datetime:
    return datetime.now(timezone.utc).astimezone(BEIJING)
