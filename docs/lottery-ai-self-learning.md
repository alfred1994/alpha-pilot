# 体彩 NBA 高胜率实盘推荐与 AI 自我学习升级方案

状态：已敲定（实施与验收基准文档）  
关联模块：`lottery/`、`web/routers/lottery.py`、`web/static/js/modules/lottery.js`、`web/static/index.html`、`main.py`  
安全基线：严格保持 `BROKER_MODE=paper` 与**纸面记录、不代购、不下单、公网看板只读脱敏**原则。

---

## 1. 背景与解决的核心痛点

原有体彩模块（见 `docs/lottery-nba.md`）仅用于学术对照研究（验证 16:00 价格偏离信号能否跑赢 15% 抽水），在实际查看与线下打票参考时存在四大痛点：

1. **方案不可直接买 / 时效滞后**：原研究票在每天 16:00 静态锁死，晚间买票前竞彩调线、调 SP 或伤停更新后，页面不会按**当前未停售最新实盘**动态重算最优方案。
2. **只优化期望值（EV）、忽视整张票命中率**：遇到 3 场未开单关时原逻辑优先组 `3串1`（单腿 60% 胜率串完仅剩 **21.6%** 命中率）；遇到仅 1 场好球未开单关时，要么“无法出票”，要么拿 ~52% 胜率的普通让分硬凑 `2串1` 把整票胜率腰斩到 **~32%**。
3. **缺少球队风格与球员伤停真实权重**：全联盟 30 支球队共用同一张 2007–2023 静态点值表，不区分慢节奏防守肉搏队（分差波动小、同样错价胜率更高）与快节奏三分对轰队（分差波动大），也无法区分“核心巨星缺阵”与“边缘替补缺阵”。
4. **未考虑异常资金异动与“演戏/放水/卡盘”风险**：NBA 存在末节大比分领先突然撤主力放水（赢球输盘/精准卡盘）、背靠背战略性放弃、季末摆烂以及无公开伤病下的异常资金砸盘。原系统没有异动跟随与妖赛排雷机制。

---

## 2. 总体架构设计（三层闭环，零新增重依赖）

直接复用线上服务器主环境已安装的 `scikit-learn`、`lightgbm`、`numpy`、`pandas`（无需 GPU，ARM CPU 毫秒级训练与推理），不新增任何第三方重依赖，不破坏原有 `sharp` / `sharp_late` / `all_games` / `model_legacy` 研究账本。

```text
500.com 竞彩 (275让分 + 277大小分 + 274胜负独赢)   +   ESPN (盘口开盘/最新线 + 独赢ML + 单节比分 + 球队统计 + 球星RAT + 伤停)
                                              │
                                              ▼
               ┌──────────────────────────────────────────────────────────────┐
               │ 第一层：特征与在线贝叶斯画像层 (lottery/learning.py)         │
               │ • 球队风格画像：节奏 Pace、三分占比、分差标准差 σ_game       │
               │ • 演戏/卡盘画像：末节崩盘放水率、深盘卡盘率、背靠背惩罚      │
               │ • 球星影响力表：完赛 Leaders RAT + 先验平滑 → impact_points  │
               │ • 知情资金与妖赛检测：无伤病国际盘单边急跌 vs 异常抽风排雷   │
               └──────────────────────────────────────────────────────────────┘
                                              │
                                              ▼
               ┌──────────────────────────────────────────────────────────────┐
               │ 第二层：ML 滚动概率校准与晋级闸门 (Champion vs Challenger)   │
               │ • 以风格校准后 logit(p_base) 为强先验特征，强正则化逻辑回归   │
               │   / 浅层梯度提升学习残差修正，严保分差单调常识               │
               │ • 按 sale_date 时间顺序 Walk-Forward 样本外验证：            │
               │   仅当 Brier Score 与 LogLoss 同时优于基线才自动晋级生效     │
               └──────────────────────────────────────────────────────────────┘
                                              │
                                              ▼
               ┌──────────────────────────────────────────────────────────────┐
               │ 第三层：高胜率直接可买方案引擎 (lottery/recommend.py)        │
               │ • 实时读取未停售最新竞彩盘口，一票否决疑似妖赛/高危卡盘局     │
               │ • 单关优先；未开单关严禁 ≥3串1，只组最高整票胜率 2串1        │
               │ • 支持用高胜率低抽水损耗的「胜负(独赢)」做稳胆过关搭子       │
               │ • 无达标正期望好球时明确输出「今日建议空仓观望」             │
               └──────────────────────────────────────────────────────────────┘
```

