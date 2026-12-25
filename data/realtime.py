"""
实时行情模块 - 腾讯财经API
完全免费，无需注册，无需Token
接口: http://qt.gtimg.cn/q=sh600519,sz000001,...
"""
import requests
import re
from dataclasses import dataclass
from typing import List, Optional

TENCENT_URL = "http://qt.gtimg.cn/q="

@dataclass
class RealtimeQuote:
    """实时行情数据"""
    code: str           # 股票代码
    name: str           # 股票名称
    price: float        # 现价
    open: float         # 开盘价
    close_prev: float   # 昨收
    high: float         # 最高
    low: float          # 最低
    volume: int         # 成交量(手)
    amount: float       # 成交额(万元)
    change: float       # 涨跌额
    change_pct: float   # 涨跌幅(%)
    turnover: float     # 换手率(%)
    pe: float           # 市盈率
    market_cap: float   # 总市值(亿)
    timestamp: str      # 数据时间
    float_cap: float = 0      # 流通市值(亿)
    volume_ratio: float = 0   # 量比：已按开盘时长折算，1=近5日同期水平


def _parse_tencent_line(line: str) -> Optional[RealtimeQuote]:
    """解析腾讯行情数据行"""
    # 格式: v_sh600519="1~贵州茅台~600519~1315.00~1321.00~1321.00~47487~..."
    match = re.search(r'v_\w+="(.+)"', line)
    if not match:
        return None
    
    parts = match.group(1).split("~")
    if len(parts) < 50 or parts[2] == "":
        return None
    
    try:
        return RealtimeQuote(
            code=parts[2],
            name=parts[1],
            price=float(parts[3]) if parts[3] else 0,
            open=float(parts[5]) if parts[5] else 0,
            close_prev=float(parts[4]) if parts[4] else 0,
            high=float(parts[33]) if parts[33] else 0,
            low=float(parts[34]) if parts[34] else 0,
            volume=int(parts[36]) if parts[36] else 0,
            amount=float(parts[37]) if parts[37] else 0,
            change=float(parts[31]) if parts[31] else 0,
            change_pct=float(parts[32]) if parts[32] else 0,
            turnover=float(parts[38]) if parts[38] else 0,
            pe=float(parts[39]) if parts[39] else 0,
            market_cap=float(parts[45]) if parts[45] else 0,   # 接口单位就是亿
            float_cap=float(parts[44]) if parts[44] else 0,
            volume_ratio=float(parts[49]) if parts[49] else 0,
            # 缺时间戳时留空（validate_quote 会 fail-closed 拒绝），
            # 不得用当前时间顶替——那会让过期快照绕过新鲜度校验。
            timestamp=parts[30] if parts[30] else "",
        )
    except (ValueError, IndexError):
        return None


def get_realtime(codes) -> List[RealtimeQuote]:
    """
    获取实时行情
    
    Args:
        codes: 股票代码或代码列表
               - 单个代码: "600519"
               - 代码列表: ["600519", "000001"]
               - 带前缀: ["sh600519", "sz000001"]
    
    Returns:
        RealtimeQuote 列表
    """
    # 处理单个代码
    if isinstance(codes, str):
        codes = [codes]
    
    # 自动加市场前缀
    symbols = []
    for c in codes:
        c = c.strip()
        if c.startswith(("sh", "sz")):
            symbols.append(c)
        elif c.startswith(("6", "5")):
            symbols.append(f"sh{c}")
        else:
            symbols.append(f"sz{c}")
    
    url = TENCENT_URL + ",".join(symbols)
    try:
        resp = requests.get(url, timeout=5)
        resp.encoding = "gbk"
        results = []
        for line in resp.text.strip().split("\n"):
            q = _parse_tencent_line(line)
            if q:
                results.append(q)
        return results
    except Exception as e:
        return []
