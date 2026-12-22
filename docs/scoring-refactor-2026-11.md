# 打分与 LLM 决策重构方案（2026-11-05）

状态：第 0 步（评估）已完成；第 1、2 步已实现（`CANDIDATE_SOURCE` 开关，代码默认 `legacy`）；第 3 步待做。保持 `BROKER_MODE=paper`。

前序文档：`docs/signal-drought-audit-2026-10-29.md`（无信号排查、风格池与因子回测、阶段 0–3 实施记录）。

## 1. 现状

- 账户 `paper-100k-20261009` 自 10-09 起零成交（`trades` 表为空）。近 30 天 LLM 只给过 1 次 BUY（10-14 理工能科），执行时价格偏离 -3.8% 被拦。
- 10-19 ~ 11-02：LLM 约 70 次判断全部 HOLD，主要理由是指令里不可达的“资金面置信度>70%”。11-03 起指令已改为 0.5。
- 本周（11-02 ~ 11-05）：51 次扫描、348 条候选记录，68% 被技术分门槛（<58）拦下，25% 被综合分门槛（<62）拦下，进入 LLM 的只有 3 只，全部 HOLD。
- 风格池影子（`alpha-pilot-style-shadow.timer`）已运行 4 个交易日，5 日样本尚未成熟；沪深300 双通道仓位上限连续为 0。

## 2. 第 0 步：线上技术分的历史检验

脚本：`scripts/eval_live_scoring.py`（只读 `data/adjusted_daily.db`，不写库、不下单）。在全市场可交易池上重放线上 `_technical_dimension`（9 个技术子信号取均值），检验它与未来扣费收益的关系。

口径：2017-11 至 2026-09，每 20 个交易日取一个信号日，共 108 天，每天随机抽 200 只，共 21,600 条样本；t+1 开盘买入、持有 h 日后开盘卖出，扣双边成本 0.21%，剔除 t+1 开盘涨停。“超额”指相对同日可交易池等权的超额。

### 2.1 排名 IC（相对等权超额）

| 信号 | 5 日 IC (t) | 20 日 IC (t) | 2017-2021 5 日 | 2022-2026 5 日 | 弱势市场 20 日 |
|---|---|---|---|---|---|
| 线上技术分 | **-0.058 (-3.6)** | **-0.069 (-4.8)** | -0.058 | -0.057 | -0.100 |
| 均线交叉 | -0.069 | -0.078 | -0.066 | -0.071 | -0.120 |
| 成交量分布 | -0.047 | -0.065 | -0.042 | -0.051 | -0.097 |
| 市场结构 | -0.043 | -0.049 | -0.033 | -0.051 | -0.066 |
| 一目均衡表 | -0.044 | -0.049 | -0.049 | -0.039 | -0.081 |
| Wyckoff | +0.003 | +0.005 | +0.011 | -0.005 | +0.012 |
| 参照：低波动 | +0.069 | +0.102 | +0.077 | +0.062 | +0.079 |
| 参照：中期反转 | +0.071 | +0.074 | +0.071 | +0.072 | +0.114 |
| 参照：避开暴涨 | +0.072 | +0.094 | +0.079 | +0.067 | +0.090 |

9 个子信号中 8 个 IC 为负、1 个约为 0；没有一个为正且显著。负向在两个时段一致，在弱势市场更强。

### 2.2 技术分分档

| 技术分 | 占比 | 5 日超额 | 20 日超额 | 20 日胜率 |
|---|---|---|---|---|
| <45 | 26% | +0.14% | +0.49% | 48% |
| 45-50 | 21% | +0.00% | -0.48% | 42% |
| 50-55 | 23% | +0.03% | -0.00% | 42% |
| 55-58 | 12% | -0.09% | -0.29% | 41% |
| 58-62 | 11% | -0.21% | -0.09% | 41% |
| ≥62 | 6% | -0.73% | -2.20% | 38% |

门槛 58 过线率 17%；过线组 20 日超额 -0.81%，未过线组 -0.01%。2022-2026 年过线组为 -1.29%，弱势市场为 -1.76%。

