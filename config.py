"""
全局配置模块
资金、风控参数、5维打分权重、文件路径
"""
import os
import math

# ══════════════════════════════════════════════════════════════════
# 路径配置
# ══════════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PAPER_ACCOUNT_FILE = os.path.join(DATA_DIR, "paper_account.json")

# ══════════════════════════════════════════════════════════════════
# 资金配置
# ══════════════════════════════════════════════════════════════════
INITIAL_CAPITAL = 100_000        # 新模拟盘初始资金 10万；已有账户需显式归档后开启新一轮
MAX_POSITIONS = int(os.environ.get("MAX_POSITIONS", "5"))   # 最大持仓数（风格池积极模式建议 12）
if not 1 <= MAX_POSITIONS <= 30:
    raise ValueError("MAX_POSITIONS 必须在 [1, 30] 内")
MAX_SINGLE_PCT = 0.20            # 单只股票持仓上限 20%
COMMISSION_RATE = 0.0003         # 佣金费率 万三
STAMP_TAX_RATE = 0.0005          # 印花税 万五（卖出）
PAPER_SLIPPAGE_RATE = float(os.environ.get("PAPER_SLIPPAGE_RATE", "0.0005"))
if not math.isfinite(PAPER_SLIPPAGE_RATE) or not 0 <= PAPER_SLIPPAGE_RATE < 1:
    raise ValueError("PAPER_SLIPPAGE_RATE 必须是 [0, 1) 内的有限数值")
MIN_TRADE_UNIT = 100             # A股最小交易单位 100股

# ══════════════════════════════════════════════════════════════════
# 风控参数
# ══════════════════════════════════════════════════════════════════
STOP_LOSS = -0.08                # 止损 -8%（A股波动大，-5%太紧）
TAKE_PROFIT = 0.10               # 止盈 +10%
# 移动止损：最高点回撤阈值。实测 58-62 分入场带的 5 日 MFE 为 +5.08%、MAE 为
# -4.94%，即噪声带约 ±5%；原 -6% 恰好卡在噪声边缘，17 次触发仅 3 次盈利、
# 合计 -58,531，等于专门砍掉 MFE 那一半。放宽到 -10%（大于固定止损 -8%）后，
# 它的角色从"砍噪音的止损"变回"给浮盈设回撤保护"。
TRAILING_STOP = float(os.environ.get("TRAILING_STOP", "-0.10"))
MAX_DRAWDOWN = -0.15             # 最大回撤 -15%（触发熔断）
CIRCUIT_BREAKER_DAYS = 1         # 熔断暂停天数

# ATR动态止损配置
USE_ATR_STOP = True              # 是否启用ATR动态止损（False则用固定止损）
ATR_PERIOD = 14                  # ATR计算周期（14日标准）
ATR_MULTIPLIER = 2.0             # ATR倍数（止损价=买入价-N倍ATR）

# ══════════════════════════════════════════════════════════════════
# 5维打分权重
# ══════════════════════════════════════════════════════════════════
SIGNAL_WEIGHTS = {
    "technical": 0.35,           # 技术面 35%（主要信号）
    "capital": 0.08,             # 资金面 8%（数据不稳定）
    "sentiment": 0.20,           # 舆情面 20%（LLM分析）
    "emotion": 0.12,             # 情绪面 12%（市场整体）
    "fundamental": 0.08,         # 基本面 8%（数据不稳定）
    "ml": 0.17,                  # ML预测 17%（LightGBM量化信号）
}

# ══════════════════════════════════════════════════════════════════
# 选股器参数
# ══════════════════════════════════════════════════════════════════
PICKER_TOP_N = 10                # 选股器输出候选数量
PICKER_MIN_SCORE = 20            # 最低入选分数（原55，现20，适应低位股）
PICKER_MAX_PE = 200              # 最大市盈率过滤
PICKER_MIN_AMOUNT = 5000         # 最小成交额（万元）

# 交易执行层的自适应最低分基准，独立于低位候选池的宽松入选线。
TRADE_ADAPTIVE_MIN_SCORE_BASE = 55

