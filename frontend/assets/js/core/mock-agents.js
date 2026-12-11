// Mock routes for the agents committee: GET /agents/config, /agents/reviews and /agents/report.
// Same shapes as backend/app/api/v1/agents.py (review_to_dict, committee_report). Shadow mode,
// verdicts on some of the fixture signals: an enter, a skip with one analyst that timed out, a
// judge that gave no verdict, and a resolved enter. The rejected signal has none (the committee
// only reviews approved signals). localStorage mock_agents=empty: no verdicts yet; =error: the reviews fail (tests).
import { load } from './storage.js';

const ok = (data, status = 200) => ({ status, data });
const forbidden = () => ({
  status: 403,
  data: { error: { code: 'FORBIDDEN', message: 'Admin only', details: {} } },
});

const MODEL = 'gemini-2.5-flash';
const JUDGE_MODEL = 'gemini-2.5-pro';

const stage = (answer, ms, model = MODEL) => ({ ok: true, model, ms, answer });
const failed = (error, ms) => ({ ok: false, error, ms });

/** The committee's answers per fixture signal (only the parts the signal does not give). */
const VERDICTS = {
  'sig-1001': {
    id: 412,
    decision: 'enter',
    confidence: 0.72,
    summary:
      'الاتجاه صاعد على H1 وH4 والارتداد إلى المتوسط نظيف. لا أخبار قوية خلال الساعات القادمة، لذا الدخول مقبول بالحجم الكامل.',
    elapsed_ms: 8420,
    outcome: 'pending',
    result_r: null,
    stages: {
      regime: stage(
        {
          analysis: [
            'H4 EMA50 above EMA200, both rising',
            'ADX(14) on H1 = 27: a trend, not a range',
            'Pullback held above the H1 EMA50',
          ],
          regime: 'trending_up',
          style_fit: 'good',
          score: 0.6,
          flags: [],
          summary_ar: 'السوق في اتجاه صاعد واضح يناسب استراتيجية الارتداد مع الاتجاه.',
        },
        2140,
      ),
      news: stage(
        {
          analysis: [
            'No high-impact USD event in the next 6 hours',
            'Real yields slightly lower this week',
          ],
          event_risk: 'low',
          gold_bias: 'bullish',
          score: 0.3,
          flags: [],
          summary_ar: 'لا أحداث مؤثرة قريبة، والعوائد الحقيقية تميل للانخفاض بما يدعم الذهب.',
        },
        1870,
      ),
      setup: stage(
        {
          analysis: [
            'Entry at the EMA20/50 confluence',
            'Stop below the last swing low (1.1 ATR)',
            'Risk/reward 2.0 to the second target',
          ],
          quality: 'strong',
          score: 0.5,
          flags: ['first target close to the previous high'],
          summary_ar: 'إعداد قوي: الدخول عند تلاقي المتوسطات والوقف خلف آخر قاع.',
        },
        2390,
      ),
      risk: stage(
        {
          analysis: ['No open position', '0.4R lost today of a 3R daily limit'],
          risk_level: 'low',
          size: 'full',
          score: 0.2,
          flags: [],
          summary_ar: 'الحساب بعيد عن حدوده اليومية ولا توجد صفقات مفتوحة.',
        },
        1620,
      ),
      judge: stage(
        {
          case_against: ['The first target sits just under the previous high'],
          case_for: [
            'All four analysts lean the same way',
            'Clean trend and low event risk',
            'Full size allowed by the risk analyst',
          ],
          decision: 'enter',
          confidence: 0.72,
          summary_ar:
            'الاتجاه صاعد على H1 وH4 والارتداد إلى المتوسط نظيف. لا أخبار قوية خلال الساعات القادمة، لذا الدخول مقبول بالحجم الكامل.',
        },
        4010,
        JUDGE_MODEL,
      ),
    },
  },
  'sig-1000': {
    id: 411,
    decision: 'skip',
    confidence: 0.64,
    summary:
      'الكسر حدث في سوق عرضي ضيق قبل افتتاح نيويورك، وجودة الإعداد ضعيفة. الأفضل تخطي هذه الصفقة.',
    elapsed_ms: 12950,
    outcome: 'pending',
    result_r: null,
    stages: {
      regime: stage(
        {
          analysis: [
            'H1 range 2652-2668 for 14 hours',
            'ADX(14) = 14: no trend',
            'Breakouts of this range failed twice this week',
          ],
          regime: 'ranging',
          style_fit: 'poor',
          score: -0.5,
          flags: ['false breakouts this week'],
          summary_ar: 'السوق عرضي منذ ساعات، والكسر في هذه الحالة غالباً ما يفشل.',
        },
        2280,
      ),
      news: failed('timeout', 8000),
      setup: stage(
        {
          analysis: [
            'Breakout candle closed only 0.3 ATR outside the range',
            'Stop inside the range: easily hit by noise',
          ],
          quality: 'weak',
          score: -0.4,
          flags: ['stop inside the range'],
          summary_ar: 'شمعة الكسر ضعيفة والوقف داخل النطاق، فالإعداد هش.',
        },
        2610,
      ),
      risk: stage(
        {
          analysis: ['One open BUY position on H4', 'A SELL now would hedge it'],
          risk_level: 'medium',
          size: 'half',
          score: 0,
          flags: ['opposite open position'],
          summary_ar: 'توجد صفقة شراء مفتوحة، فالبيع الآن يعاكسها؛ نصف الحجم إن دخلت.',
        },
        1490,
      ),
      judge: stage(
        {
          case_against: [
            'Ranging market with failed breakouts',
            'Weak breakout candle, stop inside the range',
            'No news view: the news analyst timed out',
          ],
          case_for: ['London session momentum can carry a breakout'],
          decision: 'skip',
          confidence: 0.64,
          summary_ar:
            'الكسر حدث في سوق عرضي ضيق قبل افتتاح نيويورك، وجودة الإعداد ضعيفة. الأفضل تخطي هذه الصفقة.',
        },
        4560,
        JUDGE_MODEL,
      ),
    },
  },
  'sig-0990': {
    id: 398,
    decision: 'unavailable',
    confidence: null,
    summary: null,
    elapsed_ms: 20030,
    outcome: 'none',
    result_r: null,
    stages: {
      regime: stage(
        {
          analysis: ['D1 still trending up', 'H1 RSI divergence against the trend'],
          regime: 'volatile',
          style_fit: 'neutral',
          score: -0.1,
          flags: [],
          summary_ar: 'السوق متقلب والتباعد يعاكس الاتجاه اليومي.',
        },
        2950,
      ),
      news: stage(
        {
          analysis: ['US CPI in 2 hours'],
          event_risk: 'high',
          gold_bias: 'neutral',
          score: -0.6,
          flags: ['CPI release soon'],
          summary_ar: 'بيانات التضخم الأمريكية بعد ساعتين، والمخاطرة عالية قبلها.',
        },
        2110,
      ),
      setup: stage(
        {
          analysis: ['Divergence over 3 swings', 'Entry at market, stop above the high'],
          quality: 'acceptable',
          score: 0.1,
          flags: [],
          summary_ar: 'إعداد مقبول لكنه يعاكس الاتجاه الأكبر.',
        },
        2480,
      ),
      risk: failed('no_key', 0),
      judge: failed('budget', 0),
    },
  },
  'sig-0985': {
    id: 377,
    decision: 'enter',
    confidence: 0.81,
    summary:
      'اتجاه صاعد قوي وإعداد نظيف ولا أحداث قريبة. الدخول بالحجم الكامل مع جني جزئي عند الهدف الأول.',
    elapsed_ms: 7610,
    outcome: 'tp1',
    result_r: 1.5,
    stages: {
      regime: stage(
        {
          analysis: ['H4 and D1 trending up'],
          regime: 'trending_up',
          style_fit: 'good',
          score: 0.8,
          flags: [],
          summary_ar: 'اتجاه صاعد قوي على الأطر الكبيرة.',
        },
        1980,
      ),
      news: stage(
        {
          analysis: ['Quiet calendar', 'Dollar index falling'],
          event_risk: 'low',
          gold_bias: 'bullish',
          score: 0.4,
          flags: [],
          summary_ar: 'تقويم هادئ والدولار يتراجع.',
        },
        1730,
      ),
      setup: stage(
        {
          analysis: ['Pullback to EMA20 with a bullish engulfing'],
          quality: 'strong',
          score: 0.7,
          flags: [],
          summary_ar: 'ارتداد نظيف مع شمعة ابتلاعية صاعدة.',
        },
        2050,
      ),
      risk: stage(
        {
          analysis: ['No open position'],
          risk_level: 'low',
          size: 'full',
          score: 0.3,
          flags: [],
          summary_ar: 'لا قيود على المخاطرة.',
        },
        1310,
      ),
      judge: stage(
        {
          case_against: ['Price near a weekly resistance'],
          case_for: ['Every analyst supports it', 'Strong trend and clean setup'],
          decision: 'enter',
          confidence: 0.81,
          summary_ar:
            'اتجاه صاعد قوي وإعداد نظيف ولا أحداث قريبة. الدخول بالحجم الكامل مع جني جزئي عند الهدف الأول.',
        },
        3480,
        JUDGE_MODEL,
      ),
    },
  },
};

