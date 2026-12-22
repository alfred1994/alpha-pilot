"""决策回合、退出计划执行、收盘快照与重启对账。

一轮决策 = 构建观察 → 问模型 → 解析 → 护栏 → 按系统行情撮合 → 记日志。
幂等：decision_id 唯一，同一 id 只会开始一次；订单以 (decision_id, code, side) 为键，
成交原因里带 AI[decision_id]，重启后可与账户成交记录对账，不会重复下单。
"""
import json
import logging
import os
import re
from typing import Callable, Dict, Optional

from agent import llm as llm_mod
from agent import observation, screen
from agent.guardrails import Fees, GuardCtx, evaluate, plan_of
from agent.market import MarketData
from agent.settings import AgentSettings
from agent.store import AgentStore
from execution.paper_account import PaperAccount

logger = logging.getLogger("agent.engine")


class _AccountWarnings(logging.Handler):
    """收集账户引擎在一次 buy/sell 调用内发出的 WARNING+ 日志（共享 PaperAccount 只写日志、不返回拒绝原因）。"""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _account_call(fn, *args, **kwargs):
    """调用 account.buy/sell，返回 (成交|None, 拒绝原因)；原因取该次调用最后一条账户层告警，无则回退到“见日志”。
    不改动共享 PaperAccount 的行为；处理器无论成败都会摘除。单线程，不加锁。"""
    handler, account_log = _AccountWarnings(), logging.getLogger("execution.account")
    account_log.addHandler(handler)
    try:
        trade = fn(*args, **kwargs)
    finally:
        account_log.removeHandler(handler)
    why = " ".join(handler.messages[-1].split())[:200] if handler.messages else ""
    return trade, f"账户引擎拒绝成交：{why}" if why else "账户引擎拒绝成交(见日志)"


class AgentPaperAccount(PaperAccount):
    """独立纸面账户；持仓数上限由 AGENT_MAX_POSITIONS 决定，不沿用规则账户的 MAX_POSITIONS。

    在本账户内支持对已持仓标的加仓（共享的 PaperAccount.buy 对已持仓直接拒绝，规则账户行为不变）：
    先让父类把这次买入当作新开仓撮合，持久化前（_persist_trade）再合并进原持仓，所以成交、现金、持久化仍是
    父类的同一事务。合并后按股数加权成本；加仓当日的新增股数记入 t1_lock，当日不可卖，原有股数不受影响。
    单票占比上限由护栏按加仓后占比强制。
    """
    max_positions = 10
    _adding = None   # 加仓进行中：{"code", "old"（原持仓副本）}

    def can_buy(self) -> bool:
        return self._adding is not None or self.position_count < self.max_positions

    def has_position(self, code: str) -> bool:
        return False if self._adding and self._adding["code"] == code else super().has_position(code)

    def buy(self, code: str, name: str, price: float, **kwargs):
        old = self.positions.get(code)
        if old is None:
            return super().buy(code, name, price, **kwargs)
        self._adding = {"code": code, "old": dict(old)}
        try:
            trade = super().buy(code, name, price, **kwargs)
        finally:
            self._adding = None
        if trade is None:
            self.positions[code] = old    # 父类持久化失败回滚时会 pop 该代码，这里恢复原持仓
        return trade

    def _persist_trade(self, trade: dict):
        add = self._adding
        if add and trade["action"] == "BUY":
            code, old, new = add["code"], add["old"], self.positions[add["code"]]
            shares = old["shares"] + new["shares"]
            lock = old.get("t1_lock") or {}
            self.positions[code] = {
                **old, "shares": shares, "cost": old["cost"] + new["cost"],
                "buy_price": (old["buy_price"] * old["shares"] + new["buy_price"] * new["shares"]) / shares,
                "current_price": new["current_price"], "price_updated_at": new["price_updated_at"],
                "highest_price": max(old.get("highest_price", 0), new["highest_price"]),
                "t1_lock": {"date": new["buy_date"], "shares": new["shares"] + (lock["shares"] if lock.get("date") == new["buy_date"] else 0)}}
        super()._persist_trade(trade)

    def get_sellable_shares(self, code: str, trade_date: str = None) -> int:
        sellable = super().get_sellable_shares(code, trade_date=trade_date)
        lock = (self.positions.get(code) or {}).get("t1_lock")
        day = self._normalize_trade_date(trade_date)
        return max(0, sellable - int(lock["shares"])) if sellable and lock and day and day <= lock["date"] else sellable