### 2.3 结论

- `DECISION_MIN_BUY_TECHNICAL=58` 选出的是系统性跑输的股票。技术分越高，后续越差，与 10-29 文档中“趋势/动量因子 IC 为负”的结论一致。
- 线上近三周 207 个样本里技术分 IC 为 +0.12。这个结果样本太少（t≈1.7），且只有一个熊市阶段，十年检验推翻了它。
- 综合分里能历史重放的只有技术分（35% 权重）。其余维度中：
  - 情绪面是全市场同值，不区分个股。
  - 舆情面在线上样本中 IC 为 -0.10。
  - 资金、基本面、ML 在线上样本中 IC 约为 0。
  
  现有六维加权综合分没有可证明的优势，不应再作为买入依据。

复现：

```bash
nice -n 19 .venv/bin/python scripts/eval_live_scoring.py --start 2017-01-01 --step 20 --per-day 200 --horizons 5 20 --json /tmp/eval.json
```

在 4 核服务器上用时约 4 分钟，峰值内存约 2 GB。

## 3. 第 1 步：替换候选来源与打分（待确认）

不新写打分器，复用已影子运行的 `strategy/style_pools.py`。它的候选池按收盘数据每日生成，因子权重由滚动 IC 决定，回测见 10-29 文档 §9。

改动：

1. 新增配置 `CANDIDATE_SOURCE=legacy|style_pools`，默认 `legacy`，切换可回滚。
2. `style_pools` 模式下，盘中扫描读取最近一个收盘日 `data/style_shadow.db` 的候选，例如超跌反弹、低波防守、因子分前列，合计 30–50 只。每只候选携带风格标签和因子分（0–100 横截面百分位）。
3. 准入改为“因子分排名前 N% + 风格池成员”，去掉 `DECISION_MIN_BUY_TECHNICAL` 和绝对 `min_score` 两道门槛。旧六维分只作为记录，不参与准入。
4. 两轮稳定性确认对日频因子没有意义（因子分盘中不变），在该模式下关闭。
5. 实时价校验、一手可买、价格漂移、T+1、熔断、止损等执行层风控全部保持不变。

需要确认的取舍：

- **大盘仓位上限。** 回测中“超跌反弹 + 大盘上限”最好：年化 +2.8%、回撤 -17.6%。但当前上限为 0，照搬就仍然不交易。
  - 可选 A：严格照搬，等上限打开再交易。
  - 可选 B：上限在模拟盘先只做记录，实际按固定小仓位（单票 3–5%、总仓位 ≤30%）交易，以更快积累前向证据。不加上限时，超跌反弹 2022-2026 年化为 -3.6%，等权为 -5.3%。在熊市里大概率仍是亏损，只是比全市场少亏。
- **提前切换。** 原晋级门槛要求 20 个 5 日成熟信号日，约 12 月上旬。模拟盘可以先切换、同时保留影子对比；也可以继续等。

## 4. 第 2 步：LLM 改为否决层（待确认）

- 默认执行量化候选；LLM 只能以固定类别否决：停牌/复牌风险、一字涨停不可成交、重大利空公告、监管/退市风险、数据异常。否决必须给出类别和证据，不能用自由文本理由。
- 提示词提供：
  - 风格标签、因子分与排名、已通过的准入条件
  - 实时价、涨跌停价、手续费与仓位预算
  - 明确声明：未提供的数据（盘口、分时、资金流）不构成否决理由
- 移出交易员提示词的内容：复盘的自由文本（`style_plan.focus/invalidate_when`）、历史 HOLD 理由回放、“近期优化建议”。
- 输出：`{"veto": bool, "category": enum, "evidence": str, "confidence": 0-1}`。LLM 超时或解析失败按“不否决”处理还是“否决”处理，需要确认：前者让量化信号说了算，后者更保守。
- 每次否决记录被否决标的的事后收益，按类别统计，与“不否决直接买”对比，证明这一层是否有价值。

## 5. 第 3 步：复盘循环（待确认）