# ══════════════════════════════════════════════════════════════════
# 决策引擎参数
# ══════════════════════════════════════════════════════════════════
DECISION_BUY_THRESHOLD = 60      # 综合分 >= 60 触发买入（原65太高）
DECISION_SELL_THRESHOLD = 35     # 综合分 <= 35 触发卖出
DECISION_MIN_CONFIDENCE = 0.4    # 最低置信度
# 买入的技术面硬门槛：技术分是唯一由价量驱动的维度，舆情/情绪/ML 都可能在
# 与价格无关的情况下把综合分推过阈值。实测 2026-09-22~24 的 5 笔买入里 3 笔
# 技术分低于 58（41.9 / 52.1 / 54.3），其中 09-24 沪电股份的买入完全由
# 舆情分 65->78 触发，技术分全天锁死在 54.3 从未达标。
# 综合分是加权平均：价量维度低于门槛时，平均是被非价格维度拉上去的，
# 因此这里取与买入门槛同值（指令当前 min_score=58），要求技术面独立达标。
# 代价是交易频率下降；可用环境变量按需放宽。
DECISION_MIN_BUY_TECHNICAL = float(os.environ.get("DECISION_MIN_BUY_TECHNICAL", "58"))
# 信号价格漂移上限：信号按 ref_price（打分基准价）产生，实时价偏离超过该比例
# 则放弃本次下单。双向生效——上行是追高（实测 09-22 漫步者按 10.02 打分、
# 10.26 成交，白付 2.4%），下行意味着技术前提已经失效。0 表示关闭该保护。
MAX_SIGNAL_PRICE_DRIFT = float(os.environ.get("MAX_SIGNAL_PRICE_DRIFT", "0.03"))
# 单笔最低买入金额：避免最低佣金(5元)吃掉过小订单，但不得高于策略允许的最小仓位。
# 旧实现写死 5000 元，而熊市指令 max_weight=0.05 在 10 万资金下恰为 5000 元，
# 再乘任何低于 1 的系数都必然被拦截，导致熊市参数下永远无法开仓。
# 实际下限 = min(MIN_BUY_AMOUNT, 总资产 × MIN_BUY_ASSET_RATIO)。
MIN_BUY_AMOUNT = float(os.environ.get("MIN_BUY_AMOUNT", "3000"))
MIN_BUY_ASSET_RATIO = float(os.environ.get("MIN_BUY_ASSET_RATIO", "0.015"))
# ── 候选来源与 LLM 角色（docs/scoring-refactor-2026-11.md）──
# legacy: 旧选股器 + 六维加权分 + 技术分门槛 + LLM 逐只审批（默认，可回滚）
# style_pools: 收盘后风格池（style_shadow.db）+ 横截面因子分；LLM 只做风险否决
CANDIDATE_SOURCE = os.environ.get("CANDIDATE_SOURCE", "legacy").strip().lower()
if CANDIDATE_SOURCE not in ("legacy", "style_pools"):
    raise ValueError("CANDIDATE_SOURCE 只能是 legacy 或 style_pools")
