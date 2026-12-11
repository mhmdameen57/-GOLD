// Theme (P4-T04): 'system' | 'light' | 'dark'. early-init.js applies the saved value before paint.
import { load, save } from './storage.js';

const THEMES = ['system', 'light', 'dark'];
const media = globalThis.matchMedia?.('(prefers-color-scheme: dark)');

export function getThemePreference() {
  const saved = load('theme');
  return THEMES.includes(saved) ? saved : 'system';
}

/** The theme actually shown: 'light' or 'dark'. */
export function getResolvedTheme() {
  const pref = getThemePreference();
  if (pref !== 'system') return pref;
  return media?.matches ? 'dark' : 'light';
}

function notify() {
  document.dispatchEvent(new CustomEvent('themechange', { detail: { theme: getResolvedTheme() } }));
}

export function setTheme(theme) {
  const pref = THEMES.includes(theme) ? theme : 'system';
  save('theme', pref === 'system' ? null : pref);
  const root = document.documentElement;
  if (pref === 'system') delete root.dataset.theme;
  else root.dataset.theme = pref;
  notify();
}

/** Flip between light and dark (from whatever is currently shown). */
export function toggleTheme() {
  setTheme(getResolvedTheme() === 'dark' ? 'light' : 'dark');
}

export function initTheme() {
  // Follow OS changes while the preference is 'system'.
  media?.addEventListener('change', () => {
    if (getThemePreference() === 'system') notify();
  });
}

/** Read a CSS custom property's current value (used by the chart, which draws on canvas). */
export function cssVar(name, el = document.documentElement) {
  return getComputedStyle(el).getPropertyValue(name).trim();
}

/** "#8a5f00" → "rgba(138, 95, 0, 0.2)": canvas colours need the alpha baked in. */
export function withAlpha(color, alpha) {
  let hex = color.replace('#', '');
  if (hex.length === 3) hex = [...hex].map((c) => c + c).join('');
  if (!/^[0-9a-f]{6}$/i.test(hex)) return color;
  const [r, g, b] = [0, 2, 4].map((i) => parseInt(hex.slice(i, i + 2), 16));
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}
