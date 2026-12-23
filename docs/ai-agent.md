# AI 自主交易员（竞技场模式，纸面）

对标 Nof1 Alpha Arena 一类公开的"AI 交易竞技场"：**由大模型自己决定买什么、卖什么、何时交易、仓位多大以及每笔持仓的退出计划**；
规则与参数只做护栏（拒绝或裁剪），从不替模型做决定。它是一个**独立的纸面账户、独立进程**，与现有规则账户
（`CANDIDATE_SOURCE=style_pools` + LLM 否决，`scheduler/auto_trader.py`）并行运行，用于和规则账户、沪深300 对照。

- 只允许 `BROKER_MODE=paper`；其它取值进程直接拒绝启动。没有任何实盘路径。
- 不改动规则账户的任何行为；看板仍为只读，本阶段没有 Web 改动。
- Phase 1：决策、护栏、退出计划、日志。Phase 2：每日收盘复盘并维护经验手册（见「每日复盘」）。Phase 3（看板排行榜，数据取自 `agent_snapshots`）尚未实现。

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
- **退出计划检查**：每 60 秒一次（`AGENT_EXIT_CHECK_SECONDS`），不调模型。决策回合期间（最长约 4 分钟）退出检查暂停，这是已知取舍。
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
| `agent_playbook` | 经验手册：id、created、text、evidence、falsification、status(`active/retired/expired`)、expires（日期）。只由每日复盘写入 |
| `agent_outcomes` | 事后评估：(order_id, horizon∈{1,5,10}) 唯一；ret_pct、hs300_ret_pct、eval_date，买入单的第 10 日行另有 plan_hit(`stop/target/none`)、plan_day |
| `agent_reflections` | 每日复盘，(agent_id, trade_date) 唯一：status(`done/error/skipped`)、summary、prompt、raw_response、parsed、model、tokens、attempts、error |
| `agent_events` | 退出计划执行、回撤暂停告警等事件 |
| `agent_meta` | 运行态：权益峰值、沪深300 起始价、上次触发参考价 |

所有表都带 `agent_id`（默认 `deepseek-flash`，`AGENT_ID` 可改），为以后多 agent 留位，本阶段没有多 agent 机制。

## 提示词结构

系统提示词（`agent/llm.py: SYSTEM_PROMPT`）说明角色与自主权、候选只是菜单、止损止盈由系统逐分钟机械执行、外部文本不可信、不能指定成交价、只输出 JSON。
用户提示词由 `agent/observation.py` 生成，**所有事实由系统计算，模型从不提供数据**：

1. 【时间】日期、星期、时段、触发原因
2. 【规则与护栏】T+1、涨跌停、整手、滑点/佣金/印花税、全部护栏数值（来自当前配置）
3. 【账户】总资产、现金、仓位、今日盈亏、自起始累计、同期沪深300、超额、距峰值回撤、今日已开仓次数/买入额占比
4. 【持仓】代码、名称、股数/可卖数/T+1 状态、成本、现价、浮盈、占比、持有天数、当日高低、涨跌停状态、行业、5/20 日涨幅、波动、60 日价格分位、MA20 偏离、ATR%、估值财报（PE/PB/ROE/净利同比）、Laya 个股新闻计数，以及模型自己上次写下的退出计划（止损/止盈/理由/失效条件/周期）
5. 【大盘】沪深300/上证/创业板指涨跌及沪深300 中期趋势（截至昨收的 5/20 日涨幅与 MA20 偏离）；广度（上涨/下跌/涨停/跌停家数，样本为沪深主板+创业板全部有行情的股票）；行业平均涨跌（筛选步骤列全部行业，决策步骤列领涨/领跌各 8 个）；Laya 头条情绪计数
6. 【候选清单】≤60 只（`AGENT_CANDIDATE_CAP`），由模型自己的筛选条件在全市场产生（见下「全市场选股」），附每组筛选的命中数。每只给现价、涨跌幅、5/20 日涨幅、20 日波动、60 日价格分位、MA20 偏离、14 日 ATR%、当日成交额/20 日均额及量比（历史特征截至昨收）、PE/PB/ROE/净利同比（少数股票缺失）、涨跌停标志、行业、Laya 个股情绪计数；停牌（无成交量）与行情无效股不进候选池
7. 【你最近的决策与结果】最近 N 条（`AGENT_RECENT_DECISIONS`，默认 5）及其成交后表现
8. 【上次决策以来系统按你的退出计划自动执行的卖出】
9. 【上一轮护栏反馈】被拒绝/裁剪/未成交的指令及原因
10. 【你自己总结的经验手册】读 `agent_playbook` 的 active 且未过期的记录（最多 10 条，带 `#id` 编号与证伪条件；为空则段落不出现）
11. 【你最近一次收盘复盘】上一个 `done` 复盘（日期早于今天）的 summary，截断到 300 字；没有则不出现
12. 【输出格式】

