// <price-chart symbol="XAUUSD" timeframe="H1" timeframes="M15,H1,H4,D1"> (P4-T10)
// Candles + EMA 20/50/200, live ticks, signal markers and entry/SL/TP price lines, lazy history
// loading when scrolling back, and colours taken from the design tokens (follows theme changes).
// With the `structure` attribute: market structure from /market/structure — a zigzag through the
// swings (labelled HH/HL/LH/LL), support/resistance zones and the trend state, toggled by a button.
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
} from '../../../vendor/lightweight-charts.production.mjs';
import { api } from '../core/api.js';
import { applyTick, candleTimeAt, ema, mergeCandles } from '../core/candles.js';
import { TIMEFRAMES } from '../core/config.js';
import { define, h, onLanguageChange } from '../core/dom.js';
import { formatDateTime, formatDay, formatPrice, formatTime } from '../core/format.js';
import { t } from '../core/i18n.js';
import { load, save } from '../core/storage.js';
import { cssVar, withAlpha } from '../core/theme.js';

const PAGE = 500;

// The library labels its axis in UTC; these show the user's display zone instead (core/format.js).
// TickMarkType: 0 year, 1 month, 2 day of month, 3 time, 4 time with seconds.
const ms = (time) =>
  typeof time === 'number' ? time * 1000 : Date.UTC(time.year, time.month - 1, time.day);
function tickLabel(time, type) {
  if (type === 0) return String(new Date(ms(time)).getUTCFullYear());
  return type >= 3 ? formatTime(ms(time), { seconds: type === 4 }) : formatDay(ms(time));
}
const VISIBLE_BARS = 150;
const EMAS = [
  { period: 20, token: '--chart-ema-fast' },
  { period: 50, token: '--chart-ema-slow' },
  { period: 200, token: '--chart-ema-long' },
];

async function defaultLoader({ tf, to, limit }) {
  const data = await api.get('/candles', { query: { tf, to, limit } });
  return data.candles;
}

export class PriceChart extends HTMLElement {
  /** async ({ tf, to, limit }) => candles[] (oldest first). Replace for tests/backtests. */
  loader = defaultLoader;

  #chart = null;
  #candleSeries = null;
  #emaSeries = [];
  #markers = null;
  #priceLines = [];
  #levels = [];
  #levelLines = [];
  #structure = null; // { trend, swings, zones } for the current timeframe
  #showStructure = load('chart_structure') !== 'false'; // stored as a string
  #zigzag = null;
  #zoneLines = [];
  #structureId = 0;
  #candles = [];
  #signals = [];
  #focused = null;
  #loadingOlder = false;
  #exhausted = false;
  #requestId = 0;
  #els = {};
  #disposers = [];

  get timeframe() {
    return this.getAttribute('timeframe') ?? 'H1';
  }

  get symbol() {
    return this.getAttribute('symbol') ?? 'XAUUSD';
  }