---

## 3. 数据采集与存储增量规范

### 3.1 竞彩与 ESPN 数据源扩展（`lottery/sources.py`）

1. **新增竞彩篮球 `胜负`（不让分独赢）玩法 `PLAY_MONEYLINE = 274`**：
   - 500.com `playid=274` 页面与 275/277 同结构，`data-type="sf"`，`("sf", "1")` 为**主胜 SP**（`jc_sp_ml_home`），`("sf", "2")` 为**客胜 SP**（`jc_sp_ml_away`）；单关开售标志为 `subactive.get("sfdg")`（`single_ml`）。
   - `merge_jc(spread_rows, total_rows, moneyline_rows=None)`：**必须保留 2 参数默认调用向后兼容**。传入 `moneyline_rows` 时合并 `jc_sp_ml_home`、`jc_sp_ml_away`、`single_ml`；未传或抓取 `playid=274` 异常时优雅降级为 `None`，不影响让分与大小分主流程。
2. **扩展 `parse_espn(payload)`（完全兼容旧测试样例）**：
   - **国际独赢赔率（Moneyline）与去水真实胜率**：
     - 优先读取 `odds[0]["moneyline"]["home"]["close"]["odds"]` 与 `away["close"]["odds"]`（兼容 `(odds[0].get("homeTeamOdds") or {}).get("moneyLine")` 备选字段）；
     - 支持美式赔率（如 `"-121"`、`"+102"`、`"EVEN"`/`"PK"` → `+100`）换算隐含概率并去水归一化：`ref_ml_home_prob = raw_home / (raw_home + raw_away)`。
     - 若国际独赢缺失但有 `ref_line`，在信号层支持用让分点值表 `win_probability(-ref_line, "让分")` 作为无偏独赢胜率回退。
   - **国际开盘线（捕捉赛前知情资金砸盘幅度）**：
     - 从 `odds[0]["pointSpread"]["home"]["open"]["line"]` 提取 `ref_open_line`；
     - 从 `odds[0]["total"]["over"]["open"]["line"]`（剥离前缀 `o`/`u`）提取 `ref_open_total`。
   - **单节比分、球队技术统计与球星领军数据（零额外 HTTP 请求，直接从已有 `scoreboard` 提取）**：
     - `home_quarters` / `away_quarters`：完赛或进行中场次从 `competitors[].linescores` 提取每节得分列表（如 `[29, 25, 24, 31]`）；
     - `box_stats`：完赛场次从 `competitors[].statistics` 提取双方 `FGA, FGM, FTA, FTM, 3PA, 3PM, REB, AST, PTS`，派生近似回合数 `poss = FGA + 0.44 * FTA` 与三分出手占比 `three_rate = 3PA / max(FGA, 1)`；
     - `leaders`：从 `competitors[].leaders` 提取双方 `points`、`rebounds`、`assists`、`rating`（ESPN 单场球员综合评分 `RAT`）领军球员姓名与数值。

### 3.2 数据库增量 Schema（`lottery/store.py`）

通过幂等 `CREATE TABLE IF NOT EXISTS` 与 `MIGRATIONS`（`ALTER TABLE ... ADD COLUMN`）升级 `data/lottery.db`，旧库无缝自动迁移：

1. **`snapshots` 增量列**：
   - `jc_sp_ml_home REAL`、`jc_sp_ml_away REAL`、`single_ml INTEGER`
   - `ref_ml_home_prob REAL`、`ref_open_line REAL`、`ref_open_total REAL`
2. **`games` 增量列**：
   - `home_quarters TEXT`（JSON）、`away_quarters TEXT`（JSON）
   - `box_stats TEXT`（JSON）、`leaders_json TEXT`（JSON）
   - `close_ref_ml_home_prob REAL`
