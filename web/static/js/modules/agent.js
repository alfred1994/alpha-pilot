import { chartColors } from '../chart-theme.js?v=2026122501';

const known = value => typeof value === 'number' && Number.isFinite(value);
const money = (value, digits = 0) => known(value) ? value.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits }) : '-';
const signed = (value, digits = 2) => known(value) ? `${value > 0 ? '+' : ''}${value.toFixed(digits)}%` : '-';
const tone = value => !known(value) || Math.abs(value) < 0.005 ? '' : value > 0 ? 'red-text' : 'green-text';   // A 股习惯：红涨绿跌
const STATUS = { done: '已决策', no_trade: '模型输出无效', error: '本轮出错', started: '进行中' };
const ORDER = { filled: '成交', rejected: '被规则拒绝', failed: '未成交', submitted: '处理中', dry_run: '演练' };
const EXIT = { stop_loss: '触及止损价', take_profit: '触及止盈价' };

function el(tag, className = '', ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children.filter(child => child !== null && child !== undefined && child !== ''));
    return node;
}

function row(...cells) {
    return el('tr', '', ...cells.map(cell => cell instanceof Node ? el('td', '', cell) : el('td', '', String(cell))));
}

export class AgentTabs {
    constructor(app) {
        this.app = app;
        this.day = null;          // null = 跟随最新交易日
        this.dates = [];
        this.shown = {};
        this.charts = {};
        const select = document.getElementById('day-select');
        select.addEventListener('change', () => this.openDay(select.value));
        document.getElementById('day-prev').addEventListener('click', () => this.stepDay(1));
        document.getElementById('day-next').addEventListener('click', () => this.stepDay(-1));
        window.addEventListener('resize', () => Object.values(this.charts).forEach(chart => chart.resize()));
    }

    view(name) {
        return { load: () => this[name]() };
    }

    // 内容没变就不重画，避免自动刷新时收起用户展开的内容
    async fetchChanged(key, path) {
        const { snapshot_at: _, ...data } = await this.app.getJson(path);
        const text = JSON.stringify(data);
        if (this.shown[key] === text) return null;
        this.shown[key] = text;
        return data;
    }

    chart(id) {
        if (!window.echarts) return null;
        this.charts[id] ||= window.echarts.init(document.getElementById(id), 'alphapilot');
        this.charts[id].resize();
        return this.charts[id];
    }

    async dashboard() {
        const [overview, latest] = await Promise.all([this.fetchChanged('overview', '/agent/overview'), this.fetchChanged('latest', '/agent/day')]);
        if (overview) {
            this.renderAccount(overview.account, overview.holdings.length, overview.limits);
            this.renderCurve(overview.curve, overview.account);
            this.renderHoldings(overview.holdings, overview.limits);
        }
        if (latest) {
            const round = latest.decisions[0];
            document.getElementById('latest-decision').replaceChildren(...(round ? this.roundBody(round, latest.date) : [el('p', 'empty-state', '还没有决策。交易日 09:35 开始第一轮。')]));
        }
    }

    renderAccount(a, count, limits) {
        const set = (id, value, className) => { const node = document.getElementById(id); node.textContent = value; if (className !== undefined) node.className = className; };
        set('total-assets', money(a.total_assets));
        set('total-note', `累计 ${signed(a.since_start_pct)} · 起始 ${money(a.initial_capital)}`);
        set('header-assets', `净值 ${money(a.total_assets)} 元`);
        set('excess', known(a.excess_pct) ? `${signed(a.excess_pct).replace('%', '')} 个百分点` : '-', tone(a.excess_pct));
        set('excess-note', `账户 ${signed(a.since_start_pct)} · 沪深300 ${signed(a.hs300_pct)}`);
        set('today-pct', signed(a.today_pct), tone(a.today_pct));
        set('today-note', `持仓 ${count}/${limits.max_positions} 只 · 仓位 ${known(a.exposure_pct) ? a.exposure_pct.toFixed(0) : '-'}% · 现金 ${money(a.cash)}`);
        set('drawdown', known(a.drawdown_pct) ? `${a.drawdown_pct.toFixed(2)}%` : '-');
        set('drawdown-note', a.closed_trades ? `已卖出 ${a.closed_trades} 笔 · 盈利占 ${(a.win_rate * 100).toFixed(0)}%` : '还没有卖出记录');
    }

