import { registerChartTheme } from './chart-theme.js?v=2026122501';
import { AgentTabs } from './modules/agent.js?v=2026122501';
import { LotteryTabs } from './modules/lottery.js?v=2026122301';

const REFRESH_MS = 30000;

class App {
    constructor() {
        this.apiBase = '/api';
        this.currentTab = 'dashboard';
        const agent = new AgentTabs(this);
        const lottery = new LotteryTabs(this);
        this.tabs = Object.fromEntries([
            ...['dashboard', 'decisions', 'playbook', 'health'].map(name => [name, agent.view(name)]),
            ...['lottery', 'lottery-games', 'lottery-ledger', 'lottery-method'].map(name => [name, lottery.view(name)]),
        ]);
        this.init();
    }

    init() {
        registerChartTheme();
        document.querySelectorAll('.nav-btn').forEach(button => {
            const label = button.textContent.trim();
            button.setAttribute('aria-label', label);
            button.title = label;
            button.addEventListener('click', () => this.switchTab(button.dataset.tab));
        });
        document.querySelectorAll('[data-navigate]').forEach(button => button.addEventListener('click', () => this.switchTab(button.dataset.navigate)));
        document.getElementById('refresh-dashboard').addEventListener('click', () => this.refresh());
        window.addEventListener('hashchange', () => this.switchTab(location.hash.slice(1) || 'dashboard', false));
        document.addEventListener('visibilitychange', () => { if (!document.hidden) this.refresh(); });
        window.setInterval(() => { if (!document.hidden) this.refresh(); }, REFRESH_MS);
        this.switchTab(location.hash.slice(1) || 'dashboard', false);
        this.refreshStatus();
        window.lucide?.createIcons();
    }

    switchTab(name, updateHash = true) {
        if (!this.tabs[name]) name = 'dashboard';
        document.querySelectorAll('.nav-btn').forEach(button => {
            const active = button.dataset.tab === name;
            button.classList.toggle('active', active);
            if (!active) { button.removeAttribute('aria-current'); return; }
            button.setAttribute('aria-current', 'page');
            this.setText('workspace-section', button.textContent.trim());
            this.setText('workspace-domain', button.dataset.domain === 'lottery' ? '体彩 NBA' : 'A 股模拟盘');
        });
        document.querySelectorAll('.tab-content').forEach(section => section.classList.toggle('active', section.id === `tab-${name}`));
        this.currentTab = name;
        if (updateHash) history.replaceState(null, '', `#${name}`);
        this.loadCurrentTab();
    }

    async refresh() {
        const button = document.getElementById('refresh-dashboard');
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        await Promise.all([this.refreshStatus(), this.loadCurrentTab()]);
        button.disabled = false;
        button.setAttribute('aria-busy', 'false');
    }

    async loadCurrentTab() {
        try {
            await this.tabs[this.currentTab].load();
            this.showDataNotice('');
        } catch (error) {
            console.error('Tab loading failed:', error);
            this.showDataNotice('数据暂时读取失败，页面上显示的可能是上一次的内容。');
        }
    }

    async refreshStatus() {
        const dot = document.getElementById('status-pulse');
        try {
            const status = await this.getJson('/status');
            const failed = status.items.filter(item => !item.ok).length;
            const label = status.paused ? 'AI 已暂停交易' : !status.enabled ? 'AI 未启用' : failed ? `${failed} 项运行异常` : 'AI 运行正常';
            dot.className = `state-dot ${failed ? 'danger' : status.paused || !status.enabled ? 'degraded' : ''}`;
            this.setText('header-trader-state', label);
            this.setText('overview-model', `模型 ${status.model}`);
            this.setText('workspace-sync', `更新于 ${new Date(status.snapshot_at).toLocaleTimeString('zh-CN', { hour12: false })}`);
            this.setText('footer-update-time', `更新时间 ${new Date(status.snapshot_at).toLocaleString('zh-CN', { hour12: false })}`);
        } catch (error) {
            console.error('Status failed:', error);
            dot.className = 'state-dot unavailable';
            this.setText('header-trader-state', '状态暂时读取失败');
            this.setText('workspace-sync', '同步失败');
        }
    }

    async getJson(path) {
        const response = await fetch(this.apiBase + path, { signal: AbortSignal.timeout(20000) });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
    }

    showDataNotice(message) {
        const notice = document.getElementById('data-notice');
        notice.hidden = !message;
        notice.textContent = message;
    }

    setText(id, value) {
        const element = document.getElementById(id);
        if (element) element.textContent = value;
    }
}

window.addEventListener('DOMContentLoaded', () => { window.app = new App(); });