3. **新增表 `team_profiles`（球队风格与演戏/卡盘滚动画像）**：
   - 主键 `team TEXT PRIMARY KEY`
   - 字段：`updated_at TEXT, games_count INTEGER, pace REAL, margin_std REAL, total_std REAL, three_rate REAL, ats_residual_mean REAL, q4_collapse_rate REAL, close_shave_rate REAL, b2b_loss_rate REAL, tanking_score REAL, detail TEXT`
4. **新增表 `player_profiles`（球员影响力滚动画像）**：
   - 主键 `PRIMARY KEY (team, player)`
   - 字段：`team TEXT NOT NULL, player TEXT NOT NULL, updated_at TEXT, appearances INTEGER, avg_rat REAL, impact_points REAL, tier TEXT`
5. **新增表 `ml_models`（ML 概率校准模型版本与晋级审计）**：
   - 字段：`id INTEGER PRIMARY KEY AUTOINCREMENT, trained_at TEXT NOT NULL, model_kind TEXT NOT NULL, sample_size INTEGER NOT NULL, brier_model REAL, brier_baseline REAL, logloss_model REAL, logloss_baseline REAL, promoted INTEGER NOT NULL DEFAULT 0, weights_json TEXT NOT NULL, metrics_json TEXT`
6. **新增表 `ai_plans`（AI 高胜率推荐方案纸面实绩账本）**：
   - **重要隔离原则**：原有 `picks` 与 `tickets` 表只存预注册研究策略（`sharp`、`sharp_late`、`all_games`、`model_legacy`），**禁止往 `picks` 表混入新策略行**，以免污染既有学术对照实验和 `ledger` / `summary` 统计口径。
   - `ai_plans` 字段：`id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, sale_date TEXT NOT NULL, slot TEXT NOT NULL, tier TEXT NOT NULL, kind TEXT NOT NULL, play_mode TEXT NOT NULL, leg_key TEXT NOT NULL, odds REAL NOT NULL, p_win REAL NOT NULL, breakeven REAL NOT NULL, ev REAL NOT NULL, score REAL NOT NULL, legs_json TEXT NOT NULL, reasons_json TEXT, warnings_json TEXT, model_version TEXT, result TEXT, pnl REAL, settled_at TEXT, UNIQUE (sale_date, slot, leg_key)`
   - 在 `jobs.run_picks`（`slot='open'`）与停售前窗口 `jobs.run_capture`（`slot='late'`）自动记录一次当日首选高胜率方案，并在 `jobs.settle(conn)` 中根据 `games` 完赛比分自动结算 `ai_plans`（含 `胜负`、`让分`、`大小分` 三种玩法腿）。

---

## 4. AI 自我学习与“假赛 / 演戏 / 异常资金”识别算法（`lottery/learning.py`）

### 4.1 球队风格与“演戏/卡盘”经验贝叶斯画像（防小样本过拟合）

每次结算完新比赛后，扫描 `games` 已完赛记录更新 30 支球队的 `team_profiles`。所有比率与标准差均采用**经验贝叶斯收缩（Empirical Bayes Shrinkage，先验虚拟样本权重 `K = 10` 场）**：

$$\hat{\theta}_{\text{team}} = \frac{n \cdot \bar{\theta}_{\text{team}} + K \cdot \theta_{\text{league}}}{n + K}$$

- **风格波动率校准（Style Variance）**：
  - 联盟先验：`pace_0 = 99.0`、`three_rate_0 = 0.39`、`margin_std_0 = 12.2`、`total_std_0 = 17.7`。
  - 对阵双方合成预期残差标准差 $\sigma_{\text{game}}$：结合主客队收缩后的 `margin_std`（或 `total_std`）、`pace` 与 `three_rate` 微调（限制在 `[9.5, 16.0]` / 总分 `[14.0, 22.5]` 安全有界区间内）。
  - **有效错价分差**：$d_{\text{eff}} = d \times \frac{\sigma_0}{\sigma_{\text{game}}}$。慢节奏低三分肉搏局分差集中，同样 3 分竞彩优势的真实胜率上修；快节奏三分对轰局分差离散，胜率自动下修。