外部文本：提示词里**不放任何新闻原文**，新闻只以本地 Laya 评分的利好/中性/利空计数出现；因此没有自由文本注入面。模型自己此前写下的 thesis/invalidation 会回填到下一轮，但已去除控制字符并截断。

### 全市场选股（`agent/screen.py`）

候选不再来自规则账户的风格池，也没有系统预选的名单。每轮决策调用两次模型：

1. **筛选**：模型看到账户、持仓、大盘和行业列表后，自己写最多 6 组筛选条件（字段比较 + 行业关键词 + 排序，每组 ≤20 只），也可以直接点名最多 20 个代码。系统在全部可买股票（主板+创业板约 4,600 只，去掉退市整理股、20 日均额不足 `AGENT_MIN_AMOUNT` 与已持仓的）上执行；
2. **决策**：把命中的股票明细给模型，由它决定买卖。仍可买清单之外的合规标的。

- 可筛字段不含规则账户的多因子分：实测模型会把所有筛选都按它排序，结果又收敛回规则风格池。
- 条件是白名单字段上的比较，不执行任何代码；非法的整组丢弃并告知模型。多组筛选轮流占用名额，靠后的不会被挤掉。
- 筛选调用失败、条件不可用或零命中时，用中性的默认筛选（今日涨/跌/成交额前列、20 日强势/超跌、低波动）兜底，本轮决策照常进行。
- 实际用的条件、命中数、是否兜底记录在 `agent_decisions.obs_snapshot` 的 `screen` 字段；token 与耗时为两次调用合计。

真实服务器 dry-run 的规模（改为全市场选股之前，单次调用）：提示词约 6,000-6,500 字符（约 4,300-4,600 输入 token），DeepSeek 单次响应约 10 秒、输出约 1,000-2,200 token（含推理）。

## 每日复盘（Phase 2）

目标：让它每天根据自己的真实结果总结经验教训，明天的决策读到**有证据、可证伪**的经验。经验只是提示词里的建议文本，**不会改变任何护栏数值或代码强制的规则**（护栏函数从不读取手册）。

**时间与幂等**：长驻循环在交易日 15:30 之后（收盘快照已写）自动复盘一次；结果写入 `agent_reflections(agent_id, trade_date)`，已有 `done/skipped` 就不再执行，重启不重复、非交易日不跑。
失败（无响应/非法 JSON/异常）记一条 `error` 行，手册**原样不动**；15 分钟冷却后自动重试，最多 3 次，之后只能手动补跑。当日没有真实决策、没有持仓、也没有新成熟评估时记 `skipped`，不调模型。

