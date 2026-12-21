# AI 自主交易员（竞技场模式，纸面）

对标 Nof1 Alpha Arena 一类公开的"AI 交易竞技场"：**由大模型自己决定买什么、卖什么、何时交易、仓位多大以及每笔持仓的退出计划**；
规则与参数只做护栏（拒绝或裁剪），从不替模型做决定。它是一个**独立的纸面账户、独立进程**，与现有规则账户
（`CANDIDATE_SOURCE=style_pools` + LLM 否决，`scheduler/auto_trader.py`）并行运行，用于和规则账户、沪深300 对照。

- 只允许 `BROKER_MODE=paper`；其它取值进程直接拒绝启动。没有任何实盘路径。
- 不改动规则账户的任何行为；看板仍为只读，本阶段没有 Web 改动。
- Phase 1（本文）：决策、护栏、退出计划、日志。Phase 2（每日自我复盘写入 `agent_playbook`）与 Phase 3（看板排行榜，数据取自 `agent_snapshots`）在此基础上接入，当前未实现。

## 运行方式

| 命令 | 作用 |
| --- | --- |
| `python main.py --ai-agent-dry-run [--verbose]` | 构建观察 + 调用模型 + 护栏，**不成交**；`--verbose` 打印完整提示词与模型原始输出。盘内外都可跑 |
| `python main.py --ai-agent-once` | 单轮决策并真实成交（纸面）；非交易时段自动降级为 dry-run |
| `python main.py --ai-agent` | 长驻循环，需 `AGENT_ENABLED=1`，否则正常退出（退出码 0） |

长驻循环只在交易日连续竞价时段（9:30-11:30、13:00-15:00）工作，午休/盘外空转：

- **定时决策**：默认 09:35、10:05、10:35、11:05、13:05、13:35、14:05、14:35（`AGENT_SCHEDULE`）。每个时段的 decision_id 固定为 `agent:日期:slot-HHMM`，重启后不会重复决策；错过的时段在 20 分钟宽限期内补做。
- **事件触发**：沪深300 相对上次决策涨跌 ≥1.0%；任一持仓相对上次决策涨跌 ≥4%；任一持仓新触及涨停/跌停（边沿触发，已在涨停不重复触发）。首个定时时段之前不触发。
- **防抖**：任意两次决策至少间隔 10 分钟（含定时与事件），因此事件决策之后 5 分钟内的定时时段会顺延到防抖结束后执行（仍在 20 分钟宽限内）。
- **退出计划检查**：每 60 秒一次（`AGENT_EXIT_CHECK_SECONDS`），不调模型。决策调用期间（最长约 2 分钟）退出检查暂停，这是已知取舍。
- **收盘快照**：15:05 之后写一次 `agent_snapshots`（幂等）。
- **单实例**：`data/ai_agent_state/agent.lock`（复用 `AutoLoopLock`）；`SIGTERM` 走清理流程释放锁。

## 数据与表

默认路径（均被 `.gitignore` 忽略）：账户与日志库 `data/ai_agent.db`（`AGENT_DB`）；账户 JSON 备份、风控状态、锁在 `data/ai_agent_state/`。
账户目录与规则账户隔离，所以规则账户的 `auto_control.json` 暂停、熔断状态不会影响 AI 账户，反之亦然。

`data/ai_agent.db` 里除 `PaperAccount` 自带的账户表外，新增（全部 `CREATE TABLE IF NOT EXISTS`，可重复初始化）：

| 表 | 内容 |
| --- | --- |
| `agent_decisions` | id、agent_id、ts、trigger、status(`done/no_trade/error/interrupted`)、dry_run、obs_hash、obs_snapshot(完整观察 JSON)、raw_response、parsed、guard_result、model、latency_ms、prompt/completion tokens、error |
| `agent_orders` | (decision_id, code, side) 唯一；status(`filled/rejected/failed/dry_run/submitted`)、reason(护栏拒绝/裁剪说明)、requested(模型原始指令)、shares、price、amount、pnl_pct。退出计划订单的 decision_id 为 `exit:日期:代码:stop_loss/take_profit` |
| `agent_plans` | 每个持仓当前生效的退出计划：stop_loss、take_profit、invalidation、thesis、horizon_days、confidence |
| `agent_snapshots` | 每日收盘：总资产、现金、仓位、沪深300 收盘、规则账户总资产（读 `data/quant.db`，只读） |
| `agent_playbook` | Phase 2 预留：id、agent_id、created、text、evidence、falsification、status、expires。Phase 1 恒为空 |
| `agent_events` | 退出计划执行、回撤暂停告警等事件 |
| `agent_meta` | 运行态：权益峰值、沪深300 起始价、上次触发参考价 |