function reviewOf(signal) {
  const v = VERDICTS[signal.id];
  if (!v) return null;
  const created = new Date(Date.parse(signal.created_at) + v.elapsed_ms).toISOString();
  return {
    ...v,
    created_at: created,
    signal_id: signal.id,
    strategy: signal.strategy,
    timeframe: signal.timeframe,
    candle_time: signal.candle_time,
    direction: signal.direction,
    mode: 'shadow',
  };
}

const group = (reviews, resolved, win, avg, pf) => ({
  reviews,
  resolved,
  win_rate: win,
  avg_r: avg,
  profit_factor: pf,
});

const REPORT = {
  reviews: 64,
  by_decision: {
    enter: group(41, 33, 0.545, 0.312, 1.62),
    skip: group(19, 15, 0.333, -0.176, 0.71),
    unavailable: group(4, 3, 0.667, 0.5, 2.5),
  },
  selection_edge_r: 0.488,
  analysts: {
    regime: {
      supported: group(38, 30, 0.567, 0.36, 1.78),
      not_supported: group(22, 18, 0.333, -0.12, 0.8),
    },
    news: {
      supported: group(29, 23, 0.522, 0.25, 1.45),
      not_supported: group(26, 21, 0.429, 0.05, 1.08),
    },
    setup: {
      supported: group(35, 28, 0.571, 0.41, 1.95),
      not_supported: group(27, 21, 0.381, -0.09, 0.86),
    },
    risk: {
      supported: group(44, 35, 0.486, 0.19, 1.3),
      not_supported: group(14, 11, 0.455, 0.11, 1.17),
    },
  },
  stages: {
    regime: { answered: 62, availability: 0.969, avg_ms: 2210 },
    news: { answered: 57, availability: 0.891, avg_ms: 2480 },
    setup: { answered: 62, availability: 0.969, avg_ms: 2390 },
    risk: { answered: 58, availability: 0.906, avg_ms: 1540 },
    judge: { answered: 60, availability: 0.938, avg_ms: 4120 },
  },
};