def assert_paper_mode(env: Dict = None):
    mode = str((env if env is not None else os.environ).get("BROKER_MODE", "paper")).lower()
    if mode != "paper":
        raise RuntimeError(f"AI 交易员只允许 BROKER_MODE=paper，当前 {mode!r}，拒绝运行")


def open_account(settings: AgentSettings) -> PaperAccount:
    os.makedirs(settings.state_dir, exist_ok=True)
    # filepath 决定风控状态目录（auto_control/circuit_breaker/system_risk），必须与规则账户隔离
    account = AgentPaperAccount(filepath=os.path.join(settings.state_dir, "paper_account.json"), db_path=settings.db_path)
    account.max_positions = settings.max_positions
    if not account.trades and not account.positions and account.initial_capital != settings.initial_cash:
        account.initial_capital = account.cash = settings.initial_cash
        account._save()
    return account


def default_fees() -> dict:
    from config import COMMISSION_RATE, PAPER_SLIPPAGE_RATE, STAMP_TAX_RATE
    return {"commission_rate": COMMISSION_RATE, "min_commission": 5.0, "stamp_tax_rate": STAMP_TAX_RATE,
            "slippage_rate": PAPER_SLIPPAGE_RATE}


def _stamp(now) -> str:
    return now.isoformat(timespec="seconds")