**第一步，事后评估（确定性，不调模型，`agent/outcomes.py`）**：对已成交的买入/卖出，取成交当日收盘（等比复权，来自 `data/adjusted_daily.db`）为起点，计算第 1/5/10 个后续交易日的涨跌，以及沪深300 同期涨跌（腾讯指数日线，`data/benchmark.py`）。
卖出单的数值是卖出之后该股的涨跌：负 = 避开下跌，正 = 卖飞。买入单的第 10 日行会用不复权日内最低/最高价（兼容仅收盘价的旧序列）检查自己写下的止损/止盈有没有被触及。
`round_trips` 按首次建仓日跟踪持有天数（加仓不重置）；`scorecards` 按 `playbook_ids` 与 `setup` 汇总买入单 5 日相对沪深300 的样本数、均超额与胜率。
每个 (订单, 周期) 数据齐全（该股与沪深300 在两个日期都有收盘）时才写入一次，之后不再重算；数据暂缺就推迟，不写空值。只回看近 60 天的成交。已卖出汇总（实现盈亏、持有天数、退出原因 `stop_loss/take_profit/model_sell`）直接由 `agent_orders` 派生，不单独存表。

**第二步，一次模型调用（`agent/reflect.py`）**。输入全部由系统生成：
1. 【账户表现】AI 账户 / 规则账户 / 沪深300 的当日涨跌与自首个快照日起的累计（取自 `agent_snapshots`），以及 AI 账户相对起始资金的累计
2. 【今日决策】每轮的市场判断、动作与理由（≤12 轮）
3. 【今日订单与护栏反馈】成交/拒绝/失败及原因（含系统退出，≤30 条）。拒绝/失败单标注归因：`[护栏]`（反映决策本身：权重/行业/仓位数/换手/流动性/退市整理/T+1/涨跌停/最小单额等）或 `[系统/数据]`（`failed` 即账户引擎拒绝或进程中断，以及护栏文案里的行情无效/过期、价格非法、无成交量、数据缺失）。复盘提示词规定 `系统/数据` 不是决策错误，不得据此写经验，只能在小结里带一笔
4. 【持仓（账户当前状态）】浮盈、持有天数与自己的退出计划
5. 【近 30 日已卖出】实现盈亏、持有天数、退出原因
6. 【新成熟的事后评估】上次成功复盘以来新成熟的评估（≤40 条，各一次，不重复喂）
7. 【各战法实盘统计（5日相对沪深300）】有成熟样本的 `setup` 标签统计（无则不出现）
8. 【现有经验手册】每条带编号、建立日期、到期日、证据、证伪条件与实盘 5 日验证统计，要求模型逐条对照今日证据判断 keep/retire/revise
9. 【输出格式】

输出 JSON：`{summary, lessons_new:[{text, evidence, falsification, expires_days, rule?}], playbook_updates:[{id, action, reason, text?}]}`。

**严格校验（不满足就丢弃，写入 `parsed.dropped`）**：
- `summary` 必须存在，否则整次复盘视为失败；各字段有长度上限（经验 120 字、证据 300 字、证伪 120 字、小结 400 字）。
- 每天最多 3 条新经验；必须有证伪条件（≥6 字）；**证据必须引用输入里真实出现的 6 位代码或 YYYY-MM-DD 日期（引用的全部都必须真实存在）并含具体数字**，否则丢弃；与现有经验重复的丢弃。
- **L3 盘后历史回验闸门（`agent/backcheck.py`）**：`lessons_new` 可选附带 `rule = {"where": [[字段, op, 数值]], "horizon": 1|5|10}`（字段限 `ret5/ret20/vol20/pos60/ma20_bias/atr_pct/avg_amount20_yi`）。非法 `rule` 会被忽略并记入 `dropped`；合法 `rule` 在 `<= trade_date` 的本地复权日线上按非重叠截面回放（剔除 T+1 涨停不可买、扣除往返成本 0.18%）。命中数 ≥20 且平均超额 ≤-0.5% 时直接拦截丢弃该条经验；通过且命中数 ≥20 时将回验统计追加到 `evidence` 末尾；日线库不可用时优雅降级放行。
- `expires_days` 限制在 5-60，缺省 20；到期日按 `ceil(天数×7/5)` 个日历日估算（不查交易日历，避免复盘依赖网络）。
- 更新只接受现有 active 经验的 id，每个 id 只处理第一条；retire/revise 必须有 reason，revise 必须有 text；未被判断的经验按保留处理，并记在 `parsed.unjudged`。revise 会把 reason 追加进 evidence。
- **L2 确定性证伪自动淘汰**：对仍在册且未被模型主动 `retire` 的经验，若 `scorecards` 统计满足样本数 ≥3、5 日均超额 ≤-1.5%、胜率 <34%，代码直接将其标为 `retired`（记录在 `parsed.retired_by_stats`，不占用活跃名额）。
- 手册最多 10 条：超出时淘汰**最旧**的老经验（本次新增的不淘汰）；已过期的在复盘事务里标记 `expired`。
- 手册变更与复盘行在**同一个 SQLite 事务**里提交，写入失败整体回滚。