const CONFIG = {
  mode: 'shadow',
  fail_open: true,
  deadline_seconds: 20,
  stages: [
    { stage: 'regime', model: MODEL, has_key: true, own_key: true },
    { stage: 'news', model: MODEL, has_key: true, own_key: true },
    { stage: 'setup', model: MODEL, has_key: true, own_key: false },
    { stage: 'risk', model: MODEL, has_key: false, own_key: false },
    { stage: 'judge', model: JUDGE_MODEL, has_key: true, own_key: true },
  ],
};

/** committee_report over an empty agent_reviews table. */
function emptyReport() {
  const none = () => group(0, 0, null, null, null);
  const stages = ['regime', 'news', 'setup', 'risk', 'judge'];
  return {
    reviews: 0,
    by_decision: { enter: none(), skip: none(), unavailable: none() },
    selection_edge_r: null,
    analysts: Object.fromEntries(
      stages.slice(0, 4).map((s) => [s, { supported: none(), not_supported: none() }]),
    ),
    stages: Object.fromEntries(
      stages.map((s) => [s, { answered: 0, availability: null, avg_ms: null }]),
    ),
  };
}

/** `signals()` resolves the fixture signals (relative times applied); `isAdmin()` the mock role. */
export function agentRoutes({ signals, isAdmin }) {
  return [
    ['GET', /^\/agents\/config$/, () => (isAdmin() ? ok(structuredClone(CONFIG)) : forbidden())],
    [
      'GET',
      /^\/agents\/reviews$/,
      async ({ query }) => {
        if (load('mock_agents') === 'error')
          return { status: 500, data: { error: { code: 'INTERNAL', message: '', details: {} } } };
        if (load('mock_agents') === 'empty') return ok({ items: [] });
        let list = (await signals()).map(reviewOf).filter(Boolean);
        if (query?.signal_id) list = list.filter((r) => r.signal_id === query.signal_id);
        list.sort((a, b) => b.id - a.id);
        return ok({ items: list.slice(0, Number(query?.limit ?? 50)) });
      },
    ],
    [
      'GET',
      /^\/agents\/report$/,
      () =>
        isAdmin()
          ? ok(load('mock_agents') === 'empty' ? emptyReport() : structuredClone(REPORT))
          : forbidden(),
    ],
  ];
}