# 参与实盘候选的风格池；强势趋势池回测显著为负，不进入。
STYLE_LIVE_STYLES = tuple(
    s.strip() for s in os.environ.get(
        "STYLE_LIVE_STYLES", "oversold_rebound,low_vol_defensive,factor_top").split(",") if s.strip()
)
STYLE_MIN_FACTOR_SCORE = float(os.environ.get("STYLE_MIN_FACTOR_SCORE", "0"))    # 因子分下限；回测只用入池口径，默认不另设门槛
STYLE_POSITION_WEIGHT = float(os.environ.get("STYLE_POSITION_WEIGHT", "0.05"))   # 单票固定目标仓位（不受熊市指令 max_weight 缩减）
STYLE_MAX_TOTAL_EXPOSURE = float(os.environ.get("STYLE_MAX_TOTAL_EXPOSURE", "0.60"))  # 股票总仓位上限
STYLE_HOLD_DAYS = int(os.environ.get("STYLE_HOLD_DAYS", "10"))                   # 初始持有期；之后由 data/style_allocation.json 自动调整
STYLE_MAX_DAILY_BUYS = int(os.environ.get("STYLE_MAX_DAILY_BUYS", "3"))          # 每个交易日最多新开仓数，分批建仓让到期日错开
STYLE_MAX_PER_INDUSTRY = int(os.environ.get("STYLE_MAX_PER_INDUSTRY", "3"))      # 同一行业（证监会分类）最多持有/入选只数；0 关闭。行业未知的股票不受限
STYLE_EXPOSURE_FLOOR = float(os.environ.get("STYLE_EXPOSURE_FLOOR", "0.20"))     # AI 日终指令可调的总仓位下限；上限为 STYLE_MAX_TOTAL_EXPOSURE
STYLE_STOP_COOLDOWN_DAYS = int(os.environ.get("STYLE_STOP_COOLDOWN_DAYS", "5"))  # 止损/移动止损卖出后 N 个交易日内不再买回同一只；0 关闭
STYLE_MAX_VETO_REVIEWS = int(os.environ.get("STYLE_MAX_VETO_REVIEWS", "6"))      # 每轮最多送 LLM 否决复核的候选数
STYLE_VETO_TIMEOUT = int(os.environ.get("STYLE_VETO_TIMEOUT", "60"))             # 单次否决复核超时(秒)
STYLE_AUTO_TUNE = os.environ.get("STYLE_AUTO_TUNE", "1") == "1"                  # 盘后按影子证据自动调风格名额/持有期
for _name, _value, _lo, _hi in (
    ("STYLE_MIN_FACTOR_SCORE", STYLE_MIN_FACTOR_SCORE, 0, 100),
    ("STYLE_POSITION_WEIGHT", STYLE_POSITION_WEIGHT, 0.005, 0.20),
    ("STYLE_MAX_TOTAL_EXPOSURE", STYLE_MAX_TOTAL_EXPOSURE, 0.0, 1.0),
    ("STYLE_EXPOSURE_FLOOR", STYLE_EXPOSURE_FLOOR, 0.0, 1.0),
):
    if not math.isfinite(_value) or not _lo <= _value <= _hi:
        raise ValueError(f"{_name} 必须在 [{_lo}, {_hi}] 内")
if STYLE_HOLD_DAYS < 1 or STYLE_MAX_DAILY_BUYS < 1 or STYLE_MAX_VETO_REVIEWS < 1 or STYLE_VETO_TIMEOUT < 5:
    raise ValueError("STYLE_HOLD_DAYS/STYLE_MAX_DAILY_BUYS/STYLE_MAX_VETO_REVIEWS 需≥1，STYLE_VETO_TIMEOUT 需≥5")
if STYLE_STOP_COOLDOWN_DAYS < 0 or STYLE_MAX_PER_INDUSTRY < 0:
    raise ValueError("STYLE_STOP_COOLDOWN_DAYS/STYLE_MAX_PER_INDUSTRY 需≥0")
# 同一交易日同一股票的 LLM HOLD 结论复用窗口(秒)；输入未实质变化时不重复调用。
# 只复用 HOLD，BUY/SELL 每次都重新判断。0 表示关闭复用。
LLM_HOLD_REUSE_SECONDS = int(os.environ.get("LLM_HOLD_REUSE_SECONDS", "3600"))
LLM_HOLD_REUSE_MAX_SCORE_DELTA = float(os.environ.get("LLM_HOLD_REUSE_MAX_SCORE_DELTA", "2"))

# ══════════════════════════════════════════════════════════════════
# 调度参数
# ══════════════════════════════════════════════════════════════════
REBALANCE_HOUR = 14              # 调仓时间：14:50
REBALANCE_MINUTE = 50