- 复盘 LLM 不再读取自己前一天的完整指令（`hypothesis`、`style_plan` 原文），只读结构化参数与当日事实。
- `daily_facts` 增加按 `hold_reason` 前缀的分门槛计数；`_denial_layer` 补全 `tech_gate`、`stability_gate`、`min_lot`、`signal_quote`、`stale_directive`。
- 复盘只能在代码给定的枚举与范围内调整：风险档位、风格偏好、总仓位上限。准入阈值由影子与回测证据规则驱动，不交给 LLM。

## 6. 上线与回滚

| 步骤 | 影响交易 | 回滚 |
|---|---|---|
| 0 评估脚本 | 否 | 删除脚本即可 |
| 1 候选来源切换 | 是（模拟盘） | `CANDIDATE_SOURCE=legacy` 并重启 `alpha-pilot-auto` |
| 2 LLM 否决层 | 是（模拟盘） | 配置开关回到旧决策提示词 |
| 3 复盘循环 | 间接 | 恢复旧 `strategy/directive.py` |

每步上线前补测试（`tests/test_style_pools.py`、`tests/test_auto_trader.py`、`tests/test_trade_unblock.py` 及新增用例），部署后首个交易日检查 `candidate_outcomes.hold_reason` 分布、`llm_decisions.llm_prompt` 与订单审计。

## 7. 实施记录（2026-11-05）

已确认的取舍：

- 大盘仓位上限只记录、不执行（可选 B）。
- 不等晋级门槛，提前切换。
- 否决复核超时、无响应、解析失败一律按否决处理。

### 7.1 行为（`CANDIDATE_SOURCE=style_pools`）

| 环节 | 旧路径（legacy） | 风格池模式 |
|---|---|---|
| 候选来源 | `pick_stocks(top_n=10)` 事件列表 | 上一交易日收盘的风格池：超跌反弹、低波防守、因子分前列，约 40 只；剔除名称含 ST/退 |
| 风格池日期 | — | 必须等于上一交易日，否则本轮不开新仓（`HOLD`，`plan.errors` 写明原因） |
| 打分 | 六维加权综合分 | 横截面因子分（0–100 百分位），不再计算舆情/资金/基本面/ML |
| 准入 | 技术分≥58、综合分≥min_score、连续两轮确认 | 入池即可（`STYLE_MIN_FACTOR_SCORE` 默认 0）；按风格名额加权轮转、风格内按入池排名，取前 `STYLE_MAX_VETO_REVIEWS`(6) 只（见 §8） |
| 确定性预检 | — | 已持有、实时行情缺失、涨停（主板 10%/创业板 20%）、一手买不起，均不送 LLM |
| LLM | 逐只审批，默认 HOLD | 只做否决（`strategy/llm_veto.py`），固定类别，失败即否决；同日同股明确结论复用 |
| 仓位 | `max_weight×综合分/100` | 固定 `STYLE_POSITION_WEIGHT`(5%)，不随熊市指令 max_weight/top_k 缩减；总仓位≤`STYLE_MAX_TOTAL_EXPOSURE`(60%)，持仓数≤`MAX_POSITIONS`，每日新开仓≤`STYLE_MAX_DAILY_BUYS`(3) |
| 卖出 | LLM 逐只判断 | 持有满 N 个交易日按期卖出，N 取自 `data/style_allocation.json`（初始 `STYLE_HOLD_DAYS`=10）；止损/止盈/移动止损不变 |
| 救援扫描 / 可转债扫描 | 运行 | 停用 |

执行层风控（实时价校验、价格漂移 ±3%、一手、T+1、熔断、系统风控、最低买入额）全部保持不变。

否决类别：`suspension`（停牌）、`untradable_limit`（封板不可成交）、`negative_announcement`（重大利空公告）、`delisting_risk`（退市/ST 风险）、`major_shareholder_exit`（大比例减持/冻结）、`data_anomaly`（材料矛盾）。否决复核的输入只有：
- 风格标签与因子分
- 已通过的准入条件
- 实时价、昨收、涨停价
- 仓位与手续费
- 个股近期新闻标题（标注为不可信外部数据）

不注入复盘自由文本、历史 HOLD 理由或“优化建议”。