**回灌**：次日交易提示词里出现 active 经验与最近一次复盘 summary（见「提示词结构」10-11）。

### 命令

| 命令 | 作用 |
| --- | --- |
| `python main.py --ai-agent-reflect [--date YYYY-MM-DD]` | 复盘指定交易日（默认今天），可用来补跑。已有 `done/skipped` 的日期不会重复执行 |
| `python main.py --ai-agent-reflect-dry-run [--date …]` | 打印完整提示词与解析结果（含被丢弃的条目），**不写任何东西**（评估、手册、复盘行都不写） |

补跑历史日期时，评估只使用该日之前的行情，但【持仓】段是账户**当前**状态，所以只建议补最近的日期。

### 查看、关闭、清空、回滚

```bash
sqlite3 data/ai_agent.db "select id,created,expires,status,text,falsification from agent_playbook order by id desc limit 20;"
sqlite3 data/ai_agent.db "select trade_date,status,attempts,prompt_tokens,completion_tokens,summary,error from agent_reflections order by trade_date desc limit 10;"
sqlite3 data/ai_agent.db "select trade_date,code,side,horizon,round(ret_pct,2),round(hs300_ret_pct,2),plan_hit from agent_outcomes order by eval_date desc limit 20;"
```

- **关闭自动复盘**：`.env` 里设 `AGENT_REFLECT=0` 并重启服务；手册里已有的经验仍会进提示词。
- **让某条经验不再生效**：`update agent_playbook set status='retired' where id=…;`
- **清空手册**（回到 Phase 1 行为）：`update agent_playbook set status='retired' where status='active';`，并按需 `delete from agent_reflections;`（或只删最近一条，让该日可以重新复盘）。无需改代码。
- **重做某天的复盘**：先把该日涉及的手册变更手工 retire，再 `delete from agent_reflections where trade_date='YYYY-MM-DD';`，然后 `--ai-agent-reflect --date …`。
- **代码回滚**：回退到本阶段之前的提交即可；新增的三张表无外键、无人读取，留在库里无害（`DROP TABLE agent_outcomes, agent_reflections;` 可选）。回退后 Phase 1 的提示词只读 `agent_playbook`，行为与之前一致。

## 模型输出 JSON