    renderCurve(curve, account) {
        document.getElementById('curve-status').textContent = curve.length ? '' : '第一个收盘后开始有曲线';
        document.getElementById('curve-chart').hidden = !curve.length;
        document.getElementById('curve-rows').replaceChildren(...[...curve].reverse().map(p =>
            row(p.date, signed(p.agent_pct), signed(p.hs300_pct), known(p.hs300_pct) ? signed(p.agent_pct - p.hs300_pct) : '-')));
        const chart = curve.length && this.chart('curve-chart');
        if (!chart) return;
        const points = [{ date: '起始', agent_pct: 0, hs300_pct: 0 }, ...curve];
        const series = (name, key, color, width, type) => ({
            name, type: 'line', data: points.map(p => known(p[key]) ? Number(p[key].toFixed(3)) : null), showSymbol: false, symbolSize: 8,
            lineStyle: { color, width, type }, itemStyle: { color }, labelLayout: { moveOverlap: 'shiftY' },
            endLabel: { show: true, color: chartColors.ink, fontSize: 12, formatter: p => `${name} ${signed(p.value)}` },
        });
        chart.setOption({
            grid: { left: 52, right: 128, top: 16, bottom: 28 },
            tooltip: { trigger: 'axis', axisPointer: { type: 'line' }, valueFormatter: value => signed(value) },
            xAxis: { type: 'category', boundaryGap: false, data: points.map(p => p.date), axisLabel: { fontSize: 12, hideOverlap: true, formatter: value => value.length === 10 ? value.slice(5) : value } },
            yAxis: { type: 'value', scale: true, axisLabel: { fontSize: 12, formatter: value => `${Number(value.toFixed(2))}%` } },
            series: [series('AI 账户', 'agent_pct', chartColors.accent, 2, 'solid'), series('沪深300', 'hs300_pct', chartColors.text, 2, 'dashed')],
        }, true);
    }

    renderHoldings(holdings, limits) {
        document.getElementById('holdings-note').textContent = `最多 ${limits.max_positions} 只，每只不超过 ${(limits.max_weight * 100).toFixed(0)}%`;
        document.getElementById('holdings-list').replaceChildren(...(holdings.length ? holdings.map(h => this.holdingCard(h))
            : [el('p', 'empty-state', '当前空仓。')]));
    }

    holdingCard(h) {
        const facts = [['现价', `${money(h.price, 2)}（今日 ${signed(h.change_pct)}）`], ['成本', money(h.cost, 2)], ['占总资产', `${h.weight_pct.toFixed(1)}%`],
            ['已持有', `${h.hold_days} 天${h.horizon_days ? ` / 计划 ${h.horizon_days} 天` : ''}`]];
        return el('article', 'holding-card',
            el('header', '', el('div', '', el('strong', '', h.name), el('span', 'agent-note', [h.code, h.industry].filter(Boolean).join(' · '))),
                el('div', 'holding-pnl', el('strong', tone(h.pnl), signed(h.pnl_pct)), el('span', 'agent-note', `${h.pnl > 0 ? '+' : ''}${money(h.pnl)} 元`))),
            this.exitTrack(h),
            el('dl', '', ...facts.map(([label, value]) => el('div', '', el('dt', '', label), el('dd', '', value)))),
            h.thesis ? el('p', 'agent-text', el('b', '', '持有理由　'), h.thesis) : null,
            h.invalidation ? el('p', 'agent-text', el('b', '', '什么时候算错　'), h.invalidation) : null);
    }

    // 止损价到止盈价之间，现价走到了哪里；刻度线是成本价
    exitTrack(h) {
        if (!known(h.stop_loss) || !known(h.take_profit)) {
            return el('p', 'agent-note', `止损 ${money(h.stop_loss, 2)} · 止盈 ${money(h.take_profit, 2)}（未设全，不会自动卖出缺少的一侧）`);
        }
        const at = price => Math.min(100, Math.max(0, (price - h.stop_loss) / (h.take_profit - h.stop_loss) * 100));
        const cost = el('i', 'cost'), now = el('i', `now ${h.pnl >= 0 ? 'gain' : 'loss'}`), bar = el('i', `bar ${h.pnl >= 0 ? 'gain' : 'loss'}`);
        cost.style.left = `${at(h.cost)}%`;
        now.style.left = `${at(h.price)}%`;
        bar.style.left = `${Math.min(at(h.cost), at(h.price))}%`;
        bar.style.width = `${Math.abs(at(h.cost) - at(h.price))}%`;
        const track = el('div', 'exit-track', bar, cost, now);
        track.title = `成本 ${money(h.cost, 2)}，现价 ${money(h.price, 2)}`;
        return el('div', 'exit-plan', track, el('div', 'exit-ends',
            el('span', '', `止损 ${money(h.stop_loss, 2)}（${signed((h.stop_loss / h.price - 1) * 100, 1)}）`),
            el('span', '', `止盈 ${money(h.take_profit, 2)}（${signed((h.take_profit / h.price - 1) * 100, 1)}）`)));
    }