新增拒绝原因：

| 原因 | denial_layer |
|---|---|
| `HOLD_FACTOR_LOW` | `score_gate` |
| `HOLD_LLM_VETO` | `llm` |
| `HOLD_VETO_UNAVAILABLE` | `llm` |
| `HOLD_NOT_TOP6` | `ranking_gate` |
| `HOLD_ALREADY_HELD` | `hold_unknown` |
| `HOLD_LIMIT_UP` | `hold_unknown` |
| `HOLD_EXPOSURE_CAP` | `hold_unknown` |
| `HOLD_STYLE_HOLDING` | `hold_unknown` |
| `HOLD_BUY_BUDGET(今日已开…)` | 与旧路径同名原因一致 |

否决复核写入 `llm_decisions`：通过记为 `BUY`，否决与失败记为 `HOLD`。因此看板漏斗里的“LLM 判断”和“BUY 信号”继续可用。

### 7.2 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `CANDIDATE_SOURCE` | `legacy` | `style_pools` 启用新路径 |
| `STYLE_LIVE_STYLES` | `oversold_rebound,low_vol_defensive,factor_top` | 参与实盘的风格池 |
| `MAX_POSITIONS` | 5 | 最大持仓数（两条路径共用；积极模式在服务器设 12） |
| `STYLE_MIN_FACTOR_SCORE` | 0 | 因子分下限；回测只用入池口径，默认不另设门槛 |
| `STYLE_POSITION_WEIGHT` | 0.05 | 单票固定目标仓位 |
| `STYLE_MAX_TOTAL_EXPOSURE` | 0.60 | 股票总仓位上限 |
| `STYLE_HOLD_DAYS` | 10 | 初始持有期；之后以 `data/style_allocation.json` 为准 |
| `STYLE_MAX_DAILY_BUYS` | 3 | 每个交易日最多新开仓数（分批建仓，让到期日错开） |
| `STYLE_AUTO_TUNE` | 1 | 盘后自动调整风格名额/持有期；0 只读不调 |
| `STYLE_MAX_VETO_REVIEWS` | 6 | 每轮送否决复核的上限 |
| `STYLE_VETO_TIMEOUT` | 60 | 单次复核超时（秒） |

### 7.3 已知差异与风险

- 回测是“每 20 日等权调仓 15 只”，实盘是“每日最多买 3 只、最多 12 只持仓、持有 N 日或触发止损/止盈退出”，组合口径不同，收益不会与回测一致。
- 已修复：最初按因子分全局排序，因子分前列池（99–100 分）永远排在前面，其他风格轮不到；现改为按风格名额轮转（§8）。
- 大盘仓位上限当前为 0 但不执行：熊市里大概率仍是亏损，只是预期少于全市场等权。
- 风格池由 18:30 的 `alpha-pilot-style-shadow` 生成；该任务失败时次日不开新仓（不会回退到旧路径）。

### 7.4 验证

- 测试：`tests/test_style_live_mode.py`（25 项，含 `fast_scan` 端到端）、`tests/test_style_allocator.py`（12 项）、`tests/test_scan_buy_budget.py`、全量 `scripts/run_tests.py`。
- 生产数据只读试跑（11-05）：11-04 风格池 40 只，37 只过因子分门槛；11-06 在当晚风格池生成前判定为过期、不开仓。
- 部署后首个交易日检查：
  - `candidate_outcomes.hold_reason` 前缀分布
  - `llm_decisions.llm_prompt` 以“风险复核员”开头
  - 订单审计中的 `target_weight≈0.05`，`signal_detail` 含 `via=<风格>`
  - `plan.candidate_pool.pool_date` 为上一交易日

### 7.5 回滚

在服务器 `~/.hermes/.env` 中删除 `CANDIDATE_SOURCE` 或设为 `legacy`，然后执行 `systemctl --user restart alpha-pilot-auto.service`。已买入的持仓会回到旧路径的 LLM 卖出判断，止损逻辑不受影响。

## 8. 积极模式与学习闭环（2026-11-05）