# ══════════════════════════════════════════════════════════════════
# AI交易员配置
# ══════════════════════════════════════════════════════════════════
USE_LLM_TRADER = True             # True=用LLM决策, False=用加权打分
USE_LLM_REGIME = True             # True=用LLM识别市场环境, False=用规则
BROKER_MODE = os.environ.get("BROKER_MODE", "paper").lower()  # paper=模拟盘, real=预留实盘适配器

# ══════════════════════════════════════════════════════════════════
# 选股混合模式配置
# ══════════════════════════════════════════════════════════════════
USE_LOW_POSITION = True           # 启用低位潜力股
LOW_POSITION_MODE = True          # 低位模式（关闭追高维度）
LIMIT_UP_SCORE_REDUCE = True      # 降低涨停板权重
LIMIT_UP_BASE_SCORE = 10          # 涨停板基础分（原40，现10）
LIMIT_UP_DAY_SCORE = 5            # 每连板加分（原15，现5）
LIMIT_UP_MAX_SCORE = 30           # 涨停板最高分（原80，现30）

# ══════════════════════════════════════════════════════════════════
# 自动盯盘配置
# ══════════════════════════════════════════════════════════════════
# 外部行情与模型服务在交易时段可能出现短暂拥塞。以下预算统一通过环境变量
# 覆盖，默认值为完整决策链路保留足够时间，同时仍保留超时降级保护。
MIMO_HTTP_TIMEOUT = int(os.environ.get("MIMO_HTTP_TIMEOUT", "90"))
MIMO_CONNECT_TIMEOUT = int(os.environ.get("MIMO_CONNECT_TIMEOUT", "15"))
BAOSTOCK_TIMEOUT = int(os.environ.get("BAOSTOCK_TIMEOUT", "75"))
FAST_SCAN_BUDGET_SECONDS = int(os.environ.get("FAST_SCAN_BUDGET_SECONDS", "480"))
FAST_SCAN_STOCK_PICK_TIMEOUT = int(os.environ.get("FAST_SCAN_STOCK_PICK_TIMEOUT", "90"))
FAST_SCAN_LLM_DECISION_TIMEOUT = int(os.environ.get("FAST_SCAN_LLM_DECISION_TIMEOUT", "90"))
FAST_SCAN_LLM_RESULT_TIMEOUT = int(os.environ.get("FAST_SCAN_LLM_RESULT_TIMEOUT", "150"))
FAST_SCAN_SELL_LLM_TIMEOUT = int(os.environ.get("FAST_SCAN_SELL_LLM_TIMEOUT", "90"))
AUTO_RESCUE_SCAN_BUDGET_SECONDS = int(os.environ.get("AUTO_RESCUE_SCAN_BUDGET_SECONDS", "360"))

AUTO_LOOP_INTERVAL = int(os.environ.get("AUTO_LOOP_INTERVAL", "60"))       # 自动盯盘主循环间隔(秒)
AUTO_SCAN_INTERVAL = int(os.environ.get("AUTO_SCAN_INTERVAL", "1800"))     # 盘中扫描间隔(秒)
AUTO_STOP_INTERVAL = int(os.environ.get("AUTO_STOP_INTERVAL", "60"))       # 止损巡检间隔(秒)
AUTO_REVIEW_AFTER = os.environ.get("AUTO_REVIEW_AFTER", "15:05")           # 收盘复盘最早时间
AUTO_NOTIFY_ENABLED = os.environ.get("AUTO_NOTIFY_ENABLED", "1") == "1"    # 自动盯盘关键动作通知
AUTO_WATCH_INTERVAL = int(os.environ.get("AUTO_WATCH_INTERVAL", "300"))    # 盘中轻量看盘间隔(秒)
AUTO_RESCUE_SCAN_INTERVAL = int(os.environ.get("AUTO_RESCUE_SCAN_INTERVAL", "900"))  # 救援扫描间隔(秒)
AUTO_WATCHLIST_TTL = int(os.environ.get("AUTO_WATCHLIST_TTL", "3600"))     # 观察池有效期(秒)
AUTO_RESCUE_MAX_TOPK = int(os.environ.get("AUTO_RESCUE_MAX_TOPK", "5"))    # 救援扫描最多关注TopK
AUTO_RESCUE_POSITION_SCALE = float(os.environ.get("AUTO_RESCUE_POSITION_SCALE", "0.4"))  # 救援小仓缩放