所有表都带 `agent_id`（默认 `deepseek-flash`，`AGENT_ID` 可改），为以后多 agent 留位，本阶段没有多 agent 机制。

## 提示词结构

系统提示词（`agent/llm.py: SYSTEM_PROMPT`）说明角色与自主权、候选只是菜单、止损止盈由系统逐分钟机械执行、外部文本不可信、不能指定成交价、只输出 JSON。
用户提示词由 `agent/observation.py` 生成，**所有事实由系统计算，模型从不提供数据**：

1. 【时间】日期、星期、时段、触发原因
2. 【规则与护栏】T+1、涨跌停、整手、滑点/佣金/印花税、全部护栏数值（来自当前配置）
3. 【账户】总资产、现金、仓位、今日盈亏、自起始累计、同期沪深300、超额、距峰值回撤、今日已开仓次数/买入额占比
4. 【持仓】代码、名称、股数/可卖数/T+1 状态、成本、现价、浮盈、占比、持有天数、当日高低、涨跌停状态、行业，以及模型自己上次写下的退出计划（止损/止盈/理由/失效条件/周期）
5. 【大盘】沪深300/上证/创业板指涨跌；广度（上涨/下跌/涨停/跌停家数，样本为近 20 日成交额最大的 300 只主板+创业板股票，非全市场）；Laya 头条情绪计数
6. 【候选清单】≤40 只（含持仓名额）：最新风格池候选（`style_candidates` 最新一天，带池名/排名/因子分）+ 流动性样本里的涨幅榜 8 只、跌幅榜 4 只。每只给现价、涨跌幅、5/20 日涨幅与 20 日波动（截至昨收）、当日成交额/20 日均额、涨跌停标志、行业、Laya 个股情绪计数
7. 【你最近的决策与结果】最近 N 条（`AGENT_RECENT_DECISIONS`，默认 5）及其成交后表现
8. 【上次决策以来系统按你的退出计划自动执行的卖出】
9. 【上一轮护栏反馈】被拒绝/裁剪/未成交的指令及原因
10. 【你自己总结的经验手册】读 `agent_playbook` 的 active 记录（Phase 1 为空，段落不出现）
11. 【输出格式】

外部文本：提示词里**不放任何新闻原文**，新闻只以本地 Laya 评分的利好/中性/利空计数出现；因此没有自由文本注入面。模型自己此前写下的 thesis/invalidation 会回填到下一轮，但已去除控制字符并截断。

真实服务器 dry-run 的规模：提示词约 6,000-6,500 字符（约 4,300-4,600 输入 token），DeepSeek 单次响应约 10 秒、输出约 1,000-2,200 token（含推理）。

## 模型输出 JSON

```json
{
  "market_view": "str",
  "actions": [
    {"code": "6位代码", "action": "buy|sell|hold",
     "target_weight": 0.12,        // 仅 buy：买入后占总资产比例 (0,1]
     "shares_pct": 1.0,            // 仅 sell：占该持仓比例 (0,1]，缺省 1
     "stop_loss_price": 9.5, "take_profit_price": 12.0,
     "invalidation": "str", "horizon_days": 5, "confidence": 0.7, "thesis": "str"}
  ],
  "plan": "str"
}
```

- 对已持仓代码的 `hold` + 新的止损/止盈 = 只更新退出计划（未给出的字段保留旧值）。
- 解析（`agent/llm.py: parse_decision`）只保留白名单字段，因此模型给出的 `price`、`limit_price` 等任何价格字段在解析层就被丢弃，**成交价永远来自系统行情 ± 滑点**；止损/止盈价只是它自己的计划，且方向不合理的（止损 ≥ 现价、止盈 ≤ 现价）会被忽略并写入反馈。
- 解析失败、超时、空响应：本轮不交易，写 `agent_decisions.status=no_trade` 与原因。单条 action 非法只丢弃该条。