目标：在模拟盘上多交易、积累样本，再按证据逐步调整，而不是靠层层门槛规避交易。

### 8.1 积极模式

- 单票 5%，最多 12 只，总仓位 ≤60%，每日新开仓 ≤3 只（约 4 个交易日建满，到期日错开）。
- 熊市不限制开仓：风格池模式不再使用指令的 `max_weight`/`top_k`。指令仍需当日有效，否则不开新仓。
- 保留：止损 -8%、回撤熔断 -15%、单日亏损 -5% 停新仓、系统风控仓位缩放、执行层价格校验。
- LLM 只拦固定类别的硬风险，失败即否决（不变）。

### 8.2 风格名额

`data/style_allocation.json` 中的 `slots` 是各风格名额（默认 12 个均分，即 4/4/4）。每轮送复核的候选按“已选数/名额”最小的风格优先轮转；风格内按入池排名。某风格候选用完后，剩余机会自动给其他风格。同一只股票属于多个风格时只计一次，`selected_style` 记录归属。

### 8.3 自动调整（`strategy/style_allocator.py`）

每天 18:30/20:30 风格池生成成功后执行检查；距上次检查不足 5 个交易日跳过。证据来自 `style_shadow.evaluate`，即近 120 个自然日内全部入池股票的扣费前瞻收益，不是模拟盘成交。每次最多改一项：

1. 名额：在当前持有期口径下，比较各风格的超额收益。最好与最差的风格都需有 ≥10 个成熟信号日，且差距 ≥0.3 个百分点；满足时从最差风格挪 1 个名额给最好风格。每个风格至少保留 1 个名额。
2. 持有期：名额不动时，比较 5/10/20 日档按名额加权的日均净收益。相邻一档高出 ≥0.03 个百分点/日时，移动一档。

每次检查（含“维持不变”）都通过 Telegram 推送报告（`AUTO_NOTIFY_ENABLED=1` 时）。通知失败不回滚调整。

### 8.4 为什么不用模拟盘盈亏做依据

12 只持仓、10 日持有，一个月只有约 25 笔成交。噪声远大于风格差异，而且止损/止盈会截断收益分布。影子评估每个信号日约有 40 只样本，口径与回测一致。模拟盘成交用于核对执行偏差（滑点、涨停买不到、止损频率），不直接驱动调参。

### 8.5 上线

在服务器 `~/.hermes/.env` 中设置：

```bash
CANDIDATE_SOURCE=style_pools
MAX_POSITIONS=12
```

然后执行 `systemctl --user restart alpha-pilot-auto.service`。首次检查发生在下一次风格池生成之后。

### 8.6 验证

- 首个交易日：
  - 买入 ≤3 笔，`target_weight=0.05`；
  - `signal_detail` 中 `via=` 覆盖多个风格；
  - `hold_reason` 中出现 `HOLD_BUY_BUDGET(今日已开3/上限3)` 而不是 `HOLD_EXPOSURE_CAP`。
- 每周：
  - 查看 Telegram 调仓报告；
  - `data/style_allocation.json` 的 `history` 每条都包含 `before`。
- `python main.py --style-shadow-report` 对照各风格的 5/20 日证据。

### 8.7 回滚

- 撤销最近一次自动调整：`python main.py --style-allocation-rollback`。
- 恢复默认名额与持有期：删除 `data/style_allocation.json`。
- 停止自动调整、保留当前分配：设置 `STYLE_AUTO_TUNE=0`。
- 回到保守仓位：设置 `MAX_POSITIONS=5`、`STYLE_POSITION_WEIGHT=0.04`、`STYLE_MAX_TOTAL_EXPOSURE=0.30`。超出新上限的持仓不会被强制卖出，只是不再开新仓，直到持仓数回落。
- 整体回退旧路径：见 §7.5。

## 9. 止损冷却期（2026-11-27）

**问题。** 11-06 至 11-26 风格池实盘共 10 次止损/移动止损，合计约 -3,730 元。其中 3 只在止损后被立刻买回：诺普信 11-12 09:52 止损、10:02 买回，11-18 10:16 止损、10:32 再买回，11-25 第三次止损，累计 -1,065；诚志股份 11-19 止损后 29 分钟由 `factor_top` 买回；皖维高新 11-20 止损、11-25 买回。原因是风格池按上一收盘的因子分选股，盘中止损不会改变因子分（这几只都是 100 分）。