class AgentEngine:
    def __init__(self, settings: AgentSettings, *, market=None, llm: Callable = None, account=None,
                 store: AgentStore = None, dry_run: bool = False, env: Dict = None):
        assert_paper_mode(env)
        self.settings, self.dry_run = settings, dry_run
        self.store = store or AgentStore(settings.db_path, settings.agent_id)
        self.account = account or open_account(settings)
        self.market = market or MarketData(allow_stale=dry_run)
        self.llm = llm or llm_mod.call_model
        self.fees = default_fees()
        self._blocked_logged = set()

    # ── 决策回合 ─────────────────────────────────────────────────────
    def run_round(self, trigger: str, now, *, decision_id: str = None, session: str = "盘中") -> dict:
        s, store = self.settings, self.store
        today = now.strftime("%Y-%m-%d")
        decision_id = decision_id or f"{s.agent_id}:{now:%Y%m%d-%H%M%S}:{trigger}"
        if not store.begin_decision(decision_id, ts=_stamp(now), trade_date=today, trigger=trigger, dry_run=self.dry_run):
            logger.info("决策 %s 已存在，跳过（幂等）", decision_id)
            return {"decision_id": decision_id, "status": "skipped"}
        try:
            return self._run_round(decision_id, trigger, now, today, session)
        except Exception as exc:  # noqa: BLE001 - 单轮失败不能拖垮循环，也不产生任何成交
            logger.exception("决策回合异常 %s", decision_id)
            store.update_decision(decision_id, status="error", error=f"{type(exc).__name__}: {exc}"[:500])
            return {"decision_id": decision_id, "status": "error", "error": type(exc).__name__}

    def _run_round(self, decision_id: str, trigger: str, now, today: str, session: str) -> dict:
        s, store, account = self.settings, self.store, self.account
        obs = observation.build(s, self.market, account, store, now=now, trigger=trigger, session=session,
                                fees=self.fees, persist=not self.dry_run)
        screen_usage, screen_ms = self._screen(obs)
        prompt = observation.render(obs.data) + "\n\n" + llm_mod.OUTPUT_SPEC
        store.update_decision(decision_id, obs_hash=obs.digest, obs_snapshot=obs.data, model=s.model)
        res = self.llm(llm_mod.SYSTEM_PROMPT, prompt, model=s.model, timeout=s.llm_timeout, max_tokens=s.llm_max_tokens)
        usage = {k: ((res.get("usage") or {}).get(k) or 0) + (screen_usage.get(k) or 0) for k in ("prompt_tokens", "completion_tokens")}
        latency_ms = (res.get("latency_ms") or 0) + screen_ms          # 筛选 + 决策两次调用合计
        store.update_decision(decision_id, raw_response=res.get("content"), model=res.get("model") or s.model,
                              latency_ms=latency_ms, prompt_tokens=usage.get("prompt_tokens"),
                              completion_tokens=usage.get("completion_tokens"))
        parsed, dropped = llm_mod.parse_decision(res.get("content"))
        if parsed is None:
            error = res.get("error") or "; ".join(dropped)
            logger.warning("决策 %s 无有效输出，本轮不交易: %s", decision_id, error)
            store.update_decision(decision_id, status="no_trade", error=error[:500])
            return {"decision_id": decision_id, "status": "no_trade", "error": error, "prompt": prompt,
                    "raw_response": res.get("content")}

        codes = list(dict.fromkeys(list(account.positions) + [a["code"] for a in parsed["actions"]]))
        quotes = self.market.quotes(codes, now=now)          # 模型思考期间行情会变，执行前重取
        hist = {**obs.hist, **self.market.history([c for c in codes if c not in obs.hist])}
        industries = {**obs.industries, **self.market.industries([c for c in codes if c not in obs.industries])}
        prices = {c: quotes[c]["price"] for c in account.positions if c in quotes}
        acc = obs.data["account"]
        equity = account.total_assets(prices)
        stats = store.day_order_stats(today)
        ctx = GuardCtx(
            total_assets=equity, cash=account.cash, day_open_equity=acc["day_open_equity"], peak_equity=max(acc["peak_equity"], equity),
            holdings={c: {"shares": p["shares"], "sellable": account.get_sellable_shares(c, trade_date=today),
                          "price": prices.get(c) or p.get("current_price") or p["buy_price"], "industry": industries.get(c, "")}
                      for c, p in account.positions.items()},
            info={c: {**q, "avg_amount20": (hist.get(c) or {}).get("avg_amount20"), "industry": industries.get(c, "")}
                  for c, q in quotes.items()},
            buys_today=stats["buys"], buy_amount_today=stats["buy_amount"], fees=Fees(**self.fees))
        guard = evaluate(parsed["actions"], ctx, s)

        for alert in guard.alerts:
            if not store.has_event_on(alert["kind"], today):
                store.add_event(alert["kind"], alert, _stamp(now))
                logger.warning("护栏告警 %s: %s", alert["kind"], alert)
        for rej in guard.rejections:
            store.record_rejection(decision_id, rej.code, rej.side, ts=_stamp(now), name=(quotes.get(rej.code) or {}).get("name"),
                                   requested=rej.requested, status="rejected", reason=rej.reason)
        filled = [self._execute(decision_id, order, quotes, prices, now, today) for order in guard.orders]
        for code, plan in guard.plan_updates.items():
            if not self.dry_run:
                self._merge_plan(code, plan, decision_id, now)
        result = {
            "market_view": parsed["market_view"], "plan": parsed["plan"], "parse_dropped": dropped,
            "orders": [{"code": o.code, "side": o.side, "shares": o.shares, "notes": o.notes, "status": f} for o, f in zip(guard.orders, filled)],
            "rejections": [{"code": r.code, "side": r.side, "reason": r.reason} for r in guard.rejections],
            "plan_updates": list(guard.plan_updates), "alerts": guard.alerts,
        }
        store.update_decision(decision_id, status="done", parsed=parsed, guard_result=result)
        return {"decision_id": decision_id, "status": "done", "prompt": prompt, "raw_response": res.get("content"),
                "latency_ms": latency_ms, "usage": usage, "screen": obs.data["screen"], **result}

    def _screen(self, obs) -> tuple:
        """第一步调用：模型自己定筛选条件，在全市场执行后写入 obs.data；失败用中性默认筛选，不影响本轮决策。"""
        s = self.settings
        res = self.llm(llm_mod.SYSTEM_PROMPT, observation.render(obs.data) + "\n\n" + screen.SCREEN_SPEC, model=s.model,
                       timeout=min(s.llm_timeout, 60), max_tokens=s.llm_max_tokens)
        screens, codes, dropped = screen.parse_screens(res.get("content"))
        obs.data["candidates"], meta = screen.select(obs.rows, screens, codes, s.candidate_cap)
        obs.data["screen"] = {**meta, "dropped": dropped, "error": res.get("error")}
        if meta["fallback"]:
            logger.warning("模型筛选无可用结果，使用默认筛选: %s", res.get("error") or dropped or "零命中")
        return res.get("usage") or {}, res.get("latency_ms") or 0

    def _execute(self, decision_id: str, order, quotes: Dict[str, dict], prices: Dict[str, float], now, today: str) -> str:
        store, account = self.store, self.account
        quote = quotes[order.code]
        reason = "；".join(order.notes)
        if not store.begin_order(decision_id, order.code, order.side, ts=_stamp(now), name=order.name, requested=order.requested,
                                 shares=order.shares, price=order.ref_price, reason=reason):
            return "duplicate"
        if self.dry_run:
            store.finish_order(decision_id, order.code, order.side, status="dry_run")
            return "dry_run"
        tag = f"AI[{decision_id}] {order.side} {order.code}: {order.requested.get('thesis', '')[:60]}"
        if order.side == "buy":
            trade, why = _account_call(account.buy, order.code, order.name, quote["price"], shares=order.shares, reason=tag,
                                       trade_date=today, prices=prices, quote=quote)
        else:
            trade, why = _account_call(account.sell, order.code, quote["price"], shares=order.shares, reason=tag, trade_date=today,
                                       quote=quote)
        if not trade:
            store.finish_order(decision_id, order.code, order.side, status="failed", reason=f"{why}；{reason}".strip("；"))
            return "failed"
        store.finish_order(decision_id, order.code, order.side, status="filled", shares=trade["shares"], price=trade["price"],
                           amount=trade["amount"], pnl_pct=trade.get("pnl_pct"))
        if order.side == "buy":
            prices[order.code] = quote["price"]
            self._merge_plan(order.code, order.plan, decision_id, now)
        elif order.code not in account.positions:
            store.delete_plan(order.code)
        return "filled"

    def _merge_plan(self, code: str, plan: dict, decision_id: str, now):
        """新计划只覆盖模型这次明确给出的字段，没给的保留旧值。"""
        old = self.store.plans().get(code) or {}
        merged = {"stop_loss_price": old.get("stop_loss"), "take_profit_price": old.get("take_profit"),
                  "invalidation": old.get("invalidation"), "thesis": old.get("thesis"),
                  "horizon_days": old.get("horizon_days"), "confidence": old.get("confidence")}
        merged.update({k: v for k, v in plan.items() if v not in (None, "")})
        self.store.upsert_plan(code, merged, decision_id, _stamp(now))

    # ── 退出计划：每个 tick 机械检查 ───────────────────────────────────
    def check_exit_plans(self, now, quotes: Dict[str, dict] = None) -> list:
        store, account = self.store, self.account
        plans = store.plans()
        held = [c for c in account.positions if c in plans]
        if not held:
            return []
        today = now.strftime("%Y-%m-%d")
        quotes = quotes if quotes is not None else self.market.quotes(held, now=now)
        executed = []
        for code in held:
            plan, q = plans[code], quotes.get(code)
            if not q or not q.get("quote_ok"):
                continue
            price = q["price"]
            kind = ("stop_loss" if plan.get("stop_loss") and price <= plan["stop_loss"]
                    else "take_profit" if plan.get("take_profit") and price >= plan["take_profit"] else None)
            if not kind:
                continue
            sellable = account.get_sellable_shares(code, trade_date=today)
            blocked = ("T+1 当日买入不可卖" if sellable <= 0 else
                       "跌停无法卖出" if observation.limit_state(q) == "跌停" else None)
            if blocked:
                if (code, kind, today) not in self._blocked_logged:
                    self._blocked_logged.add((code, kind, today))
                    logger.warning("退出计划触发但暂不可执行 %s %s: %s", code, kind, blocked)
                continue
            decision_id = f"exit:{today}:{code}:{kind}"
            order_name = account.positions[code].get("name") or code
            if not store.begin_order(decision_id, code, "sell", ts=_stamp(now), name=order_name, requested=dict(plan),
                                     shares=sellable, price=price, reason=f"退出计划 {kind}"):
                continue
            trade, why = _account_call(account.sell, code, price, shares=sellable, reason=f"AI[{decision_id}] exit-plan {kind}",
                                       trade_date=today, quote=q)
            if not trade:
                store.finish_order(decision_id, code, "sell", status="failed", reason=f"退出计划 {kind}：{why}")
                continue
            store.finish_order(decision_id, code, "sell", status="filled", shares=trade["shares"], price=trade["price"],
                               amount=trade["amount"], pnl_pct=trade.get("pnl_pct"))
            if code not in account.positions:
                store.delete_plan(code)
            event = {"code": code, "kind": kind, "trigger_price": price, "price": trade["price"], "shares": trade["shares"],
                     "pnl_pct": trade.get("pnl_pct"), "plan_stop": plan.get("stop_loss"), "plan_target": plan.get("take_profit")}
            store.add_event("exit_plan_executed", event, _stamp(now))
            logger.info("exit plan executed: %s", event)
            executed.append(event)
        return executed

    # ── 收盘快照 ──────────────────────────────────────────────────────
    def close_snapshot(self, now) -> dict:
        account, store = self.account, self.store
        date = now.strftime("%Y-%m-%d")
        quotes = self.market.quotes(list(account.positions), now=now)
        prices = {c: quotes[c]["price"] for c in account.positions if c in quotes}
        for code, price in prices.items():
            account.update_price(code, price)
        equity, mv = account.total_assets(prices), account.market_value(prices)
        snap = {"total_assets": equity, "cash": account.cash, "exposure": mv / equity if equity else 0,
                "position_count": len(account.positions),
                "hs300_close": (self.market.index_quotes(now=now).get("hs300") or {}).get("price"),
                "rule_total_assets": self.market.rule_total_assets(date), "created_at": _stamp(now)}
        store.upsert_snapshot(date, **snap)
        return {"date": date, **snap}

    # ── 重启对账 ──────────────────────────────────────────────────────
    def reconcile(self, now) -> dict:
        """进程崩溃可能留下 started 决策与 submitted 订单：按账户成交记录补齐或作废，绝不重放。"""
        store = self.store
        trades = {}
        for t in self.account.trades:
            m = re.search(r"AI\[(.+?)\]", str(t.get("reason") or ""))
            if m:
                trades[(m.group(1), str(t.get("code")), str(t.get("action")).lower())] = t
        fixed = {"orders_filled": 0, "orders_voided": 0}
        for order in store.pending_orders():
            t = trades.get((order["decision_id"], order["code"], order["side"]))
            if t:
                store.finish_order(order["decision_id"], order["code"], order["side"], status="filled", shares=t.get("shares"),
                                   price=t.get("price"), amount=t.get("amount"), pnl_pct=t.get("pnl_pct"))
                if order["side"] == "buy" and order["code"] in self.account.positions:   # 崩溃时可能还没写退出计划
                    requested = json.loads(order["requested"] or "{}")
                    self._merge_plan(order["code"], plan_of(requested, float(t["price"]), []), order["decision_id"], now)
                fixed["orders_filled"] += 1
            else:
                store.finish_order(order["decision_id"], order["code"], order["side"], status="failed", reason="进程中断，未发现成交")
                fixed["orders_voided"] += 1
        store._run("UPDATE agent_decisions SET status='interrupted' WHERE agent_id=? AND status='started'", (self.settings.agent_id,))
        return fixed