# ══════════════════════════════════════════════════════════════════
# 系统级风控参数
# ══════════════════════════════════════════════════════════════════
DAILY_LOSS_LIMIT = -0.05         # 单日亏损阈值 -5%（次日禁止开新仓）
CONSECUTIVE_LOSS_DAYS = 3        # 连续亏损天数阈值（触发降仓）
POSITION_REDUCE_RATIO = 0.5      # 降仓缩放系数（连亏后仓位降至50%）
# 连亏判定死区：日收益率绝对值低于此值视为持平，既不记亏损日也不累加连亏。
# 收盘估值存在取整噪声（实测出现过 -0.003% 即 -30 元的"亏损日"），
# 无死区时这些噪声会累积成虚假连亏并误触发半仓。
LOSS_STREAK_DEADZONE = float(os.environ.get("LOSS_STREAK_DEADZONE", "0.001"))  # 0.1%

# ══════════════════════════════════════════════════════════════════
# Vibe-Trading 研究层（外置 venv，进程隔离）
# ══════════════════════════════════════════════════════════════════
# vibe-trading-ai 安装在独立 venv（scripts/setup_vibe_trading.sh），主依赖树
# 不引入它。AlphaPilot 只通过 MCP 契约调用只读研究工具（因子库/IC 基准），
# 默认关闭；未安装或超时一律静默降级，不影响交易主链路。
VIBE_TRADING_ENABLED = os.environ.get("VIBE_TRADING_ENABLED", "0") == "1"
VIBE_PYTHON = os.environ.get("VIBE_PYTHON", "")  # vibe venv 解释器；空=按默认路径探测
VIBE_TOOL_TIMEOUT_SECONDS = int(os.environ.get("VIBE_TOOL_TIMEOUT_SECONDS", "900"))
VIBE_DATA_DIR = os.path.join(DATA_DIR, "vibe")   # 因子基准结果落盘目录（不入库不入git）

# ══════════════════════════════════════════════════════════════════
# Laya 影子决策（外置 venv 常驻服务，进程隔离）
# ══════════════════════════════════════════════════════════════════
# laya（Apache-2.0，非自回归类型化决策模型）安装在独立 venv
# （scripts/setup_laya.sh），以 127.0.0.1 HTTP 服务常热运行。
# 影子模式：只对 MiMo 已判断过的候选并行打分落库，不拦截交易流；
# 未启用/服务未起一律静默降级，不影响交易主链路。
LAYA_ENABLED = os.environ.get("LAYA_ENABLED", "0") == "1"
LAYA_BASE_URL = os.environ.get("LAYA_BASE_URL", "http://127.0.0.1:8642")
LAYA_TIMEOUT_SECONDS = int(os.environ.get("LAYA_TIMEOUT_SECONDS", "120"))
LAYA_DATA_DIR = os.path.join(DATA_DIR, "laya")   # 影子对照结果（不入库不入git）

# ══════════════════════════════════════════════════════════════════
# 可转债T+0策略配置
# ══════════════════════════════════════════════════════════════════
CB_MAX_PREMIUM = 0.30        # 最大溢价率30%
# 可转债止损：转债波动高于正股，-3% 低于其噪声带（实测万讯转债被同一 -3% 止损
# 连续触发 4 次、合计 -21,748，且从未有过一次盈利离场）。与正股口径对齐到 -6%。
CB_STOP_LOSS = float(os.environ.get("CB_STOP_LOSS", "-0.06"))
CB_SINGLE_POSITION = float(os.environ.get("CB_SINGLE_POSITION", "0.08"))    # 单只可转债试验仓位上限8%（避免20%超额单票风险）
CB_MIN_SCORE = 70            # 最低入选分数70
CB_T0_ENABLED = True         # 是否启用可转债T+0