**行为。** 预检阶段（在送 LLM 复核之前）读取交易表，最近 `STYLE_STOP_COOLDOWN_DAYS` 个交易日内（含当日）卖出理由含“止损”的股票（包括止损触发和移动止损），记为 `HOLD_STOP_COOLDOWN(止损后第N个交易日/冷却K)`，拒绝层为 `stop_cooldown`，不会占用复核名额。持有期满卖出的不受影响。读库失败时只告警、本轮不做冷却过滤，不会因此阻断全部开仓。

| 配置 | 默认 | 说明 |
|---|---|---|
| `STYLE_STOP_COOLDOWN_DAYS` | 5 | 冷却交易日数，`0` 关闭 |

**验证。**
- `tests/test_style_live_mode.py` 的 `test_recent_stop_out_blocks_rebuy_before_llm` 与 `StopCooldownLookupTest`。
- 上线后首个出现止损的交易日，检查 `candidate_outcomes.hold_reason` 有 `HOLD_STOP_COOLDOWN` 前缀，且同日同代码没有 BUY。

**回滚。** 在 `~/.hermes/.env` 中设置 `STYLE_STOP_COOLDOWN_DAYS=0`，然后执行 `systemctl --user restart alpha-pilot-auto.service`。

## 10. 行业集中度上限与 AI 日终指令控制实盘参数（2026-12-21）

**问题。** 12-18 低波防守池 15 只中 11 只银行、超跌反弹池 15 只中 8 只银行，两池占 12 个名额中的 11 个，11 只持仓中 4 只是银行，组合实际是一笔银行押注。同时，AI 日终指令在风格池模式下只有 `valid_for_date` 起作用：`top_k/min_score/max_weight` 被忽略，`style_plan` 还在用旧风格名，且 `focus` 超过 600 字会让整份指令失败（12 月有 6 天因此报警）。

### 10.1 单行业上限

- `STYLE_MAX_PER_INDUSTRY`（默认 3，`0` 关闭）：当前持仓加本轮已入选的同行业只数达到上限时，该候选记为 `HOLD_INDUSTRY_CAP(行业已N/上限K)`，名额由同风格下一名顶上（逻辑在 `select_style_candidates` 内，保持名额轮转语义）。
- 行业来源：证监会行业分类（Baostock `query_stock_industry(code=…)`，例如银行为 `J66货币金融服务`），缓存在 `data/industry_map.json`（已被 `.gitignore` 忽略）。盘中只读缓存、不联网。不拉全市场：生产服务器上全量请求会被服务端中途断会话（`10001001 用户未登录`，只返回 500~3000 条），所以改为逐只查询。
- 刷新：盘后 `python main.py --style-shadow` 末尾调用 `refresh_industry_map(live_codes())`，为持仓、最新风格池和日线库全部股票里缓存缺失的代码补行业（首次全市场约 4,600 只、约 20 分钟，之后每天只补新增；分批写入，中断保留进度），会话掉线自动重新登录重试。结果只合并进缓存：拉取失败或不全时已有缓存原样保留，缺口下次再补，不会被残缺数据覆盖。
- 行业未知（缓存缺失或该代码无分类）的股票不受限，并在日志中记录 `行业上限…行业未知N只`。**缓存缺失时该上限等于未开启**，部署后需先手工生成一次缓存（见下）。
- 粒度为证监会二级行业，制造业被拆成多个二级类（如 `C39`、`C35`），不会整体被一个上限卡死。

### 10.2 AI 指令控制风格池参数

指令新增可选块 `style_controls`（仅 `CANDIDATE_SOURCE=style_pools` 时写入提示词）：

```json
"style_controls": {"max_total_exposure": 0.5, "max_daily_buys": 2, "reason": "<=200字，引用仓位/环境/相对基准证据"}
```

