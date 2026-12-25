"""全局配置：路径、纸面账户的交易成本与单票上限。AI 交易员自己的参数见 agent/settings.py。"""
import math
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

INITIAL_CAPITAL = 100_000        # 新纸面账户初始资金
MAX_SINGLE_PCT = 0.20            # 单只股票持仓上限，账户层硬限制
COMMISSION_RATE = 0.0003         # 佣金费率 万三
STAMP_TAX_RATE = 0.0005          # 印花税 万五（卖出）
PAPER_SLIPPAGE_RATE = float(os.environ.get("PAPER_SLIPPAGE_RATE", "0.0005"))
if not math.isfinite(PAPER_SLIPPAGE_RATE) or not 0 <= PAPER_SLIPPAGE_RATE < 1:
    raise ValueError("PAPER_SLIPPAGE_RATE 必须是 [0, 1) 内的有限数值")
MIN_TRADE_UNIT = 100             # A股最小交易单位 100股

BAOSTOCK_TIMEOUT = int(os.environ.get("BAOSTOCK_TIMEOUT", "75"))
