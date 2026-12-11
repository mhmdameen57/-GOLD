// P4-T01 gate: every text/background token pair must meet WCAG AA (4.5:1) in light and dark,
// and the two copies of the dark palette in tokens.css must be identical.
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../frontend/assets/css/tokens.css', import.meta.url), 'utf8');

function block(selectorRegex) {
  const m = css.match(selectorRegex);
  if (!m) throw new Error(`Block not found: ${selectorRegex}`);
  const vars = {};
  for (const [, name, value] of m[1].matchAll(/--([\w-]+):\s*([^;]+);/g)) vars[name] = value.trim();
  return vars;
}

const light = block(/^:root\s*\{([\s\S]*?)^\}/m);
const darkMedia = block(/:root:not\(\[data-theme='light'\]\)\s*\{([\s\S]*?)\n {2}\}/);
const darkAttr = block(/^:root\[data-theme='dark'\]\s*\{([\s\S]*?)^\}/m);
const dark = { ...light, ...darkAttr };

function hexToRgb(hex) {
  let h = hex.replace('#', '');
  if (h.length === 3) h = [...h].map((c) => c + c).join('');
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16));
}

function luminance(hex) {
  const [r, g, b] = hexToRgb(hex).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function ratio(a, b) {
  const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (l1 + 0.05) / (l2 + 0.05);
}

// [foreground, background] pairs actually used for text in the UI.
const PAIRS = [
  ...['bg', 'surface', 'surface-2', 'surface-3'].flatMap((bg) => [
    ['color-text', `color-${bg}`],
    ['color-text-muted', `color-${bg}`],
  ]),
  ['color-primary', 'color-surface'],
  ['color-primary', 'color-bg'],
  ['color-primary-contrast', 'color-primary'],
  ['color-primary-contrast', 'color-primary-hover'],
  ['color-text', 'color-primary-soft'], // active navigation item
  ['color-primary', 'color-primary-soft'],
  ...['buy', 'sell', 'warning', 'danger', 'success', 'info'].flatMap((k) => [
    [`color-${k}`, 'color-surface'],
    [`color-${k}`, `color-${k}-bg`],
  ]),
  ['chart-text', 'color-surface'],
  ...['nav-bg', 'nav-surface', 'nav-active'].flatMap((bg) => [
    ['color-nav-text', `color-${bg}`],
    ['color-nav-muted', `color-${bg}`],
    ['color-nav-accent', `color-${bg}`],
  ]),
];

let failures = 0;

const mismatched = Object.keys({ ...darkMedia, ...darkAttr }).filter(
  (k) => darkMedia[k] !== darkAttr[k],
);
if (mismatched.length) {
  failures++;
  console.error(`✖ Dark palettes differ in: ${mismatched.join(', ')}`);
}

for (const [theme, vars] of [
  ['light', light],
  ['dark', dark],
]) {
  for (const [fg, bg] of PAIRS) {
    const r = ratio(vars[fg], vars[bg]);
    if (r < 4.5) {
      failures++;
      console.error(`✖ [${theme}] --${fg} on --${bg}: ${r.toFixed(2)} (< 4.5)`);
    }
  }
}

if (failures) {
  process.exit(1);
}
console.log(`✔ Contrast: ${PAIRS.length * 2} pairs pass WCAG AA in light and dark; dark palettes match.`);