- **“演戏 / 第四节放水 / 卡盘”风险指标（Integrity & Script Risk）**：
  1. **末节异常崩盘/放水率 `q4_collapse_rate`**：前三节结束领先 $\ge 8$ 分（或分差在安全区），但第四节单节净负 $\ge 10$ 分导致最终输盘（`margin + close_ref_line < 0`）的收缩比率（无单节比分时退化为联盟先验 `0.08`）。
  2. **深盘赢球输盘（精准卡盘）率 `close_shave_rate`**：作为收盘热门让分方（让分 $\ge 5.5$ 分），最终赢球（`margin > 0`）却恰好输盘（`0 < margin < |spread|`）的收缩比率（联盟先验 `0.22`）。
  3. **背靠背疲劳/战略放弃识别 `is_b2b`**：检查该队在 `sale_date - 1 day` 是否已有比赛记录（客场背靠背风险更高）。
  4. **综合演戏/不稳定性评分 `tanking_score` $\in [0, 1]$**：由 `q4_collapse_rate`、`close_shave_rate` 及大败失控率加权归一化得出，用于识别“习惯性末节撤主力放水或控分不穿盘”的高危球队。

### 4.2 球员伤停真实权重自学习（`player_profiles`）

- **冷启动先验 + 动态学习融合**：
  - 内置联盟 30 队核心球星基线先验（Tier-1 巨星约 `3.5~4.5` 分影响，Tier-2 主力约 `1.8~2.8` 分，轮换/替补默认 `0.4` 分），保证冷启动首日即可精准识别核心伤停；
  - 随着 `games.leaders_json` 累积，按球员登上单场得分/篮板/助攻/`RAT` 领军榜的频次与平均 `RAT` 值自动更新 `player_profiles`，将新崛起的球队核心自动晋升进高权重名单（最高封顶单人 `4.5` 分，全队缺阵累计折算封顶 `7.5` 分，边际递减）。
- **伤停净优势与临场变卦风险**：
  - `confirmed_injury_edge`：对手确认缺阵（`Out` / `Suspension` / `Doubtful`）球员权重和 $-$ 我方确认缺阵权重和（注意：长期缺阵超过 14 天的老伤号已被市场充分定价，只对 48 小时内新增/更新的近期伤停赋予错价确认权重！）；
  - `gtd_star_risk`：我方支持侧是否存在 `impact_points >= 2.0` 且状态为 `Questionable` / `Day-To-Day` / `Game-Time Decision` 的核心球星（竞彩停售后才揭晓，属于实盘最大暗雷）。

### 4.3 赛前盘口异动（知情资金 vs 疑似妖赛）检测器

对每场每个候选方向计算国际盘移动 `intl_move`（结合 `ref_open_line → ref_line` 以及 `snapshots` 首条到最新快照的变化）：

1. **`steam_with_edge`（顺知情资金 + 竞彩滞后）**：
   - 国际盘朝我方有利方向单边移动（让分 $\ge 1.5$ 分或总分 $\ge 2.5$ 分），且竞彩未同步跟进，说明国际敏锐资金（或内部知情资金）正在买入该方向而竞彩滞后 → **标记利好信号，提醒尽早打票防竞彩调线**。
2. **`against_steam`（逆国际资金回调）**：
   - 国际盘近期朝反方向回撤 $\ge 1.5$ 分（价差正在快速消失） → **胜率下修惩罚**。
3. **`suspicious_veto`（疑似妖赛 / 高危异常局一票否决）**——满足任一条件即触发排雷否决，不进入高胜率推荐方案：
   - **无解释极端偏离**：竞彩与国际盘偏离 $|d| > 6.5$ 分（总分 $> 8.0$ 分），但双方近期无任何核心伤停（`impact_points >= 1.8`）可解释（高度疑似盘口错配或极端异常盘）；
   - **盘口剧烈来回抽风（Whipsaw）**：`snapshots` 时间线中国际盘方向来回反转 $\ge 2$ 次且累计振幅 $\ge 3.5$ 分；
   - **高危演戏/卡盘组合**：所选侧为深盘让分热门（竞彩让分 $\ge 7.5$ 分），且该队同时命中 `tanking_score >= 0.65`（习惯性末节放水卡盘）+ `背靠背作战`（或核心球星 `gtd_star_risk >= 2.5`）。

### 4.4 在线 ML 概率校准与 Champion/Challenger 晋级闸门

