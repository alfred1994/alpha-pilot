"""全市场筛选：模型自己写筛选条件，系统只负责在全部可交易股票上执行，不替它挑股票。

条件是白名单字段上的比较与排序（数据，不是代码），非法部分丢弃并说明；模型没给出可用条件或一只都没命中时，
才用中性的 DEFAULT_SCREENS 兜底，保证决策仍有候选可看。
"""
import json
import re
from typing import Dict, List, Optional, Tuple

from agent.llm import _clean, _number

FIELDS = {
    "price": "现价(元)", "chg_pct": "今日涨跌%", "ret5": "5日涨幅%", "ret20": "20日涨幅%", "vol20": "20日日波动%",
    "pos60": "60日价格分位0-100", "ma20_bias": "距20日均线%", "atr_pct": "14日ATR波幅%", "vol_ratio": "量比(已按开盘时长折算,1=近5日同期水平)",
    "turnover": "今日换手率%", "float_mv_yi": "流通市值(亿)",
    "amount_yi": "今日成交额(亿)", "avg_amount20_yi": "20日均成交额(亿)", "pe": "市盈率TTM", "pb": "市净率",
    "roe": "净资产收益率%", "np_yoy": "净利润同比%", "st": "是否ST(1是0否)",
}
OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b, "=": lambda a, b: a == b}
MAX_SCREENS, MAX_PER_SCREEN, MAX_CODES = 6, 20, 20

DEFAULT_SCREENS = [
    {"name": name, "where": where, "industry": "", "sort": sort, "desc": desc, "limit": 10} for name, where, sort, desc in (
        ("今日涨幅前列", [], "chg_pct", True), ("今日跌幅前列", [], "chg_pct", False), ("今日成交额前列", [], "amount_yi", True),
        ("20日强势", [], "ret20", True), ("20日超跌", [], "ret20", False), ("低波动", [], "vol20", False))]

SCREEN_SPEC = f"""【本步任务：选股筛选】现在先不下单。请你自己决定要看哪些股票：系统会在全部可交易股票上执行你的筛选条件，下一步把命中的股票明细给你做决策。
可用字段：{"；".join(f"{k}={v}" for k, v in FIELDS.items())}。
pe/pb/roe/np_yoy 有少数股票缺数据，用作条件或排序时会排除它们。
只返回一个 JSON 对象（json）：
{{
  "screens": [
    {{"name": "筛选思路，20字内", "where": [["字段", ">|>=|<|<=|=", 数值]], "industry": "行业名关键词，须取自上面的行业列表，可省略",
     "sort": "排序字段", "desc": true或false, "limit": 1到{MAX_PER_SCREEN}}}
  ],
  "codes": ["想直接查看的6位代码"]
}}
最多{MAX_SCREENS}组筛选、{MAX_CODES}个代码。思路、行业、市值风格都不受限制，按你对当前市场的判断来定。"""


def parse_screens(raw: Optional[str]) -> Tuple[List[dict], List[str], List[str]]:
    """返回 (screens, codes, 丢弃说明)；整体不可解析时前两者为空。"""
    text = str(raw or "")
    try:
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
    except ValueError:
        return [], [], ["筛选条件不是合法 JSON"]
    screens, dropped = [], []
    items = data.get("screens") if isinstance(data.get("screens"), list) else []
    for i, item in enumerate(items[:MAX_SCREENS]):
        if not isinstance(item, dict):
            dropped.append(f"screens[{i}] 不是对象")
            continue
        where, bad = [], None
        conds = item.get("where") or []
        for cond in conds if isinstance(conds, list) else [conds]:
            ok = isinstance(cond, list) and len(cond) == 3 and str(cond[0]) in FIELDS and str(cond[1]) in OPS
            if not ok or _number(cond[2]) is None:
                bad = f"条件非法 {_clean(cond, 40)}"
                break
            where.append([cond[0], cond[1], _number(cond[2])])
        sort = item.get("sort") or "amount_yi"
        if not bad and str(sort) not in FIELDS:
            bad = f"排序字段非法 {_clean(sort, 20)}"
        if bad:      # 丢掉一个条件会改变筛选含义，所以整组丢弃
            dropped.append(f"screens[{i}] {bad}")
            continue
        screens.append({"name": _clean(item.get("name"), 30) or f"筛选{i + 1}", "where": where,
                        "industry": _clean(item.get("industry"), 20), "sort": sort, "desc": item.get("desc") is not False,
                        "limit": int(min(max(_number(item.get("limit")) or 10, 1), MAX_PER_SCREEN))})
    raw_codes = data.get("codes") if isinstance(data.get("codes"), list) else []
    codes = [str(c) for c in raw_codes if re.fullmatch(r"\d{6}", str(c))][:MAX_CODES]
    return screens, list(dict.fromkeys(codes)), dropped


def _hits(rows: List[dict], s: dict) -> List[dict]:
    def keep(r):
        return (r.get(s["sort"]) is not None and s["industry"] in (r.get("industry") or "")
                and all(r.get(f) is not None and OPS[op](r[f], v) for f, op, v in s["where"]))
    return sorted(filter(keep, rows), key=lambda r: r[s["sort"]], reverse=s["desc"])


def select(rows: Dict[str, dict], screens: List[dict], codes: List[str], cap: int) -> Tuple[List[dict], dict]:
    """执行筛选，返回 (候选行, 元数据)。点名的代码优先，其余各组轮流取，避免靠后的筛选被总量上限挤掉。"""
    picked = {c: {**rows[c], "src": "点名查看"} for c in codes[:cap] if c in rows}
    screens_in, hits = screens, [_hits(list(rows.values()), s) for s in screens]
    fallback = not picked and not any(hits)
    if fallback:
        screens = DEFAULT_SCREENS
        hits = [_hits(list(rows.values()), s) for s in screens]
    for rank in range(MAX_PER_SCREEN):
        for s, found in zip(screens, hits):
            if rank >= min(s["limit"], len(found)):
                continue
            row = found[rank]
            if row["code"] in picked:
                if s["name"] not in picked[row["code"]]["src"]:
                    picked[row["code"]]["src"] += "," + s["name"]
            elif len(picked) < cap:
                picked[row["code"]] = {**row, "src": s["name"]}
    return list(picked.values()), {"screens": [{**s, "matched": len(h)} for s, h in zip(screens, hits)], "codes": codes, "requested": screens_in,
                                   "missing_codes": [c for c in codes if c not in rows], "fallback": fallback, "universe": len(rows)}
