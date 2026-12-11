// Underwater chart (drawdown from the running peak, in %) drawn under an <equity-chart> and
// lined up with its time axis. Shared by the performance and backtest pages.
//
// The equity chart (lightweight-charts) spaces its points evenly by index, not by time, and
// fitContent() puts point i at the middle of slot i. The SVG below uses the same slots and the
// same inline margins as the chart's plot area (measured), so a dip sits under its fall.
import { h } from '../core/dom.js';
import { formatPercent, getFormatTimeZone } from '../core/format.js';
import { getLanguage, t } from '../core/i18n.js';
import { bidiText } from '../core/ui.js';

/** "14 Jan 2026" / "14 يناير 2026" (Latin digits) for unix seconds, in the display zone. */
export function fullDay(seconds) {
  const locale = getLanguage() === 'ar' ? 'ar-u-nu-latn' : 'en-US';
  return new Intl.DateTimeFormat(locale, {
    dateStyle: 'medium',
    timeZone: getFormatTimeZone(),
  }).format(new Date(seconds * 1000));
}

const SVG_NS = 'http://www.w3.org/2000/svg';
const W = 1000;
const H = 100;

/** [{time, value}] equity → [{time, value: drawdown % (≤ 0)}]. */
export function drawdownSeries(points) {
  let peak = -Infinity;
  return (points ?? []).map((p) => {
    peak = Math.max(peak, p.value);
    return { time: p.time, value: peak > 0 ? ((p.value - peak) / peak) * 100 : 0 };
  });
}

function svg(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}

/** Copy the chart's plot-area margins (price scale width) onto the underwater box. */
function align(host, chartEl) {
  const row = chartEl?.querySelector('table tr');
  const box = chartEl?.querySelector('.equity-canvas');
  if (!row || !box) return;
  const cells = [...row.children];
  const pane = cells.reduce((a, b) => (b.offsetWidth > a.offsetWidth ? b : a), cells[0]);
  const outer = box.getBoundingClientRect();
  const inner = pane.getBoundingClientRect();
  if (!outer.width) return;
  // The canvas is always left-to-right; the box below is too (CSS), so start = left.
  host.style.setProperty('--uw-start', `${Math.max(0, inner.left - outer.left)}px`);
  host.style.setProperty('--uw-end', `${Math.max(0, outer.right - inner.right)}px`);
}

const observers = new WeakMap();

/**
 * Draw the underwater area of `points` (equity) into `host`, aligned with `chartEl`.
 * Hidden when there are fewer than two points.
 */
export function renderUnderwater(host, points, chartEl) {
  const series = drawdownSeries(points);
  host.hidden = series.length < 2;
  if (host.hidden) {
    host.replaceChildren();
    return;
  }
  const n = series.length;
  let deepest = series[0];
  for (const p of series) if (p.value < deepest.value) deepest = p;
  const depth = deepest.value < 0 ? -deepest.value : 1;
  const x = (i) => (((i + 0.5) / n) * W).toFixed(2);
  const y = (v) => ((-v / depth) * H).toFixed(2);
  const line = series.map((p, i) => `${x(i)},${y(p.value)}`).join(' L ');
  const area = `M ${x(0)},0 L ${line} L ${x(n - 1)},0 Z`;

  const pct = (v) => formatPercent(v / 100, { digits: 2 });
  const label =
    deepest.value < 0
      ? t('performance.uw_label', {
          pct: pct(deepest.value),
          date: fullDay(deepest.time),
        })
      : t('performance.uw_none');

  const plot = svg('svg', {
    class: 'uw-svg',
    viewBox: `0 0 ${W} ${H}`,
    preserveAspectRatio: 'none',
    role: 'img',
    'aria-label': label,
  });
  plot.append(
    svg('path', { class: 'uw-area', d: area }),
    svg('path', { class: 'uw-line', d: `M ${line}`, 'vector-effect': 'non-scaling-stroke' }),
    svg('line', {
      class: 'uw-zero',
      x1: 0,
      x2: W,
      y1: 0,
      y2: 0,
      'vector-effect': 'non-scaling-stroke',
    }),
  );

  host.replaceChildren(
    h(
      'div',
      { class: 'uw-head' },
      h('span', { class: 'uw-title' }, t('performance.underwater')),
      h('span', { class: 'uw-deepest' }, bidiText(label)),
    ),
    h(
      'div',
      { class: 'uw-plot' },
      plot,
      h(
        'div',
        { class: 'uw-axis', 'aria-hidden': 'true' },
        h('span', { class: 'num' }, pct(0)),
        h('span', { class: 'num' }, deepest.value < 0 ? pct(deepest.value) : ''),
      ),
    ),
  );

  const sync = () => align(host, chartEl);
  requestAnimationFrame(() => requestAnimationFrame(sync));
  if (chartEl && !observers.has(host)) {
    const ro = new ResizeObserver(sync);
    ro.observe(chartEl);
    observers.set(host, ro);
  }
}