    async decisions() {
        const data = await this.fetchChanged('day', `/agent/day${this.day ? `?date=${this.day}` : ''}`);
        if (!data) return;
        this.dates = data.dates;
        const select = document.getElementById('day-select');
        select.replaceChildren(...data.dates.map(date => new Option(date, date, false, date === data.date)));
        const index = data.dates.indexOf(data.date);
        document.getElementById('day-prev').disabled = index < 0 || index >= data.dates.length - 1;
        document.getElementById('day-next').disabled = index <= 0;
        document.getElementById('day-note').textContent = data.decisions.length ? `共 ${data.decisions.length} 轮` : '';
        document.getElementById('day-reflection').hidden = !data.reflection;
        document.getElementById('day-reflection-text').textContent = data.reflection || '';
        document.getElementById('day-exits').hidden = !data.exits.length;
        document.getElementById('day-exit-rows').replaceChildren(...data.exits.map(order => this.orderLine(order, true)));
        document.getElementById('round-list').replaceChildren(...(data.decisions.length
            ? data.decisions.map(round => el('article', 'card round', ...this.roundBody(round)))
            : [el('p', 'empty-state', '这一天没有决策记录。')]));
    }

    openDay(date) {
        this.day = date === this.dates[0] ? null : date;
        this.app.loadCurrentTab();
    }

    stepDay(step) {
        const date = this.dates[this.dates.indexOf(document.getElementById('day-select').value) + step];
        if (date) this.openDay(date);
    }

    roundBody(round, date = '') {
        const trades = round.actions.filter(action => action.action !== 'hold');
        const holds = round.actions.filter(action => action.action === 'hold');
        const failed = round.status !== 'done' && round.status !== 'started';
        const swap = round.swap_check;
        return [
            el('header', 'round-head', el('time', '', `${date} ${round.time}`.trim()), el('span', '', round.trigger),
                el('span', failed ? 'red-text' : '', STATUS[round.status] || round.status),
                el('span', 'agent-note', `${round.latency_seconds} 秒 · ${money(round.tokens)} token`)),
            round.market_view ? el('p', 'round-view', round.market_view) : null,
            failed && round.error ? el('p', 'agent-text', `原因：${round.error}`) : null,
            ...trades.map(action => this.tradeCard(action, round.orders.filter(order => order.code === action.code && order.side === action.action))),
            !failed && !trades.length ? el('p', 'agent-text', '本轮没有买卖。') : null,
            holds.length ? el('p', 'agent-text', el('b', '', '继续持有　'), holds.map(action => action.name).join('、')) : null,
            swap ? el('p', 'agent-text', el('b', '', '换股比较　'), `最弱持仓 ${swap.weakest}，新候选 ${swap.challenger || '无'}：${swap.swap ? '换' : '不换'}。${swap.reason}`) : null,
            round.plan ? el('p', 'agent-text', el('b', '', '接下来　'), round.plan) : null,
            round.screens.length ? el('details', 'screen-list', el('summary', '', `这一轮用了 ${round.screens.length} 组筛选条件`),
                el('ul', '', ...round.screens.map(screen => el('li', '', `${screen.name}：命中 ${screen.matched} 只`)))) : null,
        ].filter(Boolean);
    }

    tradeCard(action, orders) {
        const buy = action.action === 'buy';
        return el('div', 'trade', el('p', 'trade-head', el('b', `side ${action.action}`, buy ? '买入' : '卖出'), el('strong', '', `${action.name} ${action.code}`),
            el('span', 'agent-note', [buy && known(action.target_weight) ? `目标占比 ${(action.target_weight * 100).toFixed(0)}%` : '', action.setup].filter(Boolean).join(' · '))),
        action.thesis ? el('p', 'agent-text', action.thesis) : null, orders.length ? el('ul', 'order-list', ...orders.map(order => this.orderLine(order))) : null);
    }