  get #tfSeconds() {
    return TIMEFRAMES[this.timeframe];
  }

  connectedCallback() {
    this.#buildDom();
    this.#createChart();
    this.#disposers.push(
      onLanguageChange(() => {
        this.#renderToolbar();
        this.#renderSignals(); // marker text and price-line titles are translated
        this.#renderLevels();
        this.#renderStructure();
      }),
      (() => {
        const onTheme = () => this.#applyTheme();
        document.addEventListener('themechange', onTheme);
        return () => document.removeEventListener('themechange', onTheme);
      })(),
    );
    this.reload();
  }

  disconnectedCallback() {
    this.#disposers.forEach((d) => d());
    this.#disposers = [];
    this.#chart?.remove();
    this.#chart = null;
  }

  // ---------------------------------------------------------------------------
  // DOM
  // ---------------------------------------------------------------------------

  #buildDom() {
    this.#els.price = h('span', { class: 'num chart-last' }, '—');
    this.#els.change = h('span', { class: 'num text-sm' });
    this.#els.tfGroup = h('div', { class: 'segmented', role: 'group' });
    this.#els.legend = h(
      'div',
      { class: 'chart-legend', 'aria-hidden': 'true' },
      EMAS.map((e) =>
        h('span', {}, h('i', { style: { '--swatch': `var(${e.token})` } }), `EMA ${e.period}`),
      ),
    );
    this.#els.status = h('div', { class: 'chart-status', role: 'status' });
    this.#els.trend = h('span', { class: 'chart-trend', 'data-chart-trend': '', hidden: true });
    this.#els.structureBtn = h('button', {
      type: 'button',
      class: 'chart-toggle',
      'data-structure-toggle': '',
      onClick: () => this.toggleStructure(),
    });
    const attribution = h(
      'a',
      {
        class: 'chart-attribution',
        href: 'https://www.tradingview.com/',
        target: '_blank',
        rel: 'noopener noreferrer',
      },
      'Charting by TradingView',
    );
    this.#els.canvas = h(
      'div',
      { class: 'chart-canvas' },
      this.#els.legend,
      this.#els.status,
      attribution,
    );

    this.replaceChildren(
      h(
        'div',
        { class: 'chart-toolbar' },
        h(
          'div',
          { class: 'chart-price' },
          h('span', { class: 'muted text-sm num' }, this.symbol),
          this.#els.price,
          this.#els.change,
          this.#els.trend,
        ),
        h('div', { class: 'chart-tools' }, this.#els.structureBtn, this.#els.tfGroup),
      ),
      this.#els.canvas,
    );
    this.#renderToolbar();
  }

  #renderToolbar() {
    this.#els.structureBtn.hidden = !this.hasAttribute('structure');
    this.#els.structureBtn.textContent = t('chart.structure');
    this.#els.structureBtn.setAttribute('aria-pressed', String(this.#showStructure));
    this.setAttribute('role', 'region');
    this.setAttribute('aria-label', t('chart.label', { symbol: this.symbol }));
    this.#els.tfGroup.setAttribute('aria-label', t('chart.timeframe'));
    const list = (this.getAttribute('timeframes') ?? 'M15,H1,H4,D1')
      .split(',')
      .map((s) => s.trim());
    this.#els.tfGroup.replaceChildren(
      ...list.map((tf) =>
        h(
          'button',
          {
            type: 'button',
            class: 'num',
            'aria-pressed': String(tf === this.timeframe),
            onClick: () => this.setTimeframe(tf),
          },
          tf,
        ),
      ),
    );
  }

  #setStatus(key) {
    this.#els.status.textContent = key ? t(key) : '';
    this.#els.status.hidden = !key;
  }

  // ---------------------------------------------------------------------------
  // Chart
  // ---------------------------------------------------------------------------

  #createChart() {
    this.#chart = createChart(this.#els.canvas, {
      autoSize: true,
      // The built-in logo injects a <style> tag (blocked by our CSP); attribution is rendered
      // by us instead (.chart-attribution), as the library's licence asks.
      layout: { attributionLogo: false },
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: {
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 6,
        tickMarkFormatter: tickLabel,
      },
      localization: {
        priceFormatter: (p) => formatPrice(p),
        timeFormatter: (time) => formatDateTime(ms(time)),
      },
    });
    this.#candleSeries = this.#chart.addSeries(CandlestickSeries, {
      priceFormat: { type: 'price', precision: 2, minMove: 0.01 },
    });
    this.#emaSeries = EMAS.map(() =>
      this.#chart.addSeries(LineSeries, {
        lineWidth: 1,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
      }),
    );
    this.#zigzag = this.#chart.addSeries(LineSeries, {
      lineWidth: 1,
      lineStyle: LineStyle.Solid,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    });
    this.#markers = createSeriesMarkers(this.#candleSeries, []);
    this.#chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (range && range.from < 30) this.#loadOlder();
    });
    this.#applyTheme();
  }

  #applyTheme() {
    if (!this.#chart) return;
    const up = cssVar('--chart-up');
    const down = cssVar('--chart-down');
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
    this.#candleSeries.applyOptions({
      upColor: up,
      downColor: down,
      borderUpColor: up,
      borderDownColor: down,
      wickUpColor: up,
      wickDownColor: down,
    });
    EMAS.forEach((e, i) => this.#emaSeries[i].applyOptions({ color: cssVar(e.token) }));
    this.#zigzag.applyOptions({ color: cssVar('--color-text-muted') });
    this.#renderSignals();
    this.#renderStructure();
  }

  // ---------------------------------------------------------------------------
  // Data
  // ---------------------------------------------------------------------------

  setTimeframe(tf) {
    if (tf === this.timeframe || !TIMEFRAMES[tf]) return;
    this.setAttribute('timeframe', tf);
    this.#structure = null;
    this.#renderStructure();
    this.#renderToolbar();
    this.dispatchEvent(
      new CustomEvent('timeframe-change', { detail: { timeframe: tf }, bubbles: true }),
    );
    this.reload();
  }

  /** (Re)load the latest page of candles for the current timeframe. */
  async reload() {
    const id = ++this.#requestId;
    this.#exhausted = false;
    this.#setStatus('chart.loading');
    try {
      const candles = await this.loader({ tf: this.timeframe, limit: PAGE });
      if (id !== this.#requestId || !this.#chart) return; // a newer request won
      this.#candles = candles;
      this.#candleSeries.setData(candles);
      this.#updateEmas();
      // Show the most recent bars; scrolling back loads more history.
      const n = candles.length;
      this.#chart
        .timeScale()
        .setVisibleLogicalRange({ from: Math.max(0, n - VISIBLE_BARS), to: n + 5 });
      this.#renderPrice();
      this.#renderSignals();
      this.#setStatus(null);
      this.#loadStructure();
    } catch {
      if (id === this.#requestId) this.#setStatus('chart.error');
    }
  }

  async #loadOlder() {
    if (this.#loadingOlder || this.#exhausted || !this.#candles.length) return;
    this.#loadingOlder = true;
    const id = this.#requestId;
    try {
      const older = await this.loader({
        tf: this.timeframe,
        to: this.#candles[0].time - 1,
        limit: PAGE,
      });
      if (id !== this.#requestId || !this.#chart) return;
      if (!older.length) {
        this.#exhausted = true;
        return;
      }
      const before = this.#candles.length;
      const range = this.#chart.timeScale().getVisibleLogicalRange();
      this.#candles = mergeCandles(older, this.#candles);
      this.#candleSeries.setData(this.#candles);
      // Prepending shifts logical indexes; shift the viewport too so the view doesn't jump
      // (and doesn't immediately trigger another load).
      const added = this.#candles.length - before;
      if (range)
        this.#chart
          .timeScale()
          .setVisibleLogicalRange({ from: range.from + added, to: range.to + added });
      this.#updateEmas();
      this.#renderSignals();
      this.#renderStructure();
    } catch {
      // Keep what we have; the next scroll retries.
    } finally {
      this.#loadingOlder = false;
    }
  }

  #updateEmas() {
    EMAS.forEach((e, i) => this.#emaSeries[i].setData(ema(this.#candles, e.period)));
  }

  /** Apply a live `price.tick` ({ time, price }). */
  applyTick(tick) {
    if (!this.#candles.length || !this.#chart) return;
    const last = this.#candles.at(-1);
    const { candle, isNew } = applyTick(last, tick, this.#tfSeconds);
    if (candle === last) return; // stale tick
    if (isNew) this.#candles.push(candle);
    else this.#candles[this.#candles.length - 1] = candle;
    this.#candleSeries.update(candle);
    if (isNew) {
      this.#updateEmas();
      this.#loadStructure(); // a bar closed: swings and zones may have changed
    }
    this.#renderPrice();
  }

  #renderPrice() {
    const last = this.#candles.at(-1);
    const prev = this.#candles.at(-2);
    this.#els.price.textContent = formatPrice(last?.close);
    if (last && prev) {
      const diff = last.close - prev.close;
      this.#els.change.textContent = `${diff >= 0 ? '+' : ''}${formatPrice(diff)}`;
      this.#els.change.className = `num text-sm ${diff >= 0 ? 'text-buy' : 'text-sell'}`;
    }
  }

  // ---------------------------------------------------------------------------
  // Signals
  // ---------------------------------------------------------------------------

  /** Show signals as markers; the focused one (default: first active) also gets price lines. */
  /** Levels a strategy is watching (e.g. the Asian range): [{ kind, price }]. */
  setLevels(levels) {
    this.#levels = levels ?? [];
    this.#renderLevels();
  }

  #renderLevels() {
    if (!this.#chart) return;
    this.#levelLines.forEach((line) => this.#candleSeries.removePriceLine(line));
    this.#levelLines = this.#levels.map((lv) =>
      this.#candleSeries.createPriceLine({
        price: lv.price,
        color: cssVar('--color-warning'),
        title: t(`chart.${lv.kind}`),
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
      }),
    );
  }

  setSignals(signals) {
    this.#signals = signals ?? [];
    this.#renderSignals();
  }

  focusSignal(signal) {
    this.#focused = signal;
    this.#renderSignals();
  }

  #renderSignals() {
    if (!this.#chart) return;
    const buy = cssVar('--chart-up');
    const sell = cssVar('--chart-down');

    const markers = this.#signals
      .map((s) => {
        // Snap to the candle that contains the signal time (buckets follow server time).
        const time = candleTimeAt(
          this.#candles,
          Math.floor(new Date(s.created_at).getTime() / 1000),
        );
        const isBuy = s.direction === 'BUY';
        return {
          time,
          position: isBuy ? 'belowBar' : 'aboveBar',
          color: isBuy ? buy : sell,
          shape: isBuy ? 'arrowUp' : 'arrowDown',
          text: t(`direction.${s.direction}`),
        };
      })
      .filter((m) => m.time !== null)
      .sort((a, b) => a.time - b.time);
    this.#markers.setMarkers([...markers, ...this.#swingMarkers()].sort((a, b) => a.time - b.time));

    this.#priceLines.forEach((line) => this.#candleSeries.removePriceLine(line));
    this.#priceLines = [];
    const focus = this.#focused ?? this.#signals.find((s) => s.status === 'active');
    if (!focus) return;
    const line = (price, color, title, style = LineStyle.Dashed) =>
      this.#priceLines.push(
        this.#candleSeries.createPriceLine({
          price,
          color,
          title,
          lineWidth: 1,
          lineStyle: style,
          axisLabelVisible: true,
        }),
      );
    line(focus.entry, cssVar('--color-primary'), t('signal.entry'), LineStyle.Solid);
    line(focus.stop_loss, sell, t('signal.stop_loss'));
    (focus.take_profits ?? []).forEach((tp, i) =>
      line(tp, buy, t('signal.take_profit', { n: i + 1 })),
    );
  }

  // ---------------------------------------------------------------------------
  // Market structure
  // ---------------------------------------------------------------------------

  get structureVisible() {
    return this.#showStructure;
  }

  toggleStructure() {
    this.#showStructure = !this.#showStructure;
    save('chart_structure', this.#showStructure);
    this.#renderToolbar();
    if (this.#showStructure && !this.#structure) this.#loadStructure();
    this.#renderStructure();
    this.#renderSignals();
  }

  async #loadStructure() {
    if (!this.hasAttribute('structure') || !this.#showStructure) return;
    const id = ++this.#structureId;
    const tf = this.timeframe;
    try {
      const data = await api.get('/market/structure', { query: { tf } });
      if (id !== this.#structureId || tf !== this.timeframe || !this.#chart) return;
      this.#structure = data;
    } catch {
      this.#structure = null;
    }
    this.#renderStructure();
    this.#renderSignals();
  }

  #structureOn() {
    return this.hasAttribute('structure') && this.#showStructure && this.#structure;
  }

  /** Swing points snapped to loaded candles (oldest first, one per candle). */
  #swingPoints() {
    if (!this.#structureOn()) return [];
    const seen = new Set();
    return this.#structure.swings
      .map((w) => ({
        ...w,
        time: candleTimeAt(this.#candles, Math.floor(new Date(w.time).getTime() / 1000)),
      }))
      .filter((w) => w.time !== null && !seen.has(w.time) && seen.add(w.time))
      .sort((a, b) => a.time - b.time);
  }

  #swingMarkers() {
    const muted = cssVar('--color-text-muted');
    return this.#swingPoints()
      .filter((w) => w.label)
      .map((w) => ({
        time: w.time,
        position: w.kind === 'high' ? 'aboveBar' : 'belowBar',
        color: muted,
        shape: 'circle',
        size: 0.4,
        text: w.label,
      }));
  }

  #renderStructure() {
    if (!this.#chart) return;
    this.#zoneLines.forEach((line) => this.#candleSeries.removePriceLine(line));
    this.#zoneLines = [];
    const on = this.#structureOn();
    this.#zigzag.setData(
      on ? this.#swingPoints().map((w) => ({ time: w.time, value: w.price })) : [],
    );
    this.#els.trend.hidden = !on || !this.#structure.trend;
    if (!on) return;
    const trend = this.#structure.trend;
    if (trend) {
      this.#els.trend.textContent = t(`chart.trend_${trend}`);
      this.#els.trend.dataset.trend = trend;
    }
    for (const z of this.#structure.zones) {
      const support = z.kind === 'support';
      this.#zoneLines.push(
        this.#candleSeries.createPriceLine({
          price: z.centre,
          // Zones are context, not signals: thin and translucent so price and the signal's
          // levels stay on top; a zone touched 3+ times is drawn a little stronger.
          color: withAlpha(
            cssVar(support ? '--chart-up' : '--chart-down'),
            z.touches >= 3 ? 0.7 : 0.45,
          ),
          title: `${t(support ? 'chart.support' : 'chart.resistance')} ×${z.touches}`,
          lineWidth: z.touches >= 3 ? 2 : 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: false,
        }),
      );
    }
  }
}

define('price-chart', PriceChart);
