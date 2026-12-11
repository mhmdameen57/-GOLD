// <equity-chart>: one or more equity curves (compare up to 4 backtests) with a legend.
//   chart.setSeries([{ label: 'Run A', points: [{ time: unixSeconds, value: 10000 }, …] }, …])
import {
  AreaSeries,
  ColorType,
  LineSeries,
  createChart,
} from '../../../vendor/lightweight-charts.production.mjs';
import { define, h } from '../core/dom.js';
import { formatDay, formatMoney, formatMonth } from '../core/format.js';
import { cssVar, withAlpha } from '../core/theme.js';

const PALETTE = ['--color-primary', '--chart-ema-fast', '--chart-ema-long', '--color-buy'];

// Axis labels in the page language (the library's own are English). TickMarkType: 0 year, 1 month.
function tickLabel(time, type) {
  const at = time * 1000;
  if (type === 0) return String(new Date(at).getUTCFullYear());
  return type === 1 ? formatMonth(at) : formatDay(at);
}

export class EquityChart extends HTMLElement {
  #chart = null;
  #series = [];
  #data = [];
  #legend = null;
  #canvas = null;
  #onTheme = () => this.#applyTheme();

  connectedCallback() {
    this.#legend = h('div', { class: 'equity-legend', 'aria-hidden': 'true' });
    this.#canvas = h('div', { class: 'equity-canvas' });
    this.replaceChildren(this.#legend, this.#canvas);
    this.#chart = createChart(this.#canvas, {
      autoSize: true,
      layout: { attributionLogo: false },
      rightPriceScale: { scaleMargins: { top: 0.1, bottom: 0.1 } },
      timeScale: { timeVisible: false, tickMarkFormatter: tickLabel },
      localization: { priceFormatter: (p) => formatMoney(p) },
    });
    document.addEventListener('themechange', this.#onTheme);
    this.#applyTheme();
    this.#render();
  }

  disconnectedCallback() {
    document.removeEventListener('themechange', this.#onTheme);
    this.#chart?.remove();
    this.#chart = null;
    this.#series = [];
  }

  setSeries(list) {
    this.#data = list ?? [];
    this.#render();
  }

  #applyTheme() {
    if (!this.#chart) return;
    const grid = cssVar('--chart-grid');
    this.#chart.applyOptions({
      layout: {
        background: { type: ColorType.Solid, color: cssVar('--color-surface') },
        textColor: cssVar('--chart-text'),
        fontFamily: cssVar('--font-sans'),
      },
      grid: { vertLines: { color: grid }, horzLines: { color: grid } },
      rightPriceScale: { borderColor: grid },
      timeScale: { borderColor: grid },
    });
    this.#series.forEach((s, i) => s.applyOptions(this.#style(i)));
    this.#renderLegend();
  }

  #render() {
    if (!this.#chart) return;
    this.#series.forEach((s) => this.#chart.removeSeries(s));
    this.#series = this.#data.map((d, i) => {
      const s = this.#chart.addSeries(this.#data.length === 1 ? AreaSeries : LineSeries, {
        ...this.#style(i),
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: this.#data.length === 1,
      });
      // Lightweight Charts needs strictly increasing times; merge same-second points.
      const points = [];
      for (const p of d.points) {
        if (points.length && points.at(-1).time >= p.time)
          points[points.length - 1] = { ...p, time: points.at(-1).time };
        else points.push(p);
      }
      s.setData(points);
      return s;
    });
    this.#chart.timeScale().fitContent();
    this.#renderLegend();
  }

  /** One curve: a soft area under the line; several: plain lines that stay distinguishable. */
  #style(i) {
    const color = cssVar(PALETTE[i % PALETTE.length]);
    if (this.#data.length !== 1) return { color };
    return { lineColor: color, topColor: withAlpha(color, 0.18), bottomColor: withAlpha(color, 0) };
  }

  #renderLegend() {
    this.#legend?.replaceChildren(
      ...this.#data.map((d, i) =>
        h(
          'span',
          {},
          h('i', { style: { '--swatch': `var(${PALETTE[i % PALETTE.length]})` } }),
          d.label,
        ),
      ),
    );
  }
}

define('equity-chart', EquityChart);