    orderLine(order, named = false) {
        const deal = order.status === 'filled' ? ` ${money(order.shares)} 股，成交价 ${money(order.price, 2)}` : '';
        const result = known(order.pnl_pct) && order.status === 'filled' ? el('span', tone(order.pnl_pct), ` 盈亏 ${signed(order.pnl_pct)}`) : null;
        const why = order.exit_kind ? EXIT[order.exit_kind] || '退出计划' : order.status !== 'filled' ? order.reason : '';
        return el('li', order.status, named ? `${order.time} ${order.name} ${order.code} ` : '', el('b', '', ORDER[order.status] || order.status), deal, result, why ? `：${why}` : '');
    }

    async playbook() {
        const data = await this.fetchChanged('playbook', '/agent/playbook');
        if (!data) return;
        const active = data.lessons.filter(lesson => lesson.status === 'active'), retired = data.lessons.filter(lesson => lesson.status !== 'active');
        const cards = active.map(lesson => this.lessonCard(lesson));
        if (retired.length) cards.push(el('details', 'screen-list', el('summary', '', `已作废的 ${retired.length} 条`), el('div', 'round-list', ...retired.map(lesson => this.lessonCard(lesson)))));
        document.getElementById('lesson-list').replaceChildren(...(cards.length ? cards : [el('p', 'empty-state', '还没有经验。每个交易日收盘后复盘一次，有证据才会写。')]));
        document.getElementById('setup-rows').replaceChildren(...(data.setups.length
            ? data.setups.map(s => row(s.setup, s.n, el('span', tone(s.mean_excess), signed(s.mean_excess)), `${(s.win_rate * 100).toFixed(0)}%`))
            : [row('买入满 5 个交易日后开始统计', '-', '-', '-')]));
    }

    lessonCard(lesson) {
        const stats = lesson.stats;
        return el('article', `card lesson ${lesson.verified ? 'verified' : ''}`,
            el('header', 'round-head', el('b', '', `#${lesson.id}`), el('span', lesson.verified ? 'badge on' : 'badge', lesson.verified ? '通过历史验证，参与决策' : '没有通过历史验证，不参与决策'),
                el('span', 'agent-note', `写于 ${lesson.created.slice(0, 10)}${lesson.expires ? `，${lesson.expires.slice(0, 10)} 到期` : ''}`)),
            el('p', 'round-view', lesson.text),
            lesson.evidence ? el('p', 'agent-text', el('b', '', '证据　'), lesson.evidence.replace(/^证据[:：]\s*/, '')) : null,
            lesson.falsification ? el('p', 'agent-text', el('b', '', '什么时候作废　'), lesson.falsification) : null,
            stats ? el('p', 'agent-text', el('b', '', '用过之后　'), `${stats.n} 笔，5 日平均超额 ${signed(stats.mean_excess)}，胜率 ${(stats.win_rate * 100).toFixed(0)}%`) : null);
    }

    async health() {
        const data = await this.fetchChanged('status', '/status');
        if (!data) return;
        document.getElementById('health-list').replaceChildren(...data.items.map(item => el('article', `health-card ${item.ok ? '' : 'degraded'}`,
            el('header', '', el('span'), el('b', '', item.ok ? '正常' : '异常')), el('h2', '', item.name), el('p', '', item.detail))));
        const usage = [...data.token_usage].reverse();
        document.getElementById('token-note').textContent = usage.length ? '决策与复盘合计' : '还没有模型调用';
        document.getElementById('token-rows').replaceChildren(...data.token_usage.map(u => row(u.day, money(u.prompt_tokens), money(u.completion_tokens), money(u.total))));
        document.getElementById('token-chart').hidden = !usage.length;
        const chart = usage.length && this.chart('token-chart');
        chart && chart.setOption({
            grid: { left: 58, right: 16, top: 12, bottom: 28 },
            tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' }, valueFormatter: value => `${money(value)} token` },
            xAxis: { type: 'category', data: usage.map(u => u.day.slice(5)), axisLabel: { fontSize: 12 } },
            yAxis: { type: 'value', axisLabel: { fontSize: 12, formatter: value => value >= 10000 ? `${value / 10000}万` : value } },
            series: [{ name: '合计', type: 'bar', barMaxWidth: 28, data: usage.map(u => u.total), itemStyle: { color: chartColors.accent, borderRadius: [4, 4, 0, 0] } }],
        }, true);
    }
}
