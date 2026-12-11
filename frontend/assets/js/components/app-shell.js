// <app-shell>: the application frame (redesign 2026-12, v2).
//  - Dark navigation rail on the inline-start side; collapsible to icons on desktop (remembered),
//    an off-canvas drawer on tablets and phones.
//  - Market bar on top: live XAU/USD quote, the account at a glance (admins), alerts, connection,
//    theme, language, kill switch and sign out.
//  - Bottom tab bar on tablets and phones with the four most used pages.
// The page's own children are moved into <main>. Static labels use data-i18n so a language change
// re-translates them.
import { logout } from '../core/auth.js';
import { clearAlerts, describeAlert, markAlertsRead } from '../core/alerts.js';
import { define, h, icon } from '../core/dom.js';
import { formatMoney, formatPrice, formatTime } from '../core/format.js';
import { getLanguage, setLanguage, t } from '../core/i18n.js';
import { load, save } from '../core/storage.js';
import { store } from '../core/store.js';
import { getResolvedTheme, toggleTheme } from '../core/theme.js';
import { bidiText } from '../core/ui.js';
import './kill-switch.js';
import './status-badge.js';

// Grouped by job: the trading loop first, then the market, analysis, and setup last.
// `role`: only that role sees the item (the server answers 403 to others).
// `tab`: candidate for the bottom tab bar on small screens (the first four visible are used);
// a string is a shorter label key for the bar.
const NAV = [
  {
    labelKey: 'nav.group_trading',
    items: [
      { href: '/', key: 'dashboard', icon: 'dashboard', tab: true },
      { href: '/signals.html', key: 'signals', icon: 'signal', tab: true },
      { href: '/trades.html', key: 'trades', icon: 'trades', role: 'admin', tab: true },
    ],
  },
  {
    labelKey: 'nav.group_market',
    items: [
      { href: '/levels.html', key: 'levels', icon: 'layers', tab: 'nav.levels_short' },
      { href: '/calendar.html', key: 'calendar', icon: 'calendar', tab: 'nav.calendar_short' },
    ],
  },
  {
    labelKey: 'nav.group_analysis',
    items: [
      { href: '/performance.html', key: 'performance', icon: 'performance', role: 'admin' },
      { href: '/backtest.html', key: 'backtest', icon: 'backtest' },
      { href: '/reports.html', key: 'reports', icon: 'report' },
    ],
  },
  {
    labelKey: 'nav.group_system',
    items: [
      { href: '/settings.html', key: 'settings', icon: 'settings' },
      { href: '/admin.html', key: 'admin', icon: 'admin', role: 'admin' },
      { href: '/audit.html', key: 'audit', icon: 'history', role: 'admin' },
      { href: '/guide.html', key: 'guide', icon: 'info' },
    ],
  },
];

const CONNECTION_TONES = {
  open: 'success',
  connecting: 'info',
  reconnecting: 'warning',
  closed: 'danger',
  idle: 'neutral',
};

const RAIL_KEY = 'rail';

function normalizePath(p) {
  return p.replace(/\/index\.html$/, '/').replace(/\.html$/, '') || '/';
}

const label = (key, cls = 'nav-text') => h('span', { class: cls, 'data-i18n': key }, t(key));

export class AppShell extends HTMLElement {
  #built = false;
  #toggle = null;
  #opener = null;
  #nav = null;
  #themeBtn = null;
  #railBtn = null;
  #disposers = [];

  connectedCallback() {
    if (!this.#built) this.#build();
  }

  disconnectedCallback() {
    this.#disposers.forEach((d) => d());
    this.#disposers = [];
    this.#built = false;
  }

  #build() {
    this.#built = true;
    const content = [...this.childNodes];
    const current = normalizePath(location.pathname);
    const isCurrent = (href) => normalizePath(href) === current;

    // --- Navigation rail ------------------------------------------------------------------
    this.#toggle = h(
      'button',
      {
        type: 'button',
        class: 'icon-btn nav-toggle',
        'aria-controls': 'app-nav',
        'aria-expanded': 'false',
        'data-i18n-attr': 'aria-label:nav.open',
        'aria-label': t('nav.open'),
        onClick: (e) => this.#setNavOpen(!this.hasAttribute('data-nav-open'), e.currentTarget),
      },
      icon('menu'),
    );

