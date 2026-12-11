// Loaded synchronously in <head>, before CSS paints: applies the saved theme and language
// so there is no flash of the wrong theme or text direction. External file for the strict CSP.
(() => {
  const root = document.documentElement;
  let theme = null;
  let lang = null;
  try {
    theme = localStorage.getItem('theme');
    lang = localStorage.getItem('lang');
  } catch {
    // Storage may be blocked; fall back to defaults.
  }
  if (theme === 'light' || theme === 'dark') root.dataset.theme = theme;
  if (lang === 'ar' || lang === 'en') {
    root.lang = lang;
    root.dir = lang === 'ar' ? 'rtl' : 'ltr';
  }
})();

// Installable app (PWA, sw.js). Registered on the HTTPS site only: local development and the
// end-to-end tests run on plain http and keep no worker. The browser's install offer is kept for
// the "Install app" button in the shell (app-shell.js), which may be built after it fires.
(() => {
  if (location.protocol === 'https:' && 'serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    });
  }
  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    window.__installPrompt = event;
    document.dispatchEvent(new Event('installready'));
  });
  window.addEventListener('appinstalled', () => {
    window.__installPrompt = null;
    document.dispatchEvent(new Event('installready'));
  });
})();