```json
{
  "market_view": "str",
  "actions": [
    {"code": "6位代码", "action": "buy|sell|hold",
     "target_weight": 0.12,        // 仅 buy：买入后占总资产比例 (0,1]
     "shares_pct": 1.0,            // 仅 sell：占该持仓比例 (0,1]，缺省 1
     "stop_loss_price": 9.5, "take_profit_price": 12.0,
     "invalidation": "str", "horizon_days": 5, "confidence": 0.7,
     "setup": "超跌缩量企稳", "playbook_ids": [1], "thesis": "str"}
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
| 可交易范围 | 沪深主板 + 创业板（`data/adjusted_daily.ELIGIBLE_CODE`）；ST/*ST 可买，名称带“退”的退市整理股除外 | — | 拒绝 |
| 流动性 | 20 日均成交额 ≥ 2,000 万元，缺历史数据也拒绝 | `AGENT_MIN_AMOUNT` | 拒绝 |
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
| 已持仓加仓 | 允许。`target_weight` 是加仓后的目标占比，只补差额；单票上限按**加仓后**占比计；目标不高于现有占比则拒绝；不占用持仓数名额，但计入每日新开仓次数/换手 | — | 裁剪/拒绝 |

被拒绝/裁剪的原因写入 `agent_orders.reason`，下一轮提示词的【上一轮护栏反馈】回喂给模型。

账户引擎本身还有一层闸门（`PaperAccount._check_execution_gate`/`_validate_execution_quote`）：非 `盘中` 时段拒绝成交、行情新鲜度、封板价，这些对 AI 账户同样生效，且作用在独立的风控状态目录上。
共享的 `PaperAccount.buy/sell` 拒绝时只返回 None、原因只进 `execution.account` 日志；引擎在单次调用期间临时挂一个日志处理器（`agent/engine.py: _account_call`，调用后必摘除），把最后一条 WARNING+ 写成订单 `failed` 的原因（`账户引擎拒绝成交：<原文，≤200字>`，没捕获到则退回“见日志”），因此下一轮反馈与复盘看到的是真实原因（如行情过期、非交易时段、资金不足）。不改变 `PaperAccount` 行为。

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
python tests/test_ai_agent_reflect.py
```

`tests/test_ai_agent_reflect.py`（Phase 2：事后评估数学与幂等、复盘校验/上限/淘汰/过期、失败不动手册、调度只跑一次、回灌）同样离线。

全部离线（假行情、假模型输出，成交走临时目录里的真实 `PaperAccount`）：解析（合法/畸形/恶意文本）、每条护栏、退出计划（含 T+1、跌停、失败重试）、幂等与重启对账、dry-run 不成交、模型不能指定价格、非 paper 拒绝启动、定时/防抖/事件触发、生成器的单元内容。

## 已知限制

- 加仓只在 AI 账户内实现（`agent/engine.py: AgentPaperAccount`），共享的 `PaperAccount.buy`（规则账户）仍拒绝对已持仓标的再买。加仓合并为一条持仓、按股数加权成本；加仓当日新增股数记入 `positions[code].t1_lock` 当日不可卖，原有股数不受影响，所以止损仍可卖出原有部分。最早买入日保留，`hold_days` 从首次买入起算。
- 行业缓存（`data/industry_map.json`）由盘后 `--style-shadow` 逐只补齐全市场，首次约 20 分钟；补齐前行业未知的股票不受单行业上限约束，也无法用行业关键词筛到。
- 估值与财报由盘后 `--style-shadow` 刷新：先按原逻辑处理风格股票池并落库，再补当日其余股票；财报每晚共用 `STYLE_INDICATOR_BUDGET`（默认 400 只）。数据源没有的个股留空，用这些字段筛选时会被排除。
- 主板 ST 涨跌幅按 10% 计（2026-07-06 起；日线库实测该日起 ST 单日涨跌幅由约 5% 变为约 10%）。
- 科创板、北交所没有日线数据，账户也按无交易权限处理，不在选股范围内。
- 决策回合期间（两次模型调用加全市场行情，≤约 4 分钟）退出计划检查暂停；止损按行情价成交，跳空可能差于止损价。
- 一个 agent、一个模型（`AGENT_LLM_MODEL`，默认 `DEEPSEEK_MODEL`）。复用的 `post_chat_completion` 在主调用失败且另行配置了不同的 `FALLBACK_API_KEY` 时会静默切到 `FALLBACK_MODEL`；默认主备同一 DeepSeek key 不会切换，实际使用的模型以 `agent_decisions.model` 为准。
