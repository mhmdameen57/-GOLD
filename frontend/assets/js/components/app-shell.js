// <app-shell>: top bar + sidebar navigation + <main>. The page's own children are moved into <main>.
// Static labels use data-i18n so i18n.applyTranslations() updates them on language change.
import { logout } from '../core/auth.js';
import { define, h, icon } from '../core/dom.js';
import { getLanguage, setLanguage, t } from '../core/i18n.js';
import { store } from '../core/store.js';
import { getResolvedTheme, toggleTheme } from '../core/theme.js';
import './kill-switch.js';
import './status-badge.js';

// Grouped by job: what the trader does every session first, analysis next, setup last.
const NAV = [
  {
    labelKey: 'nav.group_trading',
    items: [
      { href: '/', key: 'dashboard', icon: 'dashboard' },
      { href: '/signals.html', key: 'signals', icon: 'signal' },
      { href: '/trades.html', key: 'trades', icon: 'trades' },
    ],
  },
  {
    labelKey: 'nav.group_analysis',
    items: [
      { href: '/performance.html', key: 'performance', icon: 'performance' },
      { href: '/backtest.html', key: 'backtest', icon: 'backtest' },
    ],
  },
  {
    labelKey: 'nav.group_system',
    items: [
      { href: '/settings.html', key: 'settings', icon: 'settings' },
      { href: '/guide.html', key: 'guide', icon: 'info' },
      { href: '/admin.html', key: 'admin', icon: 'admin', role: 'admin' },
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

function normalizePath(p) {
  return p.replace(/\/index\.html$/, '/').replace(/\.html$/, '') || '/';
}

export class AppShell extends HTMLElement {
  #built = false;
  #toggle = null;
  #nav = null;
  #themeBtn = null;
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

    this.#toggle = h(
      'button',
      {
        type: 'button',
        class: 'icon-btn nav-toggle',
        'aria-controls': 'app-nav',
        'aria-expanded': 'false',
        'data-i18n-attr': 'aria-label:nav.open',
        'aria-label': t('nav.open'),
        onClick: () => this.#setNavOpen(!this.hasAttribute('data-nav-open')),
      },
      icon('menu'),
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
        class: 'btn btn-ghost btn-sm',
        'data-i18n': 'prefs.language',
        'data-i18n-attr': 'aria-label:prefs.language_label',
        'aria-label': t('prefs.language_label'),
        onClick: () => setLanguage(getLanguage() === 'ar' ? 'en' : 'ar'),
      },
      t('prefs.language'),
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
    const account = h('p', { class: 'sidebar-email', 'data-account': '' });
    const avatar = h('span', { class: 'avatar', 'aria-hidden': 'true' });

    const link = (item) =>
      h(
        'li',
        { dataset: item.role ? { role: item.role } : undefined, hidden: Boolean(item.role) },
        h(
          'a',
          {
            class: 'nav-link',
            href: item.href,
            'aria-current': normalizePath(item.href) === current ? 'page' : null,
            onClick: () => this.#setNavOpen(false),
          },
          icon(item.icon),
          h('span', { 'data-i18n': `nav.${item.key}` }, t(`nav.${item.key}`)),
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

    this.#nav = h(
      'nav',
      {
        id: 'app-nav',
        class: 'sidebar',
        'data-i18n-attr': 'aria-label:nav.label',
        'aria-label': t('nav.label'),
      },
      brand('sidebar-brand'),
      h('div', { class: 'nav-groups' }, groups),
      h('div', { class: 'sidebar-account' }, avatar, account),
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
        h(
          'div',
          { class: 'topbar-actions' },
          connection,
          this.#themeBtn,
          langBtn,
          document.createElement('kill-switch'),
          logoutBtn,
        ),
      ),
      this.#nav,
      h('div', { class: 'nav-backdrop', onClick: () => this.#setNavOpen(false) }),
      main,
    );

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
    const renderRole = (user) => {
      for (const li of this.#nav.querySelectorAll('li[data-role]'))
        li.hidden = user?.role !== li.dataset.role;
      account.textContent = user?.email ?? '';
      account.title = user?.email ? t('auth.signed_in_as', { email: user.email }) : '';
      avatar.textContent = user?.email?.[0]?.toUpperCase() ?? '';
      avatar.hidden = !user?.email;
      logoutBtn.title = user?.email ?? '';
    };
    const onKey = (e) => {
      if (e.key === 'Escape' && this.hasAttribute('data-nav-open')) {
        this.#setNavOpen(false);
        this.#toggle.focus();
      }
    };
    const desktop = matchMedia('(width > 1024px)');
    const onViewport = () => desktop.matches && this.#setNavOpen(false);
    const onLanguage = () => {
      renderConnection(store.get('connection'));
      renderTheme();
      renderRole(store.get('user'));
    };

    document.addEventListener('keydown', onKey);
    document.addEventListener('themechange', renderTheme);
    document.addEventListener('languagechange', onLanguage);
    desktop.addEventListener('change', onViewport);
    this.#disposers.push(
      () => document.removeEventListener('keydown', onKey),
      () => document.removeEventListener('themechange', renderTheme),
      () => document.removeEventListener('languagechange', onLanguage),
      () => desktop.removeEventListener('change', onViewport),
      store.subscribe('connection', renderConnection, { immediate: true }),
      store.subscribe('user', renderRole, { immediate: true }),
      store.subscribe('mock', (on) => (mockBanner.hidden = !on)),
    );
    renderTheme();
    this.setAttribute('data-ready', '');
  }

  #setNavOpen(open) {
    this.toggleAttribute('data-nav-open', open);
    this.#toggle.setAttribute('aria-expanded', String(open));
    const key = open ? 'nav.close' : 'nav.open';
    this.#toggle.dataset.i18nAttr = `aria-label:${key}`;
    this.#toggle.setAttribute('aria-label', t(key));
    if (open) this.#nav.querySelector('.nav-link')?.focus();
  }
}

define('app-shell', AppShell);
