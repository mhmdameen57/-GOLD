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
