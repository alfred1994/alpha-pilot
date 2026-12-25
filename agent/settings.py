"""AI 交易员配置：全部来自环境变量，默认值即护栏默认值。"""
import math
import os
from dataclasses import dataclass
from typing import Mapping, Tuple

DEFAULT_AGENT_ID = "deepseek-flash"
DEFAULT_SCHEDULE = "09:35,10:05,10:35,11:05,13:05,13:35,14:05,14:35"


def _float(env: Mapping, key: str, default: float) -> float:
    try:
        value = float(env.get(key, default))
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必须是数字: {env.get(key)!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"{key} 必须是有限数值")
    return value


def _int(env: Mapping, key: str, default: int) -> int:
    return int(_float(env, key, default))


@dataclass(frozen=True)
class AgentSettings:
    agent_id: str = DEFAULT_AGENT_ID
    db_path: str = ""
    state_dir: str = ""            # 账户 JSON 备份 / 暂停开关 / 单实例锁
    initial_cash: float = 100_000.0
    model: str = ""
    enabled: bool = False
    # 护栏（只拒绝或裁剪，不替模型做决定）
    max_weight: float = 0.20       # 单票占总资产上限
    max_exposure: float = 1.00     # 总持仓市值占总资产上限
    max_industry: float = 0.40     # 单行业占总资产上限
    max_positions: int = 5
    min_amount: float = 2e7        # 20 日均成交额下限（元）；单笔最多约 2 万元，占比 ≤0.1%
    min_order_value: float = 5_000.0
    max_buys_per_day: int = 6
    max_turnover: float = 1.00     # 当日累计买入额 / 总资产
    daily_loss_halt: float = 0.06  # 当日亏损达此比例后禁止新买
    drawdown_cut: float = 0.15     # 距峰值回撤达此比例后，总仓位上限降为 drawdown_exposure
    drawdown_exposure: float = 0.50
    max_quote_age_seconds: int = 300
    # 节奏
    schedule: Tuple[str, ...] = tuple(DEFAULT_SCHEDULE.split(","))
    slot_grace_minutes: int = 20
    exit_check_seconds: int = 60
    debounce_minutes: int = 10
    trigger_index_pct: float = 1.0
    trigger_holding_pct: float = 4.0
    # 观察与模型
    candidate_cap: int = 60
    recent_decisions: int = 5
    llm_timeout: int = 180
    llm_max_tokens: int = 16000    # 推理过程也计入；一轮决策实测用到 7,400，给少了会只有推理、没有正文
    reflect_enabled: bool = True   # 收盘后每日复盘；AGENT_REFLECT=0 关闭（手册里已有的经验仍会进提示词）

    @classmethod
    def from_env(cls, env: Mapping = None) -> "AgentSettings":
        env = os.environ if env is None else env
        from config import DATA_DIR
        db_path = env.get("AGENT_DB") or os.path.join(DATA_DIR, "ai_agent.db")
        model = env.get("AGENT_LLM_MODEL") or env.get("DEEPSEEK_MODEL") or "deepseek-v4-flash"
        schedule = tuple(s.strip() for s in env.get("AGENT_SCHEDULE", DEFAULT_SCHEDULE).split(",") if s.strip())
        settings = cls(
            agent_id=env.get("AGENT_ID", DEFAULT_AGENT_ID).strip() or DEFAULT_AGENT_ID,
            db_path=os.path.abspath(db_path),
            state_dir=os.path.abspath(env.get("AGENT_STATE_DIR") or os.path.splitext(db_path)[0] + "_state"),
            initial_cash=_float(env, "AGENT_INITIAL_CASH", 100_000),
            model=model,
            enabled=str(env.get("AGENT_ENABLED", "0")).strip().lower() in ("1", "true", "yes", "on"),
            max_weight=_float(env, "AGENT_MAX_WEIGHT", 0.20),
            max_exposure=_float(env, "AGENT_MAX_EXPOSURE", 1.00),
            max_industry=_float(env, "AGENT_MAX_INDUSTRY", 0.40),
            max_positions=_int(env, "AGENT_MAX_POSITIONS", 5),
            min_amount=_float(env, "AGENT_MIN_AMOUNT", 2e7),
            min_order_value=_float(env, "AGENT_MIN_ORDER_VALUE", 5_000),
            max_buys_per_day=_int(env, "AGENT_MAX_BUYS_PER_DAY", 6),
            max_turnover=_float(env, "AGENT_MAX_TURNOVER", 1.00),
            daily_loss_halt=_float(env, "AGENT_DAILY_LOSS_HALT", 0.06),
            drawdown_cut=_float(env, "AGENT_DRAWDOWN_CUT", 0.15),
            drawdown_exposure=_float(env, "AGENT_DRAWDOWN_EXPOSURE", 0.50),
            max_quote_age_seconds=_int(env, "AGENT_MAX_QUOTE_AGE", 300),
            schedule=schedule,
            slot_grace_minutes=_int(env, "AGENT_SLOT_GRACE_MIN", 20),
            exit_check_seconds=_int(env, "AGENT_EXIT_CHECK_SECONDS", 60),
            debounce_minutes=_int(env, "AGENT_DEBOUNCE_MIN", 10),
            trigger_index_pct=_float(env, "AGENT_TRIGGER_INDEX_PCT", 1.0),
            trigger_holding_pct=_float(env, "AGENT_TRIGGER_HOLDING_PCT", 4.0),
            candidate_cap=_int(env, "AGENT_CANDIDATE_CAP", 60),
            recent_decisions=_int(env, "AGENT_RECENT_DECISIONS", 5),
            llm_timeout=_int(env, "AGENT_LLM_TIMEOUT", 180),
            llm_max_tokens=_int(env, "AGENT_LLM_MAX_TOKENS", 16000),
            reflect_enabled=str(env.get("AGENT_REFLECT", "1")).strip().lower() in ("1", "true", "yes", "on"),
        )
        settings.validate()
        return settings

    def validate(self):
        from config import MAX_SINGLE_PCT
        if not 0 < self.max_weight <= MAX_SINGLE_PCT:
            # 纸面账户引擎对单票硬限 MAX_SINGLE_PCT，护栏不得宣称更宽的上限
            raise ValueError(f"AGENT_MAX_WEIGHT 必须在 (0, {MAX_SINGLE_PCT}] 内")
        for name in ("max_exposure", "max_industry", "max_turnover", "drawdown_exposure"):
            if not 0 < getattr(self, name) <= 1.5:
                raise ValueError(f"{name} 超出合理范围")
        if self.initial_cash <= 0 or self.max_positions < 1 or not self.schedule:
            raise ValueError("AGENT_INITIAL_CASH / AGENT_MAX_POSITIONS / AGENT_SCHEDULE 非法")
        for slot in self.schedule:
            hh, mm = slot.split(":")
            if not (0 <= int(hh) < 24 and 0 <= int(mm) < 60):
                raise ValueError(f"AGENT_SCHEDULE 时间非法: {slot}")