| 字段 | 硬边界（取自配置，LLM 无法越过） | 越界处理 |
|---|---|---|
| `max_total_exposure` | `[min(STYLE_EXPOSURE_FLOOR, STYLE_MAX_TOTAL_EXPOSURE), STYLE_MAX_TOTAL_EXPOSURE]`，默认 `[0.20, 0.60]` | 钳制 |
| `max_daily_buys` | `[0, STYLE_MAX_DAILY_BUYS]`，默认 `[0, 3]` | 取整后钳制 |

- 新配置 `STYLE_EXPOSURE_FLOOR`（默认 0.20）。单票仓位、止损、持有期、风格名额不受 AI 影响（名额与持有期仍由 allocator 管理）。
- 盘中买入路径使用当日有效指令中的值（读取时再按当前配置钳制）；无指令、指令过期、块缺失或字段非数值时回退配置值（原行为）。过期指令仍然禁止开仓。
- 降低仓位上限只会减少新买入，不产生卖出：已持仓位超过新上限时本轮记 `HOLD_EXPOSURE_CAP(…)`，等持仓自然到期后回落。
- 提示词提供现持仓仓位占比、市场环境、账户相对沪深300的表现与现行生效值，要求给出不超过 200 字的理由，并提醒低仓位在上涨市会落后指数。影子风格池业绩没有现成的复盘数据，未加入提示词。
- 记录：指令（含 `style_controls` 与 `reason`）随 `strategy_directives` 持久化；日终步骤“AI明日策略指令”的 detail 显示风格池参数；AI 交易员日报在“下一轮参数”之后增加 `风格池参数(AI生效): …` 行；盘中扫描日志的风格池行显示总仓位/上限、今日已开/上限、`参数来源`（`ai_directive` 或 `config`）。
- `style_plan`：风格池模式的提示词只列出 `oversold_rebound/low_vol_defensive/factor_top`；旧风格名仍可通过校验（读取旧指令不会失败）。`focus`/`invalidate_when` 超过 600 字改为截断，不再使整份指令失败；类型错误或空文本仍被拒绝。`style_plan` 目前只供复盘展示与旧路径交易员提示词使用，不影响风格池买入。

| 配置 | 默认 | 说明 |
|---|---|---|
| `STYLE_MAX_PER_INDUSTRY` | 3 | 同一行业最多持有/入选只数，`0` 关闭 |
| `STYLE_EXPOSURE_FLOOR` | 0.20 | AI 可设置的总仓位下限 |

### 10.3 部署与验证

1. 合并后在服务器生成行业缓存（一次性，约 20~40 秒；若之前跑过旧版全量刷新，先删除残缺的 `data/industry_map.json`，否则已缓存的代码不会重查，但缺的代码仍会被补齐）：`python -c "from data.industry_map import live_codes, refresh_industry_map; print(refresh_industry_map(live_codes()))"`，应输出新增条数（首次约等于持仓+三个风格池的去重代码数）；之后每次盘后 `--style-shadow` 自动补齐。
2. `systemctl --user restart alpha-pilot-auto.service`。
3. 盘中日志出现 `[快链路-风格池] 行业上限3: 缓存N只…`，且“入选中行业未知”为 0 只；候选里银行超过 3 只时 `candidate_outcomes.hold_reason` 出现 `HOLD_INDUSTRY_CAP(`。
4. 下一次日终复盘后：日报的“下一轮参数”之后有 `风格池参数(AI生效)`；次日扫描日志 `参数来源ai_directive`。

### 10.4 回滚

- 关闭行业上限：`STYLE_MAX_PER_INDUSTRY=0`。
- 让 AI 不再改变总仓位：设 `STYLE_EXPOSURE_FLOOR` 等于 `STYLE_MAX_TOTAL_EXPOSURE`（每日新开仓上限仍可被 AI 降低，若也要固定需回退本次提交）；彻底回到原行为需回退本次提交（盘中使用 `config` 值，`style_controls` 字段会被忽略）。
- 以上均在 `~/.hermes/.env` 修改后重启 `alpha-pilot-auto.service`；已有持仓不会被强制卖出。