- **训练样本源**：从 `picks` 已结算记录（按 `(sale_date, home, away, market)` 去重，优先利用每天全覆盖的 `all_games` 无偏样本）构造因果特征矩阵 `X` 与二分类标签 `y`（赢=1，输=0，走盘剔除）：
  - 特征 `X`（7 维有界标准化特征，严格只用 `captured_at <= 出单时刻` 的历史信息，零未来泄漏）：
    1. `base_logit`：$\ln\frac{p_{\text{style}}}{1 - p_{\text{style}}}$（强单调基础先验）
    2. `is_total`：大小分标记（0/1）
    3. `steam_align`：国际盘资金同向移动分值（截断至 `[-4, +4]`）
    4. `recent_injury_edge`：48 小时内新增核心伤停净权重优势（截断至 `[-5, +5]`）
    5. `gtd_star_risk`：我方出战成疑核心权重（`[0, 5]`）
    6. `script_risk`：球队卡盘/末节放水/背靠背综合风险分（`[0, 1]`）
    7. `hours_to_close`：距停售小时数（`[0, 12]`）
- **模型族与单调安全约束**：
  - 使用 `sklearn.linear_model.LogisticRegression(C=0.25, max_iter=500)`（样本 $\ge 300$ 时同时训练受限深度的 `HistGradientBoostingClassifier(max_depth=2, min_samples_leaf=25, l2_regularization=2.0, monotonic_cst=[1, 0, 1, 1, -1, -1, 0])` 作为第二挑战者）。
  - 强制约束 `base_logit` 权重 $> 0$（若线性模型拟合出 `base_logit <= 0.2` 则判为退化不予晋级），从数学上杜绝“多送分反而胜率更低”的反常过拟合。
- **滚动样本外晋级闸门（Walk-Forward OOS Gate）**：
  - 按 `sale_date` 升序排列，前 50%（且至少 40 条）作初始训练窗，后续逐日滚动预测样本外概率 $\hat{p}_{\text{oos}}$，与基线概率 $p_{\text{baseline}}$（静态点值表）同区间对比：
  - **晋级条件**：已结算总样本数 $N \ge 60$，样本外验证数 $N_{\text{oos}} \ge 25$，且同时满足：
    $$\text{Brier}(\hat{p}_{\text{oos}}) < \text{Brier}(p_{\text{baseline}}) - 0.0005 \quad \text{且} \quad \text{LogLoss}(\hat{p}_{\text{oos}}) < \text{LogLoss}(p_{\text{baseline}})$$
  - 达标则写入 `ml_models(promoted=1)` 供线上实时预测加载；未达标或样本不足时写入 `ml_models(promoted=0)` 留作影子审计，线上自动使用**“风格波动率校准 + 异常排雷规则模型”**，保证冷启动首日即具备完整纠偏与排雷能力，且永远不会因坏样本劣化。

---

## 5. 高胜率直接可买方案推荐引擎（`lottery/recommend.py`）

面向“打开页面立刻知道今天怎么买、去体彩店怎么报单”，核心原则是**追求高整票命中率，同时严守正期望底线，宁缺毋滥**。

### 5.1 三玩法统一候选腿评估

对销售日当天**未停售且未开赛**的比赛，取最新可用竞彩快照（`jc_latest` 优先，否则 `picks` 快照）和最新国际线，评估三类玩法：
1. **让分胜负（`market="让分"`, `side∈{"主","客"}`）**：终端机口径 `让分胜负：让分主胜` / `让分胜负：让分主负（客胜）`；
2. **大小分（`market="大小分"`, `side∈{"大","小"}`）**：终端机口径 `大小分：大分` / `大小分：小分`；
3. **胜负独赢（`market="胜负"`, `side∈{"主","客"}`, `line=0.0`）**：
   - 终端机口径：`胜负：主胜` / `胜负：主负（客胜）`；
   - 真实胜率 $p_{\text{ml}}$：优先取国际独赢去水概率 `ref_ml_home_prob`（结合球星 GTD/演戏风险微调），缺失时由国际让分 `win_probability(-ref_line, "让分")` 导出；
   - 过关方式标签：单场 `胜负单关`，同玩法 `胜负过关`，跨玩法 `混合过关`。

所有触发 `suspicious_veto` 的候选腿移入 `vetoed_games` 排雷清单（附明文排雷原因），不参与推荐组单。