    this.#railBtn = h(
      'button',
      {
        type: 'button',
        class: 'rail-toggle',
        'aria-controls': 'app-nav',
        onClick: () => this.#setRail(!this.hasAttribute('data-rail-collapsed'), true),
      },
      icon('sidebar'),
    );

    const link = (item) =>
      h(
        'li',
        { dataset: item.role ? { role: item.role } : undefined, hidden: Boolean(item.role) },
        h(
          'a',
          {
            class: 'nav-link',
            href: item.href,
            'aria-current': isCurrent(item.href) ? 'page' : null,
            dataset: { key: item.key },
            onClick: () => this.#setNavOpen(false),
          },
          icon(item.icon),
          label(`nav.${item.key}`),
        ),
      );
    const groups = NAV.map((group, i) =>
      h(
        'div',
        { class: 'nav-group' },
        h(
          'p',
          { class: 'nav-group-label', id: `nav-group-${i}`, 'data-i18n': group.labelKey },
          t(group.labelKey),
        ),
        h(
          'ul',
          { class: 'nav-list', role: 'list', 'aria-labelledby': `nav-group-${i}` },
          group.items.map(link),
        ),
      ),
    );
    const brand = (cls) =>
      h(
        'a',
        {
          class: `brand ${cls}`,
          href: '/',
          'aria-label': t('app.name'),
          'data-i18n-attr': 'aria-label:app.name',
        },
        h('span', { class: 'brand-mark', 'aria-hidden': 'true' }, 'Au'),
        h(
          'span',
          { class: 'brand-text' },
          h('span', { class: 'brand-name', 'data-i18n': 'app.name' }, t('app.name')),
          h('span', { class: 'brand-symbol num', 'data-i18n': 'app.symbol' }, t('app.symbol')),
        ),
      );

    const account = h('p', { class: 'sidebar-email', 'data-account': '' });
    const avatar = h('span', { class: 'avatar', 'aria-hidden': 'true' });

    // Installable app: shown only when the browser offers it (early-init.js keeps the offer).
    const installBtn = h(
      'button',
      {
        type: 'button',
        class: 'nav-link install-btn',
        hidden: true,
        onClick: async () => {
          const offer = window.__installPrompt;
          if (!offer) return;
          offer.prompt();
          await offer.userChoice.catch(() => null);
          window.__installPrompt = null;
          renderInstall();
        },
      },
      icon('external'),
      label('app.install'),
    );
    const renderInstall = () => {
      installBtn.hidden = !window.__installPrompt;
    };

    this.#nav = h(
      'nav',
      {
        id: 'app-nav',
        class: 'sidebar',
        'data-i18n-attr': 'aria-label:nav.label',
        'aria-label': t('nav.label'),
      },
      h('div', { class: 'sidebar-head' }, brand('sidebar-brand'), this.#railBtn),
      h('div', { class: 'nav-groups' }, groups),
      installBtn,
      h('div', { class: 'sidebar-account' }, avatar, account),
    );

    // --- Market bar -----------------------------------------------------------------------
    const price = h('span', { class: 'ticker-price num' }, '—');
    const arrow = h('span', { class: 'ticker-arrow' });
    const spread = h('span', { class: 'num' }, '—');
    const ticker = h(
      'div',
      {
        class: 'ticker',
        role: 'group',
        'data-i18n-attr': 'aria-label:shell.market',
        'aria-label': t('shell.market'),
      },
      h('span', { class: 'ticker-symbol num', 'data-i18n': 'app.symbol' }, t('app.symbol')),
      h('span', { class: 'ticker-quote' }, price, arrow),
      h('span', { class: 'ticker-meta' }, label('shell.spread', 'ticker-meta-label'), spread),
    );

    const kpi = (key) => {
      const value = h('dd', { class: 'num' }, '—');
      return {
        value,
        el: h('div', { class: 'acct-item' }, h('dt', { 'data-i18n': key }, t(key)), value),
      };
    };
    const balance = kpi('shell.balance');
    const equity = kpi('shell.equity');
    const today = kpi('shell.today');
    const acct = h(
      'dl',
      {
        class: 'acct',
        hidden: true,
        'data-i18n-attr': 'aria-label:shell.account',
        'aria-label': t('shell.account'),
      },
      balance.el,
      equity.el,
      today.el,
    );

    const connection = document.createElement('status-badge');
    connection.setAttribute('aria-live', 'polite');

    this.#themeBtn = h('button', {
      type: 'button',
      class: 'icon-btn',
      onClick: () => toggleTheme(),
    });

    const langBtn = h(
      'button',
      {
        type: 'button',
        class: 'btn btn-ghost btn-sm lang-btn',
        'data-i18n': 'prefs.language',
        'data-i18n-attr': 'aria-label:prefs.language_label',
        'aria-label': t('prefs.language_label'),
        onClick: () => setLanguage(getLanguage() === 'ar' ? 'en' : 'ar'),
      },
      t('prefs.language'),
    );

    // Alerts: a bell with an unread count and a popover list (light-dismiss, Esc to close).
    const alertCount = h('span', { class: 'bell-count num', hidden: true });
    const alertList = h('ol', { class: 'alerts-list', role: 'list' });
    const alertEmpty = h(
      'div',
      { class: 'alerts-empty' },
      h(
        'p',
        { class: 'alerts-empty-title', 'data-i18n': 'alerts.empty_title' },
        t('alerts.empty_title'),
      ),
      h('p', { class: 'muted text-sm', 'data-i18n': 'alerts.empty' }, t('alerts.empty')),
    );
    const panel = h(
      'section',
      {
        id: 'alerts-panel',
        class: 'alerts-panel',
        popover: 'auto',
        'aria-labelledby': 'alerts-title',
        onToggle: (e) => e.newState === 'closed' && markAlertsRead(),
      },
      h(
        'header',
        { class: 'alerts-head' },
        h('h2', { id: 'alerts-title', 'data-i18n': 'alerts.title' }, t('alerts.title')),
        h(
          'button',
          {
            type: 'button',
            class: 'btn btn-ghost btn-sm',
            'data-i18n': 'alerts.clear',
            onClick: () => clearAlerts(),
          },
          t('alerts.clear'),
        ),
      ),
      alertEmpty,
      alertList,
      h('p', { class: 'alerts-scope', 'data-i18n': 'alerts.scope' }, t('alerts.scope')),
    );
    const bell = h(
      'button',
      {
        type: 'button',
        class: 'icon-btn bell',
        popovertarget: 'alerts-panel',
        'aria-label': t('alerts.open'),
      },
      icon('bell'),
      alertCount,
    );

    const logoutBtn = h(
      'button',
      {
        type: 'button',
        class: 'icon-btn',
        'data-logout': '',
        'data-i18n-attr': 'aria-label:nav.logout',
        'aria-label': t('nav.logout'),
        onClick: () => logout(),
      },
      icon('logout', { flip: true }),
    );

    // --- Bottom tab bar (small screens) ---------------------------------------------------
    const tabList = h('ul', { class: 'tabbar-list', role: 'list' });
    const moreBtn = h(
      'button',
      {
        type: 'button',
        class: 'tabbar-link',
        'aria-controls': 'app-nav',
        'aria-expanded': 'false',
        onClick: (e) => this.#setNavOpen(true, e.currentTarget),
      },
      icon('more'),
      label('nav.more', 'tabbar-text'),
    );
    const tabbar = h(
      'nav',
      { class: 'tabbar', 'data-i18n-attr': 'aria-label:nav.tabbar', 'aria-label': t('nav.tabbar') },
      tabList,
      moreBtn,
    );

    // Mock mode is sticky (it survives navigation), so the banner must be obvious and offer
    // the way back to the real API.
    const exitMock = new URL(location.href);
    exitMock.searchParams.set('mock', '0');
    const mockBanner = h(
      'div',
      { class: 'mock-banner', role: 'status', hidden: !store.get('mock') },
      h('span', { 'data-i18n': 'app.mock_banner' }, t('app.mock_banner')),
      h(
        'a',
        {
          class: 'btn btn-sm',
          href: exitMock.pathname + exitMock.search,
          'data-i18n': 'app.mock_exit',
        },
        t('app.mock_exit'),
      ),
    );

    const main = h('main', { id: 'main', class: 'main', tabindex: '-1' }, mockBanner, content);

    this.replaceChildren(
      h(
        'a',
        { class: 'skip-link', href: '#main', 'data-i18n': 'app.skip_to_content' },
        t('app.skip_to_content'),
      ),
      h(
        'header',
        { class: 'topbar' },
        this.#toggle,
        brand('topbar-brand'),
        h('div', { class: 'market' }, ticker, acct),
        h(
          'div',
          { class: 'topbar-actions' },
          connection,
          this.#themeBtn,
          langBtn,
          bell,
          document.createElement('kill-switch'),
          logoutBtn,
        ),
      ),
      this.#nav,
      h('div', { class: 'nav-backdrop', onClick: () => this.#setNavOpen(false) }),
      main,
      tabbar,
      panel,
    );

    // --- Renderers ------------------------------------------------------------------------
    let lastPrice = null;
    const renderTick = (tick) => {
      const value = tick?.price ?? tick?.bid;
      if (typeof value !== 'number') return;
      price.textContent = formatPrice(value);
      if (lastPrice !== null && value !== lastPrice) {
        const dir = value > lastPrice ? 'up' : 'down';
        ticker.dataset.dir = dir;
        arrow.replaceChildren(
          icon(dir === 'up' ? 'arrow-up' : 'arrow-down', { label: t(`shell.${dir}`) }),
        );
        // Restart the flash on every change.
        price.classList.remove('flash');
        void price.offsetWidth;
        price.classList.add('flash');
      }
      lastPrice = value;
      if (typeof tick.ask === 'number' && typeof tick.bid === 'number') {
        spread.textContent = formatPrice(tick.ask - tick.bid);
      }
    };
    const renderAccount = (a) => {
      const show = Boolean(a) && store.get('user')?.role === 'admin';
      acct.hidden = !show;
      if (!show) return;
      balance.value.textContent = formatMoney(a.balance);
      equity.value.textContent = formatMoney(a.equity);
      const pnl = a.realized_today;
      today.value.textContent = formatMoney(pnl, { sign: true });
      today.value.className = `num ${pnl > 0 ? 'pnl-pos' : pnl < 0 ? 'pnl-neg' : ''}`;
    };
    const renderAlerts = (list = []) => {
      const unread = list.filter((a) => !a.read).length;
      alertCount.hidden = unread === 0;
      alertCount.textContent = unread > 9 ? '9+' : String(unread);
      bell.setAttribute(
        'aria-label',
        unread ? t('alerts.open_unread', { count: unread }) : t('alerts.open'),
      );
      bell.toggleAttribute('data-unread', unread > 0);
      alertEmpty.hidden = list.length > 0;
      alertList.replaceChildren(
        ...list.map((alert) => {
          const { tone, text, href } = describeAlert(alert);
          return h(
            'li',
            { class: 'alert-item', dataset: { tone, unread: alert.read ? null : '' } },
            h('span', { class: 'alert-dot', 'aria-hidden': 'true' }),
            h(
              'div',
              { class: 'alert-body' },
              h('p', {}, bidiText(text)),
              h(
                'p',
                { class: 'alert-meta' },
                h('time', { class: 'num', datetime: alert.at }, formatTime(alert.at)),
                href ? h('a', { href, 'data-i18n': 'alerts.view' }, t('alerts.view')) : null,
              ),
            ),
          );
        }),
      );
    };
    const renderConnection = (status) => {
      connection.setAttribute('tone', CONNECTION_TONES[status] ?? 'neutral');
      connection.toggleAttribute('pulse', status === 'connecting' || status === 'reconnecting');
      connection.textContent = t(`connection.${status}`);
    };
    const renderTheme = () => {
      const dark = getResolvedTheme() === 'dark';
      this.#themeBtn.replaceChildren(icon(dark ? 'sun' : 'moon'));
      this.#themeBtn.setAttribute(
        'aria-label',
        t(dark ? 'prefs.theme_to_light' : 'prefs.theme_to_dark'),
      );
    };
    const renderTabs = (user) => {
      const items = NAV.flatMap((g) => g.items)
        .filter((item) => item.tab && (!item.role || item.role === user?.role))
        .slice(0, 4);
      tabList.replaceChildren(
        ...items.map((item) =>
          h(
            'li',
            {},
            h(
              'a',
              {
                class: 'tabbar-link',
                href: item.href,
                'aria-current': isCurrent(item.href) ? 'page' : null,
              },
              icon(item.icon),
              label(typeof item.tab === 'string' ? item.tab : `nav.${item.key}`, 'tabbar-text'),
            ),
          ),
        ),
      );
    };
    const renderRole = (user) => {
      for (const li of this.#nav.querySelectorAll('li[data-role]'))
        li.hidden = user?.role !== li.dataset.role;
      account.textContent = user?.email ?? '';
      account.title = user?.email ? t('auth.signed_in_as', { email: user.email }) : '';
      avatar.textContent = user?.email?.[0]?.toUpperCase() ?? '';
      avatar.hidden = !user?.email;
      logoutBtn.title = user?.email ?? '';
      renderTabs(user);
      renderAccount(store.get('account'));
    };
    const onKey = (e) => {
      if (e.key === 'Escape' && this.hasAttribute('data-nav-open')) {
        this.#setNavOpen(false);
        (this.#opener ?? this.#toggle).focus();
      }
    };
    const desktop = matchMedia('(width > 1024px)');
    const onViewport = () => desktop.matches && this.#setNavOpen(false);
    const onLanguage = () => {
      renderConnection(store.get('connection'));
      renderTheme();
      renderRole(store.get('user'));
      renderAlerts(store.get('alerts'));
      this.#setRail(this.hasAttribute('data-rail-collapsed'));
    };

    document.addEventListener('keydown', onKey);
    document.addEventListener('installready', renderInstall);
    document.addEventListener('themechange', renderTheme);
    document.addEventListener('languagechange', onLanguage);
    desktop.addEventListener('change', onViewport);
    this.#disposers.push(
      () => document.removeEventListener('keydown', onKey),
      () => document.removeEventListener('installready', renderInstall),
      () => document.removeEventListener('themechange', renderTheme),
      () => document.removeEventListener('languagechange', onLanguage),
      () => desktop.removeEventListener('change', onViewport),
      store.subscribe('connection', renderConnection, { immediate: true }),
      store.subscribe('user', renderRole, { immediate: true }),
      store.subscribe('tick', renderTick, { immediate: true }),
      store.subscribe('account', renderAccount, { immediate: true }),
      store.subscribe('alerts', renderAlerts, { immediate: true }),
      store.subscribe('mock', (on) => (mockBanner.hidden = !on)),
    );
    this.#setRail(load(RAIL_KEY) === 'collapsed');
    renderInstall();
    renderTheme();
    this.setAttribute('data-ready', '');
  }

  /** Desktop only: icons-only rail. Labels stay in the DOM (screen readers) and show as tooltips. */
  #setRail(collapsed, persist = false) {
    this.toggleAttribute('data-rail-collapsed', collapsed);
    const key = collapsed ? 'nav.expand' : 'nav.collapse';
    this.#railBtn.setAttribute('aria-expanded', String(!collapsed));
    this.#railBtn.setAttribute('aria-label', t(key));
    this.#railBtn.title = t(key);
    for (const a of this.#nav.querySelectorAll('.nav-link')) {
      if (collapsed) a.title = a.textContent;
      else a.removeAttribute('title');
    }
    if (persist) save(RAIL_KEY, collapsed ? 'collapsed' : null);
  }

  #setNavOpen(open, opener = null) {
    if (open) this.#opener = opener ?? this.#toggle;
    this.toggleAttribute('data-nav-open', open);
    for (const btn of [this.#toggle, this.querySelector('.tabbar [aria-controls]')]) {
      btn?.setAttribute('aria-expanded', String(open));
    }
    const key = open ? 'nav.close' : 'nav.open';
    this.#toggle.dataset.i18nAttr = `aria-label:${key}`;
    this.#toggle.setAttribute('aria-label', t(key));
    if (open) this.#nav.querySelector('.nav-link')?.focus();
  }
}

define('app-shell', AppShell);