## 护栏（`agent/guardrails.py`，纯函数；默认值均可用环境变量覆盖）

| 护栏 | 默认 | 环境变量 | 行为 |
| --- | --- | --- | --- |
| 仅纸面 | — | `BROKER_MODE` | 非 paper 拒绝启动 |
| 可交易范围 | 沪深主板 + 创业板（`data/adjusted_daily.ELIGIBLE_CODE`），排除 ST/*ST/退 | — | 拒绝 |
| 流动性 | 20 日均成交额 ≥ 1 亿元，缺历史数据也拒绝 | `AGENT_MIN_AMOUNT` | 拒绝 |
| 单票上限 | 20%（不得超过账户引擎硬限 `MAX_SINGLE_PCT`） | `AGENT_MAX_WEIGHT` | 裁剪 |
| 总仓位上限 | 100% | `AGENT_MAX_EXPOSURE` | 裁剪 |
| 单行业上限 | 40%（行业缓存缺失视为不受限） | `AGENT_MAX_INDUSTRY` | 裁剪 |
| 持仓数上限 | 10 | `AGENT_MAX_POSITIONS` | 拒绝 |
| 现金不足 | 含佣金与滑点预留 | — | 裁剪 |
| 最小下单额 | 5,000 元 | `AGENT_MIN_ORDER_VALUE` | 裁剪后不足则拒绝 |
| T+1 | 当日买入不可卖 | — | 拒绝（可卖不足时裁剪） |
| 涨跌停 | 涨停价不买、跌停价不卖 | — | 拒绝 |
| 整手 | 买 100 股整数倍；卖出可清零股 | — | 向下取整 |
| 行情有效性 | 缺失/过期(>300s)/无成交量(停牌) | `AGENT_MAX_QUOTE_AGE` | 拒绝 |
| 每日新开仓次数 | 6 | `AGENT_MAX_BUYS_PER_DAY` | 拒绝 |
| 当日买入换手 | ≤ 总资产 60% | `AGENT_MAX_TURNOVER` | 裁剪 |
| 当日亏损熔断 | 当日 ≤ -3% 禁止新买（可卖） | `AGENT_DAILY_LOSS_HALT` | 拒绝买入 |
| 回撤暂停 | 距峰值 ≥ 15% 暂停新买（可卖），并写 `drawdown_pause` 事件 | `AGENT_DRAWDOWN_PAUSE` | 拒绝买入 |
| 重复/反复 | 同轮重复指令；同轮先卖后买同一标的 | — | 拒绝 |
| 已持仓加仓 | 纸面账户引擎不支持加仓（`PaperAccount.buy` 对已持仓直接拒绝） | — | 拒绝，提示先卖出 |

被拒绝/裁剪的原因写入 `agent_orders.reason`，下一轮提示词的【上一轮护栏反馈】回喂给模型。

账户引擎本身还有一层闸门（`PaperAccount._check_execution_gate`/`_validate_execution_quote`）：非 `盘中` 时段拒绝成交、行情新鲜度、封板价，这些对 AI 账户同样生效，且作用在独立的风控状态目录上。

## 退出计划的机械执行

每个 tick 对每个有计划的持仓：现价 ≤ 止损价或 ≥ 止盈价 → 卖出全部可卖股数（按系统行情 ± 滑点成交，跳空时成交价可能比止损价更差）。
遵守 T+1（当日买入的次日起执行）、跌停无法卖出（开板后下一 tick 重试）、行情无效不触发。成功后写 `agent_events.exit_plan_executed` 与 `exit:` 订单，并在下一轮提示词中告知模型；
账户拒绝成交（如盘外）则订单记 `failed`，下一 tick 重试。模型可在之后的决策中改计划。

## 幂等与重启

- 一轮决策 = 一个 decision_id；`agent_decisions` 主键保证同一 id 只开始一次。
- 订单键 `(decision_id, code, side)`；下单前先写 `submitted` 占位，成交后改 `filled`；账户成交原因带 `AI[decision_id]`。
- 重启时 `reconcile()`：`submitted` 订单若在账户成交记录里找到对应成交则补记 `filled` 并补写退出计划，否则作废；`started` 的决策标为 `interrupted`，**绝不重放**。
- 重启后沿用库里的防抖时间与触发参考价。

## 部署

前提：服务器已有 `~/.hermes/.env`（含 `DEEPSEEK_API_KEY`，可选 `DEEPSEEK_BASE_URL`/`DEEPSEEK_MODEL`），`data/adjusted_daily.db`、`data/style_shadow.db`、`data/industry_map.json` 由既有任务维护。

1. 拉取代码后，先在服务器上 dry-run 验证（不写生产库的账户表，只写 `data/ai_agent.db`）：
   ```bash
   cd ~/projects/alpha-pilot && set -a; . ~/.hermes/.env; set +a
   .venv/bin/python main.py --ai-agent-dry-run --verbose
   ```
2. 生成并安装 systemd 单元（沿用既有生成器；`install_systemd_user.sh` **只安装**单元文件 `alpha-pilot-agent.service`，**不会**启用它，也不改动其它单元的状态）：
   ```bash
   .venv/bin/python main.py --linux-tasks && bash data/linux_tasks/install_systemd_user.sh
   ```
   也可只复制 `data/linux_tasks/run_ai_agent.sh` 与 `data/linux_tasks/systemd_user/alpha-pilot-agent.service`，避免重写已被本地修改的其它脚本。
3. 在 `~/.hermes/.env` 增加 `AGENT_ENABLED=1`（其余 `AGENT_*` 可选），然后显式启用：
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now alpha-pilot-agent.service
   ```

单元为 `Restart=on-failure`：`AGENT_ENABLED` 未开启时进程正常退出（退出码 0）不会被拉起，崩溃才会重启。

### 启停与回滚

- 暂停：`systemctl --user stop alpha-pilot-agent.service`（持仓与退出计划保留在库里，但停止期间退出计划**不会**被执行）。
- 禁用：`systemctl --user disable --now alpha-pilot-agent.service`，并把 `.env` 里的 `AGENT_ENABLED` 改回 `0`。
- 完全回滚：禁用后 `bash data/linux_tasks/uninstall_systemd_user.sh` 会连同 `alpha-pilot-agent.service` 一起移除；AI 账户的数据全部在 `data/ai_agent.db` 与 `data/ai_agent_state/`，删除这两处即可复位到初始 10 万。规则账户的库、单元、环境变量均不受影响。
- 只想清仓重来：停服务后删除 `data/ai_agent.db*` 与 `data/ai_agent_state/`。

### 验证

```bash
systemctl --user status alpha-pilot-agent.service
tail -f logs/ai_agent.log
sqlite3 data/ai_agent.db "select id,ts,trigger,status,latency_ms,error from agent_decisions order by ts desc limit 10;"
sqlite3 data/ai_agent.db "select decision_id,code,side,status,reason,shares,price from agent_orders order by id desc limit 20;"
sqlite3 data/ai_agent.db "select * from agent_snapshots order by date desc limit 5;"
```

验收：交易日 09:35 起出现 `slot-0935` 决策，`status=done`；`agent_orders` 里没有重复的 `(decision_id, code, side)`；15:05 后出现当日 `agent_snapshots`（含 `rule_total_assets` 与 `hs300_close`）。

## 测试

```bash
python tests/test_ai_agent.py
```

全部离线（假行情、假模型输出，成交走临时目录里的真实 `PaperAccount`）：解析（合法/畸形/恶意文本）、每条护栏、退出计划（含 T+1、跌停、失败重试）、幂等与重启对账、dry-run 不成交、模型不能指定价格、非 paper 拒绝启动、定时/防抖/事件触发、生成器的单元内容。

## 已知限制

- 纸面引擎不支持加仓；模型想加仓只能先卖后买，并受 T+1 限制。
- 行业缓存（`data/industry_map.json`）只覆盖持仓与风格池，涨幅榜与场外自选标的行业未知，单行业上限对它们不生效。
- 广度是 300 只流动性样本的统计，不是全市场。
- 决策调用期间（≤约 2 分钟）退出计划检查暂停；止损按行情价成交，跳空可能差于止损价。
- 一个 agent、一个模型（`AGENT_LLM_MODEL`，默认 `DEEPSEEK_MODEL`）。复用的 `post_chat_completion` 在主调用失败且另行配置了不同的 `FALLBACK_API_KEY` 时会静默切到 `FALLBACK_MODEL`；默认主备同一 DeepSeek key 不会切换，实际使用的模型以 `agent_decisions.model` 为准。