### 5.2 高胜率组单优先级（最多输出 2 张方案：`首选稳单` + 可选 `次选方案`，严禁 $\ge 3$ 串 1）

设单关期望门槛 `PLAN_MIN_SINGLE_EV = 0.015`（+1.5%），串关整票期望门槛 `PLAN_MIN_PARLAY_EV = 0.01`（+1.0%）：

1. **优先级 1 —— 单关高胜率直买（无串关胜率损耗）**：
   - 条件：`single_open == True`、`ev >= 0.015`、`p_win >= 0.575`（若为 `胜负` 单关则要求 `p_win >= 0.62` 且 `ev >= 0.015`）。
   - 按高胜率效用分 `utility = p_win + 0.45 * ev` 排序，取最优作为 **【首选稳单 · 单关】**。
2. **优先级 2 —— 高胜率 `2串1`（未开单关好球的最佳解法）**：
   - **核心价值腿（Anchor Leg）**：具有真实错价优势的候选腿（`ev >= 0.015` 且 `p_win >= 0.56`）。
   - **稳胆搭子腿（Stabilizer / Companion Leg，必须来自不同比赛）**：
     - 可以是另一场高胜率正期望价值腿；
     - **更关键的是允许选用当日未停售的 `胜负（独赢）` 强队稳胆腿**（满足真实胜率 `0.70 <= p_win <= 0.90`、竞彩 `odds >= 1.12`、单腿抽水损耗极小 `ev >= -0.045` 且无背靠背深盘放水风险）！
   - **组合筛选硬门槛**：
     - 两腿来自不同比赛（禁止同场互串）；
     - 组合赔率 `odds = odds_1 * odds_2`，组合胜率 `p_win = p_1 * p_2`，组合期望 `ev = p_win * odds - 1`；
     - 必须满足 **`ev >= 0.01`（整张票正期望 $\ge +1\%$）** 且 **`p_win >= 0.36`（优先选 $p_{\text{win}} \ge 0.45$ 的高命中组合）**；
   - **高胜率排序目标**：按 `utility = p_win + 0.40 * ev` 降序排列！这样当 `62% 错价让分 × 82% 低损耗强队独赢`（整票胜率 **50.8%**，`EV +6.7%`）与 `60% 让分 × 58% 让分`（整票胜率 **34.8%**，`EV +6.5%`）同时存在时，系统会**果断推荐命中率高出 16 个百分点的 50.8% 稳胆组合**！
3. **优先级 3 —— 空仓纪律（`status = "empty_position"`）**：
   - 当日所有场次均已停售时返回 `status = "all_closed"`（仍展示当日已记录的历史 `ai_plans` 供复盘）；
   - 仍有在售场次但没有任何满足上述正期望+胜率底线且通过排雷的方案时，返回 `status = "empty_position"`，明确提示 **「当前无高胜率正期望方案，建议空仓观望（不强凑负期望票）」**，并展示最接近门槛的 1~2 场观察标的及差在哪（如“偏离仅 1.0 分不足覆盖竞彩抽水”）。

---

## 6. CLI、API 与前端交互改造清单

### 6.1 CLI 与后台任务（`main.py`、`lottery/jobs.py`）
- `jobs.run_picks` 与 `jobs.run_capture`：
  - 抓取竞彩时一并尝试抓取 `PLAY_MONEYLINE (274)`（失败静默降级，不阻断 275/277）；
  - `jobs.settle(conn)` 结算完比赛后，自动调用 `learning.refresh_profiles_and_model(conn)` 更新球队/球员画像、评估 ML 晋级，并结算 `ai_plans` 表。
- `main.py` 新增只读/离线诊断参数 `--lottery-train`：手动触发一次画像刷新与 ML Walk-Forward 评估，打印 JSON 摘要（样本量、Brier 对比、当前晋级状态、球队卡盘榜前 5）。

### 6.2 Web 只读接口（`web/routers/lottery.py`，严守向后兼容与生产脱敏）
- **绝不删改现有返回字段名和已有策略数组结构**（`summary["strategies"]`、`games["day_summary"]`、`ledger["total"]` 等原有契约保持 100% 兼容）：
- `GET /api/lottery/games` 新增字段：
  - `recommended_plan`：`{ status, as_of, model_badge, plans: [...], vetoed_games: [...], empty_reason }`（每张方案含 `tier`, `type`, `play_mode`, `legs`, `odds`, `p_win`, `breakeven`, `ev`, `buy_end`, `sale_closed`, `line_changed`, `reasons`, `warnings`）；
  - `games[i]` 新增：`jc_ml_odds: [home_sp, away_sp]`、`jc_latest.jc_ml_odds`、`single_ml`、`ref_ml_home_prob`、`style_note`（球队节奏/波动简评）、`risk_tags`（如 `顺国际资金`、`⚠️ 末节卡盘高危`、`⚠️ 核心出战成疑`、`⛔ 疑似异常盘排雷`）。
- `GET /api/lottery/summary` 与 `GET /api/lottery/health` 新增字段：
  - `ai_plan_summary`：`ai_plans` 表的历史已结算注数、命中率、95% 置信区间、累计盈亏与 ROI；
  - `ml_learning`：`{ active_mode, promoted, sample_size, oos_samples, brier_model, brier_baseline, last_trained_at, team_profiles_count, player_profiles_count, high_tanking_teams: [...] }`（不含任何服务器本地路径或环境变量）。

### 6.3 前端看板升级（`web/static/index.html`、`lottery.js`、`lottery.css`、`app.js`）
1. **「每日比赛」页置顶【AI 高胜率实盘推荐方案】卡片**：
   - 有可买方案时：大号醒目展示 `首选高胜率方案`（单关 / `2串1`），突出显示 **预计整票命中率**（对比保本胜率）、组合 SP、期望值、最晚打票时间、**AI 推荐依据 & 排雷结论**，内置倍数输入、**一键复制体彩店打票报单**、以及 **「一键填入自助组单器」** 按钮；
   - 无达标方案时：醒目展示 **「今日建议空仓观望」** 卡片与原因说明；
   - 有排雷拦截场次时：展示 **「AI 异常盘/卡盘排雷提示」** 条目，明确告知哪场比赛因无伤病反常偏离、盘口抽风或高危卡盘被剔除。
2. **比赛卡片与自助组单器支持 `胜负（独赢）` 玩法**：
   - 每场比赛表格在有竞彩胜负赔率时增加 `胜负` 行（展示主胜/客胜 SP、国际独赢胜率参照、单关/串关标签及 `+ 加入报单` 按钮），自助组单器完美支持 `胜负` 单关、同玩法过关与跨玩法混合过关报单生成。
3. **「战绩统计」与「方法与数据」页**：
   - 展示 `AI 高胜率方案` 独立实绩统计，以及 **AI 自学习状态面板**（当前模型模式、训练样本数、Brier 校准增益、高卡盘风险球队提示）。
4. **静态资源缓存版本号同步刷新**：同步更新 `web/static/index.html` 与 `web/static/js/app.js` 中的 `?v=2026122301`。

---

## 7. 验收与测试标准

1. **全量编译与既有契约零回归**：
   - `python -m compileall -q web scheduler strategy execution data lottery main.py config.py tests` 零报错；
   - 原有 `tests/test_lottery.py`、`tests/test_web_public_dashboard.py`、`tests/test_linux_tasks.py` 全部测试 100% 通过。
2. **新增核心单元测试全覆盖**：
   - 竞彩 `playid=274` 胜负赔率/单关解析与 ESPN 独赢去水胜率、开盘线、单节比分、球队统计、球星 `RAT` 解析测试；
   - 球队经验贝叶斯风格波动率校准、末节崩盘/卡盘 `tanking_score` 计算与无伤病异常盘 `suspicious_veto` 一票否决测试；
   - ML Walk-Forward 概率校准训练与 Champion/Challenger 晋级闸门测试（验证好样本可晋级、随机噪音或坏样本不会错误晋级且单调性受保护）；
   - 高胜率推荐组单测试（验证单关优先、严禁 3 串 1、1 场未开单关好球自动搭配高胜率低损耗 `胜负` 独赢稳胆把整票胜率拉升至 50%+、无好球时返回空仓观望、以及 `ai_plans` 落库与完赛自动结算）；
   - 公网 API 只读与脱敏检查（确认无内部路径、无控制写接口暴露）。
