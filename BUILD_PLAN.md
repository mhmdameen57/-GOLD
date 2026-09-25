# خطة البناء (Build Plan)
# منصة تحليل سوق الذهب وتوليد الصفقات (XAU/USD)

> الإصدار 0.1 — 2026-09-24
> المراجع: [GOLD_TRADING_PLATFORM.md](GOLD_TRADING_PLATFORM.md) · [SRS.md](SRS.md) · [USER_STORIES.md](USER_STORIES.md) · [WORKFLOW.md](WORKFLOW.md)
> كل مهمة تحمل معرّفاً بصيغة `P<المرحلة>-T<رقم>`، ومرجعاً للمتطلبات (FR/NFR) وقصص المستخدم (US)، وتقديراً بالساعات لمطوّر واحد.

---

## 0. المحتويات

1. [التقنيات واللغات](#1-التقنيات-واللغات)
2. [هيكل المشروع الكامل](#2-هيكل-المشروع-الكامل)
3. [المواصفات التقنية المشتركة](#3-المواصفات-التقنية-المشتركة)
4. [خريطة المراحل والمسار الحرج](#4-خريطة-المراحل-والمسار-الحرج)
5. [المراحل والمهام](#5-المراحل-والمهام) — من P0 إلى P7
6. [تعريف الإنجاز (Definition of Done)](#6-تعريف-الإنجاز-definition-of-done)
7. [ملخص الجهد](#7-ملخص-الجهد)
8. [المخاطر التقنية للخطة](#8-المخاطر-التقنية-للخطة)

---

## 1. التقنيات واللغات

الواجهة مبنية بـ **HTML + CSS + JavaScript** بدون إطار عمل وبدون خطوة Build. أُضيفت لغات أخرى فقط حيث لا تكفي هذه الثلاث:

| اللغة / الأداة | أين تُستخدم | لماذا هي ضرورية |
|---|---|---|
| **HTML5** | صفحات الواجهة (MPA: صفحة لكل شاشة) | الهيكل الدلالي، إمكانية الوصول |
| **CSS3** | التصميم، RTL، الوضع الليلي، التجاوب | Custom Properties للثيمات، Logical Properties لـ RTL، Grid/Flex |
| **JavaScript (ES2022 Modules)** | منطق الواجهة، Web Components، الشارت، WebSocket | يعمل مباشرة في المتصفح عبر `<script type="module">` |
| **Python 3.12** | الخلفية: البيانات، التحليل، الباك تست، الإشارات، المخاطر، التنفيذ، AI | مكتبة MetaTrader5 الرسمية بايثون فقط، ومنظومة pandas / pandas-ta / LightGBM لا بديل مكافئ لها في JS |
| **SQL (PostgreSQL 16 + TimescaleDB)** | الجداول، الترحيلات، الاستعلامات الزمنية | تخزين السلاسل الزمنية بكفاءة (Hypertables + ضغط) |
| **YAML** | Docker Compose، GitHub Actions | تعريف البيئات وخط CI |
| **Nginx config** | خدمة الملفات الثابتة + Reverse proxy لـ `/api` و `/ws` + ترويسات الأمان | نفس الأصل (Same-origin) للكوكيز الآمنة |
| **Bash** | سكربتات النشر والنسخ الاحتياطي | أتمتة على الخادم |
| **MQL5** *(اختياري)* | Expert Advisor جسر فقط إذا تعذّر MetaApi ومكتبة Python | خطة بديلة للربط مع MT5 على Linux |

### 1.1 المكتبات المعتمدة

| الطبقة | المكتبة | الإصدار (يُثبَّت عند البدء) |
|---|---|---|
| الواجهة | TradingView Lightweight Charts | v5 — نسخة محلية في `vendor/` |
| الواجهة | لا شيء غيرها (بدون jQuery / React) | — |
| أدوات تطوير JS | ESLint، Prettier، Stylelint، Playwright | عبر `package.json` للأدوات فقط |
| الخلفية | FastAPI، Uvicorn، Pydantic v2، SQLAlchemy 2 (async)، Alembic | — |
| البيانات | pandas، numpy، pandas-ta (+ TA-Lib للتحقق المرجعي) | — |
| المهام | Celery + Redis (أو APScheduler للمهام الدورية البسيطة) | — |
| الأمان | argon2-cffi، PyJWT، cryptography (AES-GCM)، pyotp | — |
| الإشعارات | python-telegram-bot | v21+ |
| AI | anthropic SDK، LightGBM، scikit-learn | — |
| الاختبار | pytest، pytest-asyncio، hypothesis، node:test، Playwright | — |
| المراقبة | structlog، Sentry (خلفية + متصفح)، Prometheus + Grafana | — |

### 1.2 قرارات معمارية للواجهة

| القرار | الاختيار | السبب |
|---|---|---|
| نوع التطبيق | MPA (عدة صفحات HTML) | لا حاجة لراوتر، كل صفحة مستقلة وسريعة التحميل |
| المكوّنات | Custom Elements **بدون Shadow DOM** (Light DOM) | ترث CSS العام والثيمات وRTL مباشرة |
| إدارة الحالة | `store.js` مبني على `EventTarget` | بسيط وكافٍ، بدون مكتبات |
| المصادقة | JWT في كوكي `httpOnly; Secure; SameSite=Strict` + ترويسة CSRF | لا توكنات في `localStorage` (حماية من XSS) |
| الخطوط | IBM Plex Sans Arabic مستضافة ذاتياً في `assets/fonts/` | تعمل مع CSP صارم دون مصادر خارجية |
| الأرقام | `font-variant-numeric: tabular-nums` + عزل الاتجاه للأسعار | محاذاة الأسعار وعدم انعكاسها في RTL |
| الأمان | CSP بدون `unsafe-inline`، استخدام `textContent` بدل `innerHTML` للبيانات | منع XSS |

---

## 2. هيكل المشروع الكامل

```
gold-platform/
├── .github/workflows/ci.yml
├── docker-compose.yml
├── docker-compose.prod.yml
├── .env.example
├── Makefile
├── README.md
├── docs/                          # الوثائق الحالية + runbook
│
├── nginx/
│   └── default.conf               # static + /api + /ws + CSP
│
├── frontend/
│   ├── index.html                 # لوحة التحكم الرئيسية
│   ├── login.html
│   ├── register.html
│   ├── signals.html
│   ├── trades.html
│   ├── performance.html
│   ├── backtest.html
│   ├── settings.html
│   ├── admin.html
│   ├── 404.html
│   ├── assets/
│   │   ├── fonts/                 # IBM Plex Sans Arabic (woff2)
│   │   ├── icons/sprite.svg       # أيقونات SVG موحدة
│   │   ├── i18n/
│   │   │   ├── ar.json
│   │   │   └── en.json
│   │   ├── css/
│   │   │   ├── tokens.css         # المتغيرات: ألوان، مسافات، خطوط (فاتح + داكن)
│   │   │   ├── base.css           # Reset + الطباعة + RTL
│   │   │   ├── layout.css         # هيكل التطبيق والشبكة والتجاوب
│   │   │   ├── utilities.css
│   │   │   ├── components/        # ملف لكل مكوّن
│   │   │   │   ├── button.css  card.css  table.css  form.css
│   │   │   │   ├── modal.css   toast.css  badge.css  chart.css
│   │   │   │   └── kill-switch.css  signal-card.css  stat-tile.css
│   │   │   └── pages/             # ملف لكل صفحة
│   │   └── js/
│   │       ├── core/
│   │       │   ├── config.js      # الثوابت وعناوين API
│   │       │   ├── api.js         # غلاف fetch
│   │       │   ├── ws.js          # عميل WebSocket
│   │       │   ├── auth.js        # الجلسة، الحماية، تسجيل الخروج
│   │       │   ├── store.js       # الحالة العامة
│   │       │   ├── i18n.js        # الترجمة والاتجاه
│   │       │   ├── theme.js       # الوضع الليلي
│   │       │   ├── format.js      # تنسيق الأسعار والتواريخ والنسب
│   │       │   ├── validate.js    # التحقق من النماذج
│   │       │   └── mock.js        # وضع البيانات الوهمية للتطوير
│   │       ├── components/        # Custom Elements
│   │       │   ├── app-shell.js   kill-switch.js   signal-card.js
│   │       │   ├── data-table.js  app-modal.js     app-toast.js
│   │       │   ├── stat-tile.js   status-badge.js  price-chart.js
│   │       │   └── market-status.js  equity-chart.js
│   │       └── pages/             # ملف لكل صفحة HTML
│   │           ├── dashboard.js  login.js  register.js  signals.js
│   │           ├── trades.js  performance.js  backtest.js
│   │           └── settings.js  admin.js
│   ├── vendor/
│   │   └── lightweight-charts.standalone.production.mjs
│   ├── mocks/                     # JSON وهمي لكل endpoint
│   └── tests/
│       ├── unit/                  # node:test للوحدات النقية (format, validate, store)
│       └── e2e/                   # Playwright
│
└── backend/
    ├── pyproject.toml
    ├── alembic/versions/
    ├── app/
    │   ├── main.py                # FastAPI app
    │   ├── config.py              # pydantic-settings
    │   ├── db.py
    │   ├── models/                # SQLAlchemy
    │   ├── schemas/               # Pydantic
    │   ├── api/v1/                # auth, candles, signals, trades, backtests,
    │   │                          # settings, performance, kill_switch, admin, ws
    │   ├── core/                  # security, logging, audit, events (Redis)
    │   ├── data/
    │   │   ├── sources/           # base.py, oanda.py, mt5.py, fred.py, calendar.py, news.py
    │   │   ├── importer.py
    │   │   ├── validator.py
    │   │   ├── live.py
    │   │   └── watchdog.py
    │   ├── analysis/              # indicators.py, levels.py, structure.py, patterns.py, macro.py
    │   ├── strategies/            # base.py, trend_pullback.py, london_breakout.py,
    │   │                          # sr_bounce.py, rsi_divergence.py
    │   ├── signals/               # aggregator.py, filters.py, lifecycle.py, expiry.py
    │   ├── risk/                  # sizing.py, limits.py, kill_switch.py
    │   ├── execution/             # base.py, adapters/, service.py, monitor.py, reconcile.py
    │   ├── backtest/              # engine.py, costs.py, metrics.py, walk_forward.py
    │   ├── ai/                    # claude_client.py, sentiment.py, explain.py, report.py, ml/
    │   ├── notifications/         # telegram_bot.py, templates.py, dispatcher.py
    │   └── workers/               # celery_app.py, schedules.py
    └── tests/
        ├── unit/  integration/  fixtures/
```

---

## 3. المواصفات التقنية المشتركة

### 3.1 مخطط قاعدة البيانات (الجداول الأساسية)

```sql
-- الأسعار: double precision للأداء في التحليل
CREATE TABLE candles (
  symbol     text        NOT NULL,
  timeframe  text        NOT NULL CHECK (timeframe IN ('M1','M5','M15','H1','H4','D1','W1')),
  time       timestamptz NOT NULL,          -- وقت افتتاح الشمعة بتوقيت UTC
  open       double precision NOT NULL,
  high       double precision NOT NULL,
  low        double precision NOT NULL,
  close      double precision NOT NULL,
  volume     double precision NOT NULL DEFAULT 0,  -- Dukascopy volumes are fractional
  PRIMARY KEY (symbol, timeframe, time),
  CHECK (high >= GREATEST(open, close) AND low <= LEAST(open, close))
);
SELECT create_hypertable('candles', 'time', chunk_time_interval => INTERVAL '30 days');
ALTER TABLE candles SET (timescaledb.compress, timescaledb.compress_segmentby = 'symbol,timeframe');
SELECT add_compression_policy('candles', INTERVAL '90 days');

CREATE TYPE signal_status AS ENUM
  ('candidate','rejected','active','expired','cancelled','executed','failed',
   'open','partially_closed','closed');

CREATE TABLE signals (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  created_at    timestamptz NOT NULL DEFAULT now(),
  symbol        text NOT NULL DEFAULT 'XAUUSD',
  timeframe     text NOT NULL,
  direction     text NOT NULL CHECK (direction IN ('BUY','SELL')),
  entry_type    text NOT NULL CHECK (entry_type IN ('MARKET','LIMIT','STOP')),
  entry         numeric(12,3) NOT NULL,
  stop_loss     numeric(12,3) NOT NULL,          -- إلزامي (FR-RSK-03)
  take_profits  numeric(12,3)[] NOT NULL,
  risk_reward   numeric(6,2) NOT NULL,
  confidence    numeric(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  strategies    jsonb NOT NULL,                  -- الأصوات والأوزان
  reasons       jsonb NOT NULL,
  explanation   text,
  status        signal_status NOT NULL DEFAULT 'candidate',
  reject_reason text,
  valid_until   timestamptz NOT NULL
);

-- المال: numeric دائماً، لا float
CREATE TABLE trades (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  signal_id       uuid REFERENCES signals(id),
  user_id         uuid NOT NULL REFERENCES users(id),
  broker_account_id uuid NOT NULL REFERENCES broker_accounts(id),
  idempotency_key text UNIQUE NOT NULL,          -- يمنع تنفيذ الإشارة مرتين
  broker_order_id text,
  lot             numeric(8,2) NOT NULL,
  open_price      numeric(12,3),
  close_price     numeric(12,3),
  stop_loss       numeric(12,3) NOT NULL,
  take_profit     numeric(12,3),
  pnl             numeric(18,2),
  opened_at       timestamptz,
  closed_at       timestamptz,
  close_reason    text                           -- tp1 | tp2 | sl | be | trailing | manual | kill_switch
);

CREATE TABLE audit_log (
  id       bigserial PRIMARY KEY,
  time     timestamptz NOT NULL DEFAULT now(),
  actor    text NOT NULL,                        -- user:<id> | system:<service>
  action   text NOT NULL,                        -- signal.rejected, risk.limit_hit, order.sent ...
  entity   text,
  entity_id text,
  reason   text,
  payload  jsonb
);
```

بقية الجداول (`users`, `user_settings`, `broker_accounts`, `indicators`, `news`, `economic_events`, `macro_series`, `backtest_runs`, `notification_prefs`, `telegram_links`) تُنشأ في مهامها المحددة أدناه.

### 3.2 الواجهة البرمجية (REST — `/api/v1`)

| الطريقة | المسار | الوصف | المرحلة |
|---|---|---|---|
| GET | `/health` | حالة الخدمات | P0 |
| POST | `/auth/register` · `/auth/login` · `/auth/logout` · `/auth/refresh` | المصادقة | P4 |
| POST | `/auth/2fa/setup` · `/auth/2fa/verify` | المصادقة الثنائية | P4 |
| GET | `/me` | المستخدم الحالي | P4 |
| GET | `/candles?tf=H1&from=&to=&limit=500` | الشموع | P1 |
| GET | `/indicators?tf=H1&names=ema50,rsi14&from=&to=` | المؤشرات | P2 |
| GET | `/levels?tf=H4` | الدعم والمقاومة | P2 |
| GET | `/market/status` | الاتجاه، التقلب، أقرب خبر، المشاعر | P3 / P6 |
| GET | `/events?from=&to=&impact=high` | التقويم الاقتصادي | P1 |
| GET | `/signals?status=&strategy=&from=&to=&page=` | قائمة الإشارات | P3 |
| GET | `/signals/{id}` | تفاصيل إشارة + سجل قراراتها | P3 |
| POST | `/signals/{id}/execute` | تنفيذ نصف آلي | P5 |
| POST | `/signals/{id}/cancel` | إلغاء | P3 |
| GET | `/trades?state=open\|closed` | الصفقات | P5 |
| POST | `/trades/{id}/close` | إغلاق يدوي | P5 |
| GET / POST | `/kill-switch` | حالة / تفعيل (`{close_positions: bool}`) | P3 |
| GET / PUT | `/settings` | إعدادات المستخدم | P4 |
| GET / PUT | `/strategies` · `/strategies/{name}` | تفعيل ومعاملات وأوزان | P3 |
| POST | `/backtests` | تشغيل (يعيد `job_id`) | P2 |
| GET | `/backtests` · `/backtests/{id}` · `/backtests/{id}/trades` | النتائج | P2 |
| GET | `/strategies/{name}/eligibility` | أهلية الوضع الآلي | P5 |
| GET | `/performance/equity` · `/performance/monthly` · `/performance/by-strategy` | الأداء | P4 |
| POST / GET / DELETE | `/broker-accounts` | ربط حساب الوسيط | P5 |
| POST | `/broker-accounts/{id}/go-live` | التحول لـ Live (يتطلب 2FA) | P5 |
| GET | `/audit?entity=&from=&to=` | سجل التدقيق | P3 |
| GET | `/admin/status` · `/admin/users` · `/admin/costs` | الإدارة | P7 |

**صيغة الخطأ الموحدة:**
```json
{ "error": { "code": "RISK_DAILY_LIMIT", "message": "تم بلوغ حد الخسارة اليومي", "details": {} } }
```

### 3.3 رسائل WebSocket (`/ws`)

```json
{ "type": "signal.created", "channel": "signals", "ts": "2026-09-24T14:00:02Z", "data": { } }
```

| `type` | القناة | متى |
|---|---|---|
| `price.tick` | `prices` | كل تحديث سعري (مُقلَّص إلى 4 رسائل/ثانية كحد أقصى) |
| `candle.closed` | `prices` | إغلاق شمعة |
| `signal.created` / `signal.updated` | `signals` | إشارة جديدة / تغيّر حالة |
| `trade.opened` / `trade.updated` / `trade.closed` | `trades` | أحداث الصفقات |
| `risk.limit_reached` | `system` | بلوغ حد خسارة |
| `killswitch.changed` | `system` | تفعيل/إلغاء زر الطوارئ |
| `system.alert` | `system` | انقطاع بيانات/وسيط |

العميل يرسل: `{"op":"subscribe","channels":["prices","signals"]}` و `{"op":"ping"}` كل 20 ثانية.

### 3.4 أحداث Redis الداخلية

| القناة | الناشر | المستهلك |
|---|---|---|
| `candles.closed.XAUUSD.<TF>` | data/live | analysis → signals |
| `signals.approved` | signals | notifications، execution، ws |
| `trades.events` | execution | notifications، ws |
| `system.alerts` | watchdog، execution | notifications، ws |
| مفتاح `system:kill_switch` | risk | كل الخدمات تقرأه قبل أي أمر |
| مفتاح `system:data_stale` | watchdog | signals |

### 3.5 ثوابت XAU/USD المعتمدة

| الثابت | القيمة | ملاحظة |
|---|---|---|
| حجم العقد | 100 أونصة / لوت | يُقرأ من الوسيط ويُتحقق منه |
| خطوة اللوت | 0.01 | من الوسيط |
| قيمة تحرك 1$ للوت الواحد | 100$ | |
| توقيت التخزين | UTC | العرض بتوقيت المستخدم |
| يوم التداول (لحدود الخسارة) | حسب توقيت خادم الوسيط | يُضبط في الإعدادات |
| محاذاة شموع H4/D1/W1 | توقيت الخادم = نيويورك + 7 ساعات (يبدأ اليوم 17:00 نيويورك) | [ADR 002](docs/adr/002-data-sources.md) |
| مصدر البيانات التاريخية | Dukascopy M1 (مجاني) أو CSV من MT5 | [ADR 002](docs/adr/002-data-sources.md) |

---

## 4. خريطة المراحل والمسار الحرج

```mermaid
flowchart LR
    P0[P0 التأسيس] --> P1[P1 البيانات]
    P1 --> P2[P2 التحليل + الباك تست]
    P2 --> G1{بوابة: PF>1.3<br/>خارج العينة}
    G1 -- نجاح --> P3[P3 الإشارات والمخاطر<br/>والإشعارات]
    G1 -- فشل --> P2
    P1 --> P4A[P4-A أساس الواجهة<br/>مع بيانات وهمية]
    P4A --> P4B[P4-B صفحات الواجهة]
    P3 --> P4B
    P3 --> P5[P5 التنفيذ على Demo]
    P4B --> P5
    P5 --> M[مراقبة Demo<br/>30 يوماً / 100 صفقة]
    P4B --> P6[P6 التحليل الأساسي + AI]
    M --> P7[P7 التقوية والإطلاق]
    P6 --> P7
    P7 --> G2{بوابة Live<br/>SRS §7.2}
```

**المسار الحرج:** P0 ← P1 ← P2 ← بوابة الباك تست ← P3 ← P5 ← مراقبة Demo ← P7.
**مسار موازٍ:** أساس الواجهة (P4-A) يبدأ بعد P1 مباشرة ويعمل على بيانات وهمية (`mock.js`)، فلا ينتظر الخلفية.

---

## 5. المراحل والمهام

### P0 — التأسيس

**الهدف:** بيئة تطوير تعمل بأمر واحد، وخط CI أخضر، وهيكل جاهز لكل الطبقات.
**المدخلات:** لا شيء. **الجهد:** 27 ساعة.

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P0-T00 | **حسم الوسيط** (قرار مانع) | OANDA v20 (يعمل على Linux مباشرة) أو MT5 (يحتاج Windows أو MetaApi.cloud) | قرار مكتوب في `docs/adr/001-broker.md` | القرار موثّق بالأسباب | 0 |
| P0-T01 | إنشاء المستودع والهيكل | إنشاء كل المجلدات في القسم 2، `.gitignore`، `.editorconfig` (UTF-8، LF، مسافتان للـ JS/CSS، 4 لبايثون) | الهيكل + README | `tree` يطابق القسم 2 | 2 |
| P0-T02 | Docker Compose | خدمات: `db` (timescale/timescaledb-ha:pg16)، `redis:7`، `api`، `worker`، `scheduler`، `nginx`؛ healthchecks لكل خدمة؛ volumes للبيانات | `docker-compose.yml`, `.env.example` | `docker compose up` يشغل الكل وكل healthcheck = healthy | 4 |
| P0-T03 | أدوات Python | `uv` لإدارة الحزم، `ruff` (lint + format)، `mypy --strict` لوحدات risk و execution، `pytest`، `pre-commit` | `pyproject.toml`, `.pre-commit-config.yaml` | `make lint` و `make test` يعملان | 3 |
| P0-T04 | أدوات JS/CSS | `package.json` للأدوات فقط: ESLint (flat config، ES2022، browser)، Prettier، Stylelint (مع قاعدة تمنع `left/right` لصالح Logical Properties)، Playwright | `package.json`, `eslint.config.js`, `.stylelintrc.json` | `npm run lint` يمر على ملف تجريبي | 2 |
| P0-T05 | هيكل FastAPI | `main.py`، `config.py` (pydantic-settings)، `GET /api/v1/health` يفحص DB و Redis، معالج أخطاء موحد (القسم 3.2) | `backend/app/*` | `/api/v1/health` يعيد 200 مع حالة كل تبعية | 3 |
| P0-T06 | الترحيلات | Alembic async، أول ترحيل: `users`، `user_settings`، `audit_log`؛ تفعيل امتدادي `timescaledb` و `pgcrypto` | `alembic/versions/0001_*.py` | `make migrate` ثم `downgrade` ثم `upgrade` بلا أخطاء | 3 |
| P0-T07 | Nginx | خدمة `frontend/` ثابتة، proxy لـ `/api` و `/ws` (مع Upgrade headers)، gzip/brotli، cache للأصول، ترويسات: CSP صارم، `X-Content-Type-Options`، `Referrer-Policy`، `Permissions-Policy` | `nginx/default.conf` | `index.html` يُخدم و `/api/v1/health` يعمل من نفس الأصل؛ securityheaders.com (محلياً عبر curl) بلا ترويسات ناقصة | 3 |
| P0-T08 | CI | GitHub Actions: lint (py + js + css)، اختبارات بايثون مع خدمة Postgres/Redis، اختبارات JS الوحدوية | `.github/workflows/ci.yml` | أول Pull Request أخضر | 3 |
| P0-T09 | السجلات والتدقيق | `structlog` بصيغة JSON مع `request_id`؛ دالة `audit(actor, action, entity, reason, payload)` | `core/logging.py`, `core/audit.py` | اختبار يكتب سجل تدقيق ويقرؤه | 3 |
| P0-T10 | Makefile | `up`, `down`, `logs`, `migrate`, `test`, `lint`, `fmt`, `shell-db` | `Makefile` | كل الأوامر موثقة في README | 1 |

**بوابة الخروج:** مطوّر جديد يستنسخ المستودع ويشغّل `make up` ويرى صفحة placeholder و `/health` = 200 خلال أقل من 10 دقائق.

---

### P1 — البيانات

**الهدف:** 5 سنوات بيانات تاريخية نظيفة + تدفق لحظي ينشر `candle.closed` + البيانات الكلية والتقويم.
**المدخلات:** P0. **الجهد:** 63 ساعة.
**المراجع:** FR-DATA-01 → 09 · US-01 → US-04

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P1-T01 | جدول الشموع | الترحيل من القسم 3.1 (Hypertable + ضغط + CHECK) | `0002_candles.py` | إدخال شمعة تخالف CHECK يفشل | 3 |
| P1-T02 | واجهة مصدر الأسعار + محوّل الوسيط | `class PriceSource(ABC)`: `fetch_history(tf, start, end)`, `stream()`, `server_time()`; تنفيذ محوّل الوسيط المختار في P0-T00؛ Rate limiting و retries (tenacity، backoff أسي، 5 محاولات) | `data/sources/base.py`, `oanda.py` أو `mt5.py` | اختبار تكامل يجلب 1000 شمعة H1 | 8 |
| P1-T03 | الاستيراد التاريخي | CLI: `python -m app.data.importer --tf all --years 5`؛ تقسيم على دفعات (5000 شمعة)، قابل للاستئناف (يبدأ من آخر `time` محفوظ)، `INSERT ... ON CONFLICT DO NOTHING`، شريط تقدم | `data/importer.py` | 5 سنوات لكل الأطر محفوظة؛ إعادة التشغيل لا تكرر بيانات | 8 |
| P1-T04 | التحقق من البيانات | فجوات (مع استثناء عطلة نهاية الأسبوع والأعياد)، تكرار، اتساق OHLC، قفزات > 10×ATR(14)؛ تقرير JSON بالنتائج | `data/validator.py` | تقرير يحدد نسبة الاكتمال ≥ 99.5% لكل إطار | 6 |
| P1-T05 | التدفق اللحظي | استقبال الأسعار، بناء الشمعة الحالية في الذاكرة، عند الإغلاق: حفظ + نشر `candles.closed.XAUUSD.<TF>`؛ نشر `price.tick` مُقلَّص | `data/live.py` | الحدث يُنشر خلال ≤ 1 ثانية من وقت الإغلاق (مقاس في السجل) | 8 |
| P1-T06 | اتساق الأطر | مقارنة الأطر الأعلى المجلوبة مع المُعاد تجميعها من M1؛ تنبيه عند اختلاف > 0.05% | ضمن `validator.py` | اختبار على أسبوع بيانات | 4 |
| P1-T07 | بيانات FRED | سلاسل: `DTWEXBGS` (الدولار)، `DFII10` (العائد الحقيقي 10 سنوات)، `DGS10`؛ جدول `macro_series(series_id, date, value)`؛ مهمة يومية 23:00 UTC | `data/sources/fred.py`, `0003_macro.py` | آخر 5 سنوات محفوظة + التحديث اليومي يعمل | 3 |
| P1-T08 | التقويم الاقتصادي | جدول `economic_events`؛ جلب كل 6 ساعات + قبل كل حدث عالي التأثير بـ 5 دقائق؛ توحيد التأثير إلى `low/medium/high` | `data/sources/calendar.py`, `0004_events.py` | أحداث الأسبوع الحالي ظاهرة بتوقيت UTC صحيح | 6 |
| P1-T09 | الأخبار | مصادر RSS لأخبار الذهب؛ جدول `news` مع `hash` فريد لمنع التكرار؛ كل 5 دقائق | `data/sources/news.py`, `0005_news.py` | لا تكرار بعد 24 ساعة تشغيل | 4 |
| P1-T10 | مراقب البيانات | Heartbeat؛ إذا لا سعر جديد لأكثر من 120 ثانية خلال ساعات السوق → مفتاح `system:data_stale` + نشر `system.alerts` | `data/watchdog.py` | اختبار بإيقاف المصدر يطلق التنبيه خلال ≤ 130 ثانية | 4 |
| P1-T11 | API الشموع والأحداث | `GET /candles`، `GET /events` مع التحقق من المعاملات، حد أقصى 5000 شمعة للطلب | `api/v1/candles.py`, `events.py` | استجابة ≤ 200ms لـ 500 شمعة | 3 |
| P1-T12 | اختبارات | Fixtures ثابتة (أسبوع من M1)، اختبارات validator و importer و live candle builder | `tests/unit/data/*` | تغطية ≥ 85% لوحدة `data` | 6 |

**بوابة الخروج:** تقرير التحقق ≥ 99.5% اكتمال، والتدفق اللحظي يعمل 24 ساعة متواصلة دون فجوة.

---

### P2 — التحليل الفني + الباك تست

**الهدف:** المؤشرات والمستويات وهيكل السوق، واستراتيجيتان، ومحرك باك تست موثوق، وقرار: هل توجد ميزة حقيقية؟
**المدخلات:** P1. **الجهد:** 83 ساعة.
**المراجع:** FR-ANL-01 → 06 · FR-SIG-02, 04 · FR-BT-01 → 07 · US-05, 06, 26 → 29

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P2-T01 | وحدة المؤشرات | EMA(20,50,200)، RSI(14)، MACD(12,26,9)، BB(20,2)، ATR(14)، Stoch(14,3,3) عبر pandas-ta؛ دوال نقية `df -> Series` | `analysis/indicators.py` | مطابقة TA-Lib بفارق < 0.01% على 10,000 شمعة | 6 |
| P2-T02 | الحساب التزايدي | عند `candle.closed`: تحميل آخر 500 شمعة من Redis cache، حساب، تخزين آخر القيم في Redis | `analysis/service.py` | زمن الحساب لكل الأطر ≤ 300ms | 4 |
| P2-T03 | الدعم والمقاومة | Pivots يومية وأسبوعية؛ Fractals (n=5) للقمم والقيعان؛ تجميع المستويات المتقاربة (مسافة < 0.25×ATR)؛ قوة المستوى = عدد اللمسات | `analysis/levels.py` + `GET /levels` | اختبار على بيانات معروفة يعيد المستويات المتوقعة | 8 |
| P2-T04 | هيكل السوق | تصنيف القمم/القيعان HH/HL/LH/LL؛ كشف BOS عند إغلاق فوق/تحت آخر قمة/قاع؛ حالة الاتجاه لكل إطار: `up/down/range` | `analysis/structure.py` | اختبارات بسيناريوهات مصطنعة (صعود، هبوط، عرضي) | 8 |
| P2-T05 | أنماط الشموع | ابتلاعية، مطرقة، شهاب، دوجي — بعتبات قابلة للضبط | `analysis/patterns.py` | اختبار لكل نمط (موجب + سالب) | 4 |
| P2-T06 | واجهة الاستراتيجية | `class Strategy(ABC)`: `name`, `params` (Pydantic)، `timeframes`، `evaluate(ctx: MarketContext) -> Vote | None`؛ `Vote` = الاتجاه، الدخول، SL، الأهداف، الثقة، الأسباب؛ سجل استراتيجيات (Registry) | `strategies/base.py` | إضافة استراتيجية = ملف واحد + تسجيل (NFR-15) | 3 |
| P2-T07 | Trend Pullback | الاتجاه: EMA50 > EMA200 على H4 وهيكل صاعد؛ الدخول: لمس EMA50 على H1 + شمعة تأكيد + RSI بين 40–55؛ SL: تحت آخر قاع − 0.5×ATR؛ TP1 = 1.5R، TP2 = 3R؛ والعكس للبيع | `strategies/trend_pullback.py` | اختبارات وحدوية لكل شرط | 6 |
| P2-T08 | London Breakout | النطاق الآسيوي 00:00–06:00 UTC؛ الكسر بين 07:00–10:00 UTC بإغلاق M15 خارج النطاق؛ تجاهل إذا النطاق > 1.5×ATR(D1) أو < 0.3×ATR(D1)؛ SL: منتصف النطاق | `strategies/london_breakout.py` | اختبارات على أيام محددة معروفة | 6 |
| P2-T09 | محرك الباك تست | حدثي شمعة بشمعة **بنفس كود الاستراتيجية** (FR-BT-07)؛ الدخول على الشمعة التالية فقط (لا نظر للمستقبل)؛ إذا لُمس SL و TP في نفس الشمعة → يُحتسب SL (افتراض متحفظ)؛ التكاليف: سبريد متغير حسب الساعة، عمولة لكل لوت، انزلاق عشوائي 0–N نقطة؛ نفس `risk/sizing.py` | `backtest/engine.py`, `costs.py` | اختبار "لا نظر للمستقبل": تغيير بيانات المستقبل لا يغيّر قرارات الماضي | 16 |
| P2-T10 | المقاييس | صافي الربح، نسبة الفوز، PF، Max DD (نسبة ومدة)، Sharpe (سنوي)، متوسط R، عدد الصفقات، أطول سلسلة خسائر | `backtest/metrics.py` | مطابقة حسابات يدوية على 20 صفقة مصطنعة | 4 |
| P2-T11 | Walk-forward | نوافذ متدحرجة: 12 شهراً تحسين / 3 أشهر اختبار؛ تحسين بشبكة معاملات صغيرة (≤ 50 تركيبة لتجنب المواءمة)؛ تقرير منفصل داخل/خارج العينة | `backtest/walk_forward.py` | جدول نتائج لكل نافذة | 8 |
| P2-T12 | حفظ التشغيلات والـ API | جدول `backtest_runs`؛ `POST /backtests` كمهمة Celery تعيد `job_id`؛ `GET /backtests/{id}` مع الحالة والنتائج والصفقات | `api/v1/backtests.py`, `0006_backtests.py` | باك تست 5 سنوات H1 ≤ 60 ثانية (NFR-04) | 6 |
| P2-T13 | تقرير القرار | تشغيل الاستراتيجيتين، مقارنة بالمعايير، توصية | `docs/reports/backtest-phase2.md` | التقرير يحسم: متابعة / تعديل / استبعاد | 4 |

**بوابة الخروج (إلزامية):** استراتيجية واحدة على الأقل تحقق PF > 1.3 **خارج العينة** و Max DD < 15%. إذا فشلت الاستراتيجيتان: العودة إلى P2-T07/T08 أو إضافة S/R Bounce مبكراً — **لا يُبنى نظام تنفيذ لاستراتيجية بلا ميزة**.

---

### P3 — الإشارات والمخاطر والإشعارات

**الهدف:** إشارات معتمدة من مدير المخاطر تصل تيليجرام خلال < 5 ثوانٍ، مع زر الطوارئ وسجل تدقيق كامل.
**المدخلات:** P2 (بعد اجتياز البوابة). **الجهد:** 69 ساعة.
**المراجع:** FR-SIG-* · FR-RSK-* · FR-NTF-01, 03, 04 · US-09 → US-17, US-19, US-36, US-37, US-41

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P3-T01 | جدول الإشارات ودورة الحياة | ترحيل `signals` (القسم 3.1)؛ `lifecycle.py` بجدول انتقالات مسموحة مطابق لـ WORKFLOW §6؛ أي انتقال غير مسموح يرمي استثناء | `signals/lifecycle.py`, `0007_signals.py` | اختبار لكل انتقال مسموح وممنوع | 4 |
| P3-T02 | مجمّع الأصوات | `confidence = Σ(weight_i × conf_i × dir_i) / Σ weight_i`؛ اختيار الدخول/SL من الاستراتيجية الأعلى ثقة في نفس الاتجاه؛ الإصدار فقط إذا `confidence ≥ threshold` (افتراضي 0.65) | `signals/aggregator.py` | اختبارات لأصوات متعارضة ومتوافقة | 6 |
| P3-T03 | Macro Score مؤقت | يعيد 0 (محايد) حتى P6، مع نفس الواجهة | `analysis/macro.py` | يُستدعى في المجمّع دون أثر | 1 |
| P3-T04 | فلتر الأخبار | رفض إذا وُجد حدث `high` ضمن ±N دقيقة (افتراضي 30) | `signals/filters.py` | اختبار بحدث بعد 20 و 40 دقيقة | 3 |
| P3-T05 | فلتر السبريد | رفض إذا السبريد الحالي > حد (افتراضي 2× متوسط السبريد لنفس الساعة) | `signals/filters.py` | اختبار | 2 |
| P3-T06 | حساب اللوت | `Decimal` فقط؛ `lot = floor_to_step((balance × risk%) / (|entry − SL| × contract_size))`؛ حد أدنى وأقصى من الوسيط + حد أقصى من المستخدم؛ رفض إذا الناتج < الحد الأدنى للوسيط | `risk/sizing.py` | اختبارات جدولية + Hypothesis (خاصية: المخاطرة الفعلية ≤ المخاطرة المطلوبة دائماً) | 4 |
| P3-T07 | الحدود | حد الخسارة اليومي/الأسبوعي (محسوب من الصفقات المغلقة + الخسارة العائمة)، إعادة الضبط حسب توقيت خادم الوسيط؛ حد الصفقات المفتوحة (افتراضي 2)؛ حد R:R الأدنى (افتراضي 1.5)؛ سقف المخاطرة 2% لا يُتجاوز حتى من الإعدادات | `risk/limits.py` | اختبار لكل حد، بما فيه حدود منتصف الليل ونهاية الأسبوع | 6 |
| P3-T08 | زر الطوارئ | الحالة في Redis (سريع) + DB (دائم)؛ `GET/POST /kill-switch`؛ كل مسارات التنفيذ تفحصه أولاً؛ نشر `killswitch.changed` | `risk/kill_switch.py`, `api/v1/kill_switch.py` | اختبار: تفعيل ثم محاولة تنفيذ → رفض | 3 |
| P3-T09 | التدقيق | كل قبول/رفض يكتب `audit_log` مع `reason` مرمّز (`RISK_DAILY_LIMIT`, `FILTER_NEWS`, ...)؛ `GET /audit` | ضمن الوحدات + `api/v1/audit.py` | كل إشارة مرفوضة لها سجل بسبب | 3 |
| P3-T10 | انتهاء الصلاحية | مهمة كل دقيقة: `active` و `valid_until < now()` → `expired` + نشر `signal.updated` | `signals/expiry.py` | اختبار بتقديم الوقت (freezegun) | 2 |
| P3-T11 | بوت تيليجرام | ربط الحساب: رمز لمرة واحدة من الإعدادات → `/start <token>`؛ قالب رسالة عربي (الاتجاه، الدخول، SL، الأهداف، R:R، الثقة، الأسباب، الصلاحية)؛ أوامر: `/status`, `/signals`, `/stop` (Kill switch مع تأكيد) | `notifications/telegram_bot.py`, `templates.py`, `0008_telegram.py` | رسالة تصل بتنسيق صحيح على جوال فعلي | 8 |
| P3-T12 | تنبيهات النظام | مستهلك `system.alerts` → تيليجرام للمشرف والمستخدم المعني؛ منع التكرار (مرة كل 10 دقائق لنفس التنبيه) | `notifications/dispatcher.py` | اختبار بتنبيهين متتاليين = رسالة واحدة | 3 |
| P3-T13 | API و WS للإشارات | `GET /signals`, `GET /signals/{id}`, `POST /signals/{id}/cancel`, `GET/PUT /strategies`؛ نقطة `/ws` مع الاشتراك في القنوات (القسم 3.3) ومصادقة بالكوكي | `api/v1/signals.py`, `strategies.py`, `ws.py` | عميل WS تجريبي يستلم `signal.created` | 4 |
| P3-T14 | اختبار الزمن | قياس من `candle.closed` حتى وصول تيليجرام وWS؛ تسجيل المدة في مقياس Prometheus | `tests/integration/test_latency.py` | p95 < 5 ثوانٍ على 200 إشارة مصطنعة (NFR-01) | 4 |
| P3-T15 | تغطية المخاطر | اختبارات كاملة لـ `risk/` | `tests/unit/risk/*` | تغطية 100% (NFR-13) | 6 |
| P3-T16 | استراتيجيتان إضافيتان | S/R Bounce (لمس مستوى قوته ≥ 3 + شمعة رفض)، RSI Divergence (H4/D1 فقط) + باك تست لهما | `strategies/sr_bounce.py`, `rsi_divergence.py` | تقرير باك تست لكل منهما | 10 |

**بوابة الخروج:** تشغيل أسبوع كامل على السوق الحقيقي (بدون تنفيذ): كل الإشارات تصل تيليجرام، p95 < 5 ثوانٍ، ولا إشارة بلا SL أو بمخاطرة > الحد.

> **ملاحظات التنفيذ (P3 منجزة كوداً؛ بوابة الأسبوع الحقيقي تنتظر مصدر الأسعار اللحظي من الوسيط):**
> - الترحيل صار `0005_signals_engine.py`، وهو يضم جداول الإشارات وإعدادات المحرك وحالة النظام وربط تيليجرام في ملف واحد.
> - `GET/PUT /strategies` صارت `/strategy-configs`، حتى لا تتعارض مع `/strategies` في الاختبار الخلفي. انتهاء الصلاحية في `signals/tracking.py`، ويُستدعى من محرك الإشارات مع كل M1 ومن Celery beat كل دقيقة.
> - حد الثقة الافتراضي 0.6 بدل 0.65. السبب أن الاستراتيجية الوحيدة المفعّلة تصوّت بثقة 0.6–0.7، ويمكن تعديل الحد من الإعدادات.
> - اختبار الزمن (P3-T14) يعيد تشغيل يوم حقيقي عبر `ReplaySource`، وقيمة p95 نحو 60ms. مقياس Prometheus مؤجل إلى P7.
> - P3-T16: فشلت الاستراتيجيتان في البوابة (PF خارج العينة 0.79 و 0.92)، فبقيتا معطلتين بالسبب `NO_EDGE_P3`. التفاصيل في [التقرير §8](docs/reports/backtest-phase2.md).

---

### P4 — الواجهة (HTML + CSS + JS)

**الهدف:** لوحة تحكم كاملة بالعربية (RTL) والإنجليزية، فاتحة وداكنة، متجاوبة، آمنة، ومتصلة لحظياً.
**المدخلات:** P4-A يبدأ بعد P1 (بيانات وهمية)؛ P4-B يحتاج P3. **الجهد:** 167 ساعة.
**المراجع:** FR-UI-* · FR-USR-01, 02, 05 · US-30 → US-35, US-39, US-40

#### P4-A: أساس الواجهة (63 ساعة)

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P4-T01 | Design Tokens | متغيرات CSS على `:root`: الألوان (خلفية، سطح، نص، حدود، أساسي، `--buy` أخضر، `--sell` أحمر، تحذير، خطأ)، مقياس مسافات 4px (`--space-1..10`)، مقياس خطوط (`--fs-xs..2xl`)، أنصاف أقطار، ظلال، مدد حركة؛ نسخة داكنة تحت `[data-theme="dark"]` و `prefers-color-scheme` | `css/tokens.css` | كل نص/خلفية يحقق تباين WCAG AA (4.5:1) في الوضعين | 4 |
| P4-T02 | الأساس و RTL | Reset حديث؛ `html[dir="rtl"]`؛ استخدام حصري لـ Logical Properties (`margin-inline-start`, `inset-inline-end`, `padding-block`)؛ فئة `.num` للأسعار: `direction: ltr; unicode-bidi: isolate; font-variant-numeric: tabular-nums`؛ `@font-face` محلي بـ `font-display: swap` | `css/base.css`, `assets/fonts/*` | Stylelint يمنع `left/right/margin-left`؛ الصفحة تنقلب صحيحاً بين ar/en | 3 |
| P4-T03 | التخطيط | `app-shell` بـ CSS Grid: شريط جانبي + شريط علوي + محتوى؛ نقاط توقف: 640 / 1024 / 1280px؛ على الجوال: الشريط الجانبي يصبح درجاً (drawer)؛ حد أدنى للمس 44px | `css/layout.css` | لا تمرير أفقي من 360px حتى 1920px | 4 |
| P4-T04 | الوضع الليلي | `theme.js`: القراءة من `localStorage` (داخل try/catch) ← ثم `prefers-color-scheme`؛ تعيين `data-theme` قبل الرسم (سكربت صغير في `<head>` كملف خارجي لتوافق CSP) لمنع الوميض | `js/core/theme.js` | لا وميض أبيض عند التحميل بالوضع الداكن | 2 |
| P4-T05 | الترجمة | `i18n.js`: تحميل `ar.json`/`en.json`؛ سمات `data-i18n="key"` و `data-i18n-attr="placeholder:key"`؛ `t(key, vars)`؛ تغيير `lang` و `dir` على `<html>`؛ `Intl.NumberFormat` و `Intl.DateTimeFormat` حسب اللغة؛ سكربت فحص يتأكد أن المفاتيح متطابقة في الملفين | `js/core/i18n.js`, `i18n/*.json`, `scripts/check-i18n.js` | فحص المفاتيح يمر في CI؛ لا نص ثابت في HTML | 5 |
| P4-T06 | عميل API | `api.js`: `get/post/put/del`؛ `credentials: 'same-origin'`؛ ترويسة `X-CSRF-Token` من كوكي قابل للقراءة؛ مهلة 15 ثانية عبر `AbortController`؛ تحويل الأخطاء إلى `ApiError{code,message}`؛ عند 401 → محاولة `/auth/refresh` مرة واحدة ثم التوجيه لـ `login.html?next=` | `js/core/api.js` | اختبارات وحدوية بـ `fetch` مُحاكى | 4 |
| P4-T07 | عميل WebSocket | `ws.js`: اتصال واحد مشترك؛ إعادة اتصال بـ Backoff أسي مع Jitter (1s → 30s)؛ ping كل 20 ثانية وإغلاق إذا لا pong خلال 10 ثوانٍ؛ إعادة الاشتراك بالقنوات بعد الاتصال؛ `on(type, handler)`؛ مؤشر حالة الاتصال في الواجهة | `js/core/ws.js` | اختبار: إيقاف الخادم ثم تشغيله → استعادة تلقائية خلال ≤ 30 ثانية | 5 |
| P4-T08 | مخزن الحالة | `store.js`: `class Store extends EventTarget` مع `get/set/subscribe`؛ مفاتيح: `user`, `settings`, `killSwitch`, `connection`, `openTrades` | `js/core/store.js` | اختبارات وحدوية | 2 |
| P4-T09 | المكوّنات | Custom Elements (Light DOM): `<app-shell>`, `<kill-switch>` (ظاهر دائماً، تأكيد بمودال مع خيار إغلاق الصفقات)، `<signal-card>`, `<data-table>` (فرز، ترقيم، تصفية، حالة فارغة، حالة تحميل)، `<app-modal>` (focus trap + Esc)، `<app-toast>` (`aria-live="polite"`)، `<stat-tile>`, `<status-badge>`؛ كل مكوّن: ملف JS + ملف CSS، ويستخدم `textContent` للبيانات | `js/components/*`, `css/components/*` | صفحة `dev/components.html` تعرض كل مكوّن بكل حالاته | 16 |
| P4-T10 | غلاف الشارت | `<price-chart>` فوق Lightweight Charts v5: شموع، خطوط EMA، `createPriceLine` لـ الدخول/SL/TP، علامات (markers) للإشارات، تبديل الإطار، تحديث لحظي من `price.tick`، تحميل تاريخي عند التمرير لليسار، ألوان من Design Tokens وتتحدث مع الثيم، `ResizeObserver` | `js/components/price-chart.js` | 5000 شمعة تُرسم بسلاسة (≥ 50fps عند التحريك) | 12 |
| P4-T11 | وضع البيانات الوهمية | `mock.js`: عند `?mock=1` أو `config.MOCK=true` يعترض `api.js` ويعيد ملفات `mocks/*.json`، ويحاكي أحداث WS بمؤقت | `js/core/mock.js`, `mocks/*` | كل الصفحات تعمل بدون خلفية | 4 |
| P4-T12 | قائمة فحص الأمان | لا `innerHTML` مع بيانات خارجية (قاعدة ESLint `no-unsanitized`)، لا سكربتات inline، لا `eval`، روابط خارجية بـ `rel="noopener noreferrer"` | إعداد ESLint | CI يفشل عند المخالفة | 2 |

#### P4-B: الصفحات (82 ساعة)

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P4-T13 | الدخول والتسجيل | `login.html` (بريد + كلمة مرور ← خطوة 2FA إذا مفعلة)، `register.html` (قوة كلمة المرور، **موافقة إلزامية على إخلاء المسؤولية**)، رسائل أخطاء واضحة، منع الإرسال المزدوج | `login.html`, `register.html`, `pages/login.js`, `register.js` | US-39, US-40 معايير القبول تمر | 8 |
| P4-T14 | لوحة التحكم | `index.html`: الشارت (عرض كامل على Desktop)، بطاقة حالة السوق، الإشارات النشطة، الصفقات المفتوحة مع P/L لحظي، ملخص اليوم (الربح/الخسارة، المتبقي من الحد اليومي)، زر الطوارئ؛ شريط تنبيه عند `data_stale` أو انقطاع الوسيط | `index.html`, `pages/dashboard.js`, `css/pages/dashboard.css` | إشارة جديدة تظهر على الشارت والقائمة خلال ≤ 1 ثانية من وصول WS | 12 |
| P4-T15 | الإشارات | جدول بالتصفية (الحالة، الاستراتيجية، التاريخ، الاتجاه) مع تزامن الفلاتر في URL؛ درج تفاصيل: الأسباب، الشرح، الأصوات، سجل القرارات من `/audit`، وسبب الرفض؛ زر "تنفيذ" (يظهر في P5) | `signals.html`, `pages/signals.js` | US-10, US-13 تمر | 8 |
| P4-T16 | الصفقات | تبويبا مفتوحة/مغلقة؛ P/L لحظي بالدولار و R؛ زر إغلاق يدوي بتأكيد | `trades.html`, `pages/trades.js` | تحديث لحظي دون إعادة تحميل | 6 |
| P4-T17 | الأداء | `<equity-chart>` (خط Lightweight Charts)، جدول شهري (خلية ملونة حسب النتيجة + نص)، توزيع حسب الاستراتيجية، مقارنة Demo مع الباك تست | `performance.html`, `pages/performance.js` | US-33 تمر | 8 |
| P4-T18 | الباك تست | نموذج (الاستراتيجية، الفترة، المعاملات مولّدة من JSON Schema للاستراتيجية)، تشغيل ← متابعة الحالة (polling كل 2 ثانية)، النتائج (المقاييس + المنحنى + الصفقات)، مقارنة حتى 4 تشغيلات، شارة الأهلية | `backtest.html`, `pages/backtest.js` | US-26 → US-29 تمر | 12 |
| P4-T19 | الإعدادات | أقسام: المخاطرة (حقل رقمي 0.1–2% مع تحقق في الواجهة **والخلفية**)، الاستراتيجيات (تفعيل، وزن، معاملات)، أوقات التداول، الإشعارات، وضع التنفيذ، ربط تيليجرام، 2FA، اللغة والثيم؛ حفظ لكل قسم مع toast | `settings.html`, `pages/settings.js` | US-15, US-34 تمر | 10 |
| P4-T20 | لوحة المشرف | حالة الخدمات، آخر تحديث لكل مصدر بيانات، المستخدمون، تكلفة AI (تُملأ في P6) | `admin.html`, `pages/admin.js` | يظهر فقط لدور `admin` (تحقق في الخلفية) | 6 |
| P4-T21 | إمكانية الوصول | تنقل كامل بلوحة المفاتيح، `:focus-visible`، `aria-label` للأزرار الأيقونية، عناوين هرمية، الألوان ليست المؤشر الوحيد (سهم + نص شراء/بيع)، `prefers-reduced-motion` | إصلاحات عبر الملفات | فحص axe-core عبر Playwright بلا أخطاء حرجة | 4 |
| P4-T22 | اختبارات E2E | Playwright: التسجيل والدخول، عرض إشارة، تفعيل Kill switch، تغيير اللغة (لقطة RTL)، تغيير الثيم، رفض مخاطرة 3%؛ على Chromium و WebKit، مقاسي 390px و 1440px | `tests/e2e/*.spec.js` | كلها تمر في CI | 8 |

#### P4-C: دعم الخلفية للواجهة (22 ساعة)

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P4-T23 | المصادقة | Argon2id لكلمات المرور؛ Access JWT (15 دقيقة) + Refresh (7 أيام، مع تدوير وإبطال) في كوكيز `httpOnly; Secure; SameSite=Strict`؛ CSRF بنمط Double-submit؛ 2FA TOTP (pyotp) مع رموز احتياطية؛ حد معدل: 5 محاولات دخول / 15 دقيقة لكل IP وبريد؛ تسجيل كل دخول في التدقيق | `api/v1/auth.py`, `core/security.py` | اختبارات: كلمة خاطئة، قفل، انتهاء التوكن، CSRF مفقود = 403 | 12 |
| P4-T24 | API الإعدادات | `GET/PUT /settings` بتحقق Pydantic (المخاطرة ≤ 2% إلزامياً)؛ تسجيل كل تغيير في التدقيق | `api/v1/settings.py` | PUT بمخاطرة 3% = 422 | 4 |
| P4-T25 | API الأداء | منحنى رأس المال من الصفقات المغلقة، التجميع الشهري (Timescale `time_bucket`)، حسب الاستراتيجية | `api/v1/performance.py` | مطابقة مع حساب يدوي | 6 |

**بوابة الخروج:** كل الصفحات تعمل على بيانات حقيقية، Lighthouse ≥ 90 للأداء وإمكانية الوصول، تحميل لوحة التحكم < 2 ثانية (NFR-03)، E2E أخضر.

> **ملاحظات التنفيذ (P4 منجزة):**
> - **الترحيل:** صار `0006_auth_trading_hours.py`، ويضيف أعمدة التحقق بخطوتين، وجدول `refresh_tokens`، وأوقات التداول، والنتيجة `manual`.
> - **الصفقات:** قبل ربط الوسيط (P5) الصفقات "ورقية"، أي الإشارات المعتمدة نفسها بنتيجتها الافتراضية. الربح/الخسارة اللحظي يُحسب من سعر الشراء/البيع لحظة الطلب، والإغلاق اليدوي يغلق الصفقة الورقية بالسعر الحي، ويرفض الإغلاق إذا كان السعر أقدم من دقيقتين.
> - **`/settings`:** قيم المخاطرة وأوقات التداول تخص المحرك، أي حساباً واحداً لكل تثبيت، فلا يعدّلها إلا المشرف. تفضيلات العرض تخص كل مستخدم. أول حساب يُسجَّل يصبح المشرف.
> - **أوقات التداول:** فلتر جلسات (آسيا/لندن/نيويورك بتوقيت UTC) برمز الرفض `FILTER_SESSION`.
> - **الأداء:** يُحسب في Python من الصفقات المغلقة، ولا يستخدم `time_bucket`، ليعمل على PostgreSQL و SQLite معاً.
> - **التحقق بخطوتين:** المفتاح يُعرض نصاً مع رابط `otpauth://`، ولا يُعرض رمز QR لأنه يحتاج مكتبة إضافية.
> - **زر الطوارئ:** قاعدة البيانات صارت المرجع عند كل قراءة لها جلسة، و Redis نسخة احتياطية سريعة. سبب التغيير أن Redis متوقف أو مستعاد من نسخة قديمة كان يمكن أن يُخفي زر طوارئ مفعّلاً.
> - **الاختبارات:** E2E على Chromium و WebKit بمقاسي 1440px و 390px، مع فحص axe على كل الصفحات في CI. Lighthouse وزمن تحميل لوحة التحكم لم يُقاسا بعد على بيئة إنتاج، وهما جزء من بوابة P7.

---

### P5 — التنفيذ على حساب Demo

**الهدف:** تنفيذ نصف آلي ثم آلي على Demo بأمان كامل، ثم 30 يوماً / 100 صفقة مراقبة.
**المدخلات:** P3 + P4-B. **الجهد:** 67 ساعة + فترة المراقبة.
**المراجع:** FR-EXE-* · FR-RSK-08, 09 · FR-USR-03 · US-18, US-20 → US-25

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P5-T01 | واجهة التنفيذ | `class BrokerExecution(ABC)`: `account_info()`, `place_order(req)`, `modify(order_id, sl, tp)`, `close(order_id, lot=None)`, `positions()`, `symbol_spec()` | `execution/base.py` | محوّل وهمي `FakeBroker` للاختبارات | 3 |
| P5-T02 | محوّل الوسيط | تنفيذ الواجهة للوسيط المختار؛ **SL و TP مرفقان بالأمر نفسه** (FR-EXE-03)؛ ربط أخطاء الوسيط برموز موحدة | `execution/adapters/*.py` | أمر شراء وبيع حقيقي على Demo بـ 0.01 لوت يُفتح ويُغلق | 16 |
| P5-T03 | تشفير حسابات الوسيط | جدول `broker_accounts` (`mode` = demo/live، افتراضي demo)؛ AES-256-GCM عبر `cryptography`، المفتاح من ملف secret خارج قاعدة البيانات، مع دعم تدوير المفتاح | `core/crypto.py`, `0009_broker_accounts.py` | لا يظهر أي مفتاح نصاً صريحاً في DB أو السجلات | 4 |
| P5-T04 | خدمة التنفيذ | فحوصات قبل الأمر بالترتيب: Kill switch ← الحساب متصل ← الإشارة `active` و `valid_until` لم ينتهِ ← انحراف السعر ≤ حد (افتراضي 0.3×ATR) ← إعادة فحص كل حدود المخاطر ← حساب اللوت من الرصيد الحالي؛ `idempotency_key = signal_id + account_id` يمنع التنفيذ المزدوج | `execution/service.py` | ضغطتان متتاليتان على "تنفيذ" = أمر واحد فقط | 8 |
| P5-T05 | مراقبة الصفقات | عند TP1: إغلاق جزئي (افتراضي 50%) + نقل SL إلى الدخول (+ السبريد)؛ Trailing اختياري = `max(SL الحالي, السعر − k×ATR)`؛ كل تعديل يُسجَّل وينشر `trade.updated` | `execution/monitor.py` | اختبار بمسار سعري مصطنع عبر FakeBroker | 8 |
| P5-T06 | إعادة الاتصال والمزامنة | Backoff أسي؛ عند الاتصال وعند بدء الخدمة: مقارنة `positions()` مع جدول `trades` ← تحديث المغلقة، استيراد المجهولة كـ `manual`، تنبيه عند أي اختلاف | `execution/reconcile.py` | إعادة تشغيل `api` أثناء صفقة مفتوحة = لا فقدان (NFR-07) | 8 |
| P5-T07 | أوضاع التنفيذ والأهلية | `signals_only` / `semi_auto` / `auto`؛ `GET /strategies/{name}/eligibility` يعيد كل معيار وقيمته؛ منع `auto` لأي استراتيجية غير مؤهلة | `execution/modes.py` | محاولة تفعيل `auto` لاستراتيجية غير مؤهلة = 409 مع التفاصيل | 4 |
| P5-T08 | زر التنفيذ في تيليجرام | Inline keyboard؛ `callback_data` موقّعة (HMAC) وتنتهي مع `valid_until`؛ نفس مسار `execution/service.py` | ضمن `telegram_bot.py` | زر منتهي الصلاحية يرد برسالة واضحة | 4 |
| P5-T09 | واجهة التنفيذ | صفحة ربط الوسيط في الإعدادات (اختبار الاتصال، عرض الرصيد)، زر "تنفيذ" في الإشارات ولوحة التحكم مع ملخص قبل التأكيد (اللوت، المخاطرة بالدولار)، مسار التحول لـ Live: ملخص أداء Demo + تحذير + رمز 2FA | تعديلات `settings.js`, `signals.js`, `dashboard.js` | US-20, US-22, US-24 تمر | 6 |
| P5-T10 | اختبارات الفوضى | قطع الشبكة عن الوسيط 2 دقيقة، إعادة تشغيل كل الحاويات أثناء صفقة، رفض الوسيط للأمر، تفعيل Kill switch مع 2 صفقات مفتوحة | `tests/integration/test_chaos.py` + `docs/reports/chaos.md` | كل سيناريو ينتهي بحالة متسقة وتنبيه صحيح | 6 |
| P5-T11 | مراقبة Demo | تفعيل `semi_auto` أسبوعين ثم `auto` للاستراتيجيات المؤهلة؛ تقرير أسبوعي آلي: مقارنة PF ونسبة الفوز ومتوسط الانزلاق مع الباك تست | `docs/reports/demo-week-N.md` | 100 صفقة و 30 يوماً على الأقل | — |

> **ملاحظات التنفيذ (P5 منجزة كوداً، 2026-09-25؛ تنتظر كلمة المرور الرئيسية لحساب Demo ثم المراقبة P5-T11):**
> - **البنية:** `app/execution/` تضم `base.py` (الواجهة ورموز الأخطاء)، `mt5.py`، `fake.py`، `service.py` (الفحوص والأمر)، `monitor.py` (الإغلاق الجزئي والمطابقة وإيقاف الطوارئ)، `modes.py` (الأهلية)، و `worker.py` (العملية الوحيدة التي ترسل أوامر، على جهاز MT5). جدول `executions` في الترحيل `0007`، و `engine_settings.execution_mode`.
> - **منع التكرار:** `executions.signal_id` فريد (حساب واحد لكل نشر)، فالمفتاح هو `signal_id` وحده.
> - **انحراف السعر:** الحد 0.3 × مسافة الوقف بدل 0.3 × ATR. المعنى نفسه (نسبة من المخاطرة) لكنه لا يحتاج ATR لحظة التنفيذ.
> - **المطابقة (P5-T06):** داخل `monitor.py`، لا في ملف منفصل. الصفقات المجهولة لا تُستورد، بل يُرسل تنبيه `execution.orphan` ولا تُلمس.
> - **P5-T03:** لم يُنشأ جدول حسابات مشفّر؛ بيانات الدخول في `backend/.env` على جهاز الطرفية فقط. التفاصيل في ADR 001.
> - **الواجهة (P5-T09):** لوحة الوسيط ووضع التنفيذ في الإعدادات؛ زر "تنفيذ" مع ملخص اللوت والمخاطرة في درج الإشارات (بطاقات لوحة التحكم تفتح الدرج نفسه)؛ مفتاح "تنفيذ آلي" لكل استراتيجية يرفض غير المؤهلة ويشرح السبب. مسار التحول إلى Live مؤجل إلى P7.
> - **الاختبارات:** سيناريوهات الفوضى في `docs/reports/chaos.md`.
> - **الأهلية الآن:** لا توجد استراتيجية تجتاز بوابة الاختبار الخلفي (كسر لندن هشّ: PF 1.05)، فالوضع الآلي لن يُنفذ شيئاً. شبه الآلي متاح لأي إشارة معتمدة.

**بوابة الخروج:** 100 صفقة Demo، انحراف PF عن الباك تست ≤ 20%، صفر صفقات بلا SL أو بحجم زائد، صفر تنفيذ مزدوج.

---

### P6 — التحليل الأساسي والذكاء الاصطناعي

**الهدف:** مشاعر الأخبار، شرح عربي للإشارات، تقرير يومي، Macro Score حقيقي، ونموذج ML يُعتمد فقط إن حسّن النتائج.
**المدخلات:** P4-B (يمكن بالتوازي مع مراقبة Demo). **الجهد:** 49 ساعة.
**المراجع:** FR-ANL-07 → 10 · FR-SIG-08 · NFR-18 · US-07, US-08, US-10, US-42

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P6-T01 | عميل Claude | غلاف فوق anthropic SDK: مهلة، إعادة محاولة، تسجيل الرموز والتكلفة لكل استدعاء في جدول `ai_usage`، **سقف ميزانية شهري** يوقف الاستدعاءات غير الأساسية عند بلوغه | `ai/claude_client.py`, `0010_ai_usage.py` | تجاوز السقف في اختبار = رفض + تنبيه | 4 |
| P6-T02 | مشاعر الأخبار | `claude-haiku-4-5` مع مخرجات JSON منظّمة: `{sentiment: -1..1, relevance: 0..1, impact: low/medium/high}`؛ دفعات من 20 عنواناً؛ تخزين في `news.sentiment` | `ai/sentiment.py` | دقة ≥ 80% على 100 عنوان مصنّف يدوياً | 6 |
| P6-T03 | شرح الإشارة | `claude-sonnet-5`: من الأسباب والمؤشرات إلى فقرة عربية ≤ 5 أسطر؛ تشغيل غير متزامن **لا يؤخر إرسال الإشارة** (تُرسل الإشارة ثم يُحدَّث الشرح)؛ بديل عند الفشل = قائمة الأسباب | `ai/explain.py` | زمن الإشارة p95 لا يتغيّر بعد التفعيل | 5 |
| P6-T04 | التقرير اليومي | 07:00 بتوقيت المستخدم: الاتجاه لكل إطار، المستويات، أحداث اليوم، المشاعر، الإشارات السابقة ونتائجها؛ إرسال تيليجرام + عرض في اللوحة | `ai/report.py` | تقرير يصل يومياً لمدة أسبوع | 4 |
| P6-T05 | Macro Score حقيقي | مكونات: اتجاه DXY (20 يوم)، اتجاه العائد الحقيقي، مشاعر الأخبار (24 ساعة)؛ ناتج −1..1؛ أثره: تعديل الثقة ±10% كحد أقصى؛ **يُعتمد فقط إذا حسّن باك تست خارج العينة** | `analysis/macro.py` | تقرير مقارنة قبل/بعد | 6 |
| P6-T06 | نموذج ML | الخصائص: المؤشرات، المسافة من المستويات، الساعة، اليوم، التقلب، Macro Score؛ الهدف: وصول TP1 قبل SL؛ LightGBM مع `TimeSeriesSplit` (لا خلط عشوائي)؛ يُستخدم **كفلتر إضافي فقط**؛ حفظ النموذج بإصدار | `ai/ml/*` | يُعتمد فقط إذا رفع PF خارج العينة ≥ 0.1 دون خفض عدد الصفقات > 40% | 20 |
| P6-T07 | الواجهة | بطاقة حالة السوق تعرض المشاعر و Macro Score؛ الشرح في درج الإشارة؛ بطاقة تكلفة AI في لوحة المشرف | تعديلات الصفحات | US-07, US-08, US-10 تمر | 4 |

**بوابة الخروج:** كل مكوّن AI إما مُثبت الفائدة بالأرقام أو معطّل افتراضياً.

> **ملاحظات التنفيذ (P6 منجزة كوداً، 2026-09-25):**
> - **T01 عميل Claude:** في `app/ai/client.py`. مهلة 30 ثانية، ومحاولتان إضافيتان عبر SDK. كل استدعاء، ناجحاً أو فاشلاً، يُسجَّل في `ai_usage` (الترحيل `0008`). عند بلوغ `AI_MONTHLY_BUDGET_USD` (افتراضياً 10$) تُرفض الاستدعاءات، ويُرسل تنبيه `ai.budget_exceeded` مرة واحدة في الشهر. سعر Sonnet 5 مفترض مثل Sonnet 4.x (3$/15$ لكل مليون رمز) حتى يُؤكَّد. **كل ميزة لها بديل بدون ذكاء اصطناعي.**
> - **T02 المشاعر:** Haiku 4.5 على دفعات من 20 عنواناً، كل 10 دقائق. تحتاج `ANTHROPIC_API_KEY`. بوابة الدقة 80% أداتها جاهزة (`app.ai.sentiment_eval`)، و100 عنوان حقيقي مُصدَّرة في `docs/reports/data/sentiment-labels.csv`. **تنتظر تصنيفاً يدوياً ومفتاحاً.**
> - **T03 الشرح:** يعمل بعد نشر الإشارة في مهمة خلفية، فلا يؤخرها. البديل فقرة من قالب ثابت بدل قائمة الأسباب، فلا يبقى الشرح فارغاً.
> - **T04 التقرير اليومي:** يُفحص كل 10 دقائق، ويُنشأ مرة واحدة في اليوم بعد الساعة 07:00 بتوقيت `REPORT_TIMEZONE`. الحقائق تُجمع دائماً دون ذكاء اصطناعي، والذكاء الاصطناعي يكتب النص فقط. يُرسل إلى تيليجرام ويُعرض في لوحة التحكم، مع زر "إنشاء الآن" للمشرف. أول تقرير حقيقي أُنشئ في 2026-09-25.
> - **T05 Macro Score:** ❌ **غير معتمد** (`docs/reports/macro-score.md`). التحسّن في كسر لندن لم يتجاوز الصدفة (p≈0.10)، وساء في الأشهر الستة الأخيرة. يُعرض ويُسجَّل للمعلومة فقط.
> - **T06 ML:** ⚠️ **غير مفعّل** (`docs/reports/ml-study.md`). كسر لندن اجتاز الشرط المسجل مسبقاً (+0.16 PF)، لكن على الحد: AUC 0.55، و3 من 7 نسخ فقط تجتاز الشرط. يُعاد اختباره بعد 100 صفقة Demo. مكتبتا LightGBM و scikit-learn في مجموعة dev، لأن التشغيل لا يعتمد عليهما.
> - **T07 الواجهة:** المشاعر ومكوّنات Macro في بطاقة السوق، وبطاقة التقرير اليومي، وتكلفة الذكاء الاصطناعي في صفحة المشرف. الشرح موجود أصلاً في درج الإشارة.
> - **مزوّد الذكاء الاصطناعي (طلب المستخدم، 2026-09-25):** العميل صار عاماً: Anthropic أو أي خادم متوافق مع OpenAI عبر `AI_BASE_URL` (Groq، OpenRouter، Gemini، Together، DeepSeek، Ollama محلياً). مستويان `fast` و`smart` يُربطان بنماذج من الإعدادات، وأسعار قابلة للضبط (0 للمجاني) وسقف استدعاءات يومي.
> - **سكالبينغ AI (`ai_scalper`):** استراتيجية `needs_ai` تقترح إعدادات M5 على الهيكل، والنموذج يقرر (`app/ai/trader.py`) ضمن حواجز صلبة: وقف دائماً 0.5–3 ATR، هدف أول 0.8–2 R ثم تعادل، ثقة ≥ 0.6، بدون مزوّد لا صفقة. لا تُختبر خلفياً (تسرّب معرفة النموذج)، فأُضيفت **بوابة اختبار أمامي** إلى الأهلية: آخر 100 إشارة ورقية بـ PF ≥ 1.3 تكافئ بوابة الاختبار الخلفي. التفاصيل: `docs/research/ai-scalper.md`.


---

### P7 — التقوية والنشر

**الهدف:** نظام آمن ومراقَب ومنشور على VPS، مع نسخ احتياطي مُختبر وكتيّب تشغيل.
**المدخلات:** P5 (بعد المراقبة) + P6. **الجهد:** 32 ساعة.
**المراجع:** NFR-05 → NFR-16

| المعرّف | المهمة | التفاصيل التقنية | المخرجات | معيار الإنجاز | س |
|---|---|---|---|---|---|
| P7-T01 | مراجعة الأمان | قائمة OWASP Top 10؛ `pip-audit` و `npm audit`؛ فحص الأسرار في المستودع (gitleaks)؛ مراجعة CSP والكوكيز وحدود المعدل | `docs/reports/security.md` | صفر ثغرات حرجة/عالية مفتوحة | 6 |
| P7-T02 | اختبار الحمل والزمن | Locust: 50 مستخدماً متزامناً + 200 اتصال WS؛ قياس p95 للـ API والإشارات | `tests/load/*` + تقرير | NFR-01 → NFR-03 تتحقق تحت الحمل | 4 |
| P7-T03 | النسخ الاحتياطي | `pg_dump` يومي مشفّر إلى تخزين خارجي، احتفاظ 30 يوماً؛ **تجربة استعادة فعلية** | `scripts/backup.sh`, `scripts/restore.sh` | استعادة ناجحة على خادم نظيف موثقة بالوقت | 4 |
| P7-T04 | المراقبة | Sentry للخلفية والمتصفح؛ Prometheus + Grafana: زمن الإشارة، أخطاء الوسيط، عمر آخر سعر، الصفقات المفتوحة، تكلفة AI؛ تنبيهات إلى تيليجرام | `monitoring/*`, `docker-compose.prod.yml` | تنبيه تجريبي يصل لكل قاعدة | 6 |
| P7-T05 | النشر | VPS قريب من خوادم الوسيط؛ جدار ناري (22 بمفتاح فقط، 80، 443)؛ TLS تلقائي (Caddy أو Certbot)؛ مستخدم غير root؛ تحديثات أمنية تلقائية؛ نشر عبر GitHub Actions بأمر `docker compose pull && up -d` | `scripts/deploy.sh`, `.github/workflows/deploy.yml` | النشر بأمر واحد، والرجوع لإصدار سابق بأمر واحد | 6 |
| P7-T06 | كتيّب التشغيل | إجراءات: انقطاع الوسيط، انقطاع البيانات، بلوغ حد الخسارة، تدوير المفاتيح، الاستعادة، تفعيل Kill switch يدوياً من الخادم | `docs/runbook.md` | شخص آخر ينفّذ إجراءً من الكتيّب بنجاح | 4 |
| P7-T07 | بوابة Live | قائمة تحقق SRS §7.2 مع الأدلة (روابط التقارير)؛ التوصية: البدء بمخاطرة 0.5% في أول شهر Live | `docs/live-gate.md` | كل البنود ✅ بأدلة، وقرار المستخدم موثّق | 2 |

---

## 6. تعريف الإنجاز (Definition of Done)

تُعتبر أي مهمة منجزة فقط إذا:

- [ ] الكود مدموج عبر Pull Request مع مراجعة.
- [ ] CI أخضر (lint + اختبارات + فحص مفاتيح الترجمة).
- [ ] اختبارات جديدة تغطي السلوك المضاف (100% لوحدات `risk/` و `execution/service.py`).
- [ ] لا نصوص ثابتة في الواجهة — كل نص في `ar.json` و `en.json`.
- [ ] الصفحة/المكوّن يعمل في: العربية والإنجليزية، الفاتح والداكن، 390px و 1440px.
- [ ] لا أسرار في الكود أو السجلات.
- [ ] كل قرار مالي (إشارة، رفض، أمر، تعديل) له سجل تدقيق.
- [ ] الوثائق محدّثة (README / ADR / runbook) إذا تغيّر السلوك.

---

## 7. ملخص الجهد

| المرحلة | الساعات | أسابيع (40 س/أسبوع) | يعتمد على |
|---|---|---|---|
| P0 التأسيس | 27 | 0.7 | — |
| P1 البيانات | 63 | 1.6 | P0 |
| P2 التحليل + الباك تست | 83 | 2.1 | P1 |
| P3 الإشارات والمخاطر والإشعارات | 69 | 1.7 | P2 + البوابة |
| P4 الواجهة (A: 63 · B: 82 · C: 22) | 167 | 4.2 | P1 (A)، P3 (B) |
| P5 التنفيذ على Demo | 67 | 1.7 | P3 + P4-B |
| P6 الأساسي + AI | 49 | 1.2 | P4-B |
| P7 التقوية والنشر | 32 | 0.8 | P5 + P6 |
| **المجموع** | **557** | **≈ 14 أسبوعاً** | |
| هامش احتياطي 20% | 111 | 2.8 | |
| مراقبة Demo (زمن تقويمي، لا جهد تطوير كامل) | — | 4+ | |

**التقدير الإجمالي:** حوالي **17 أسبوع عمل لمطوّر واحد** + **4 أسابيع مراقبة Demo** على الأقل.
مع مطوّرَين (خلفية + واجهة) بالتوازي: حوالي **10–11 أسبوعاً** + المراقبة.

---

## 8. المخاطر التقنية للخطة

| الخطر | الأثر | التخفيف في الخطة |
|---|---|---|
| لا توجد استراتيجية تجتاز بوابة P2 | توقف المشروع قبل الاستثمار في التنفيذ | البوابة موضوعة عمداً قبل P3؛ خيار إضافة S/R Bounce مبكراً |
| MT5 لا يعمل على Linux | تأخير P1 و P5 | قرار P0-T00 مبكراً؛ بدائل: OANDA، MetaApi.cloud، جسر MQL5 |
| تعقيد الواجهة بدون إطار عمل | بطء التطوير وتكرار الكود | مكوّنات Custom Elements موحدة + صفحة معرض المكوّنات (P4-T09) + وضع البيانات الوهمية |
| الإفراط في المواءمة | نتائج Demo أسوأ من الباك تست | Walk-forward، ≤ 50 تركيبة معاملات، بوابة انحراف 20% |
| تأخير AI لإرسال الإشارة | تجاوز 5 ثوانٍ | الشرح غير متزامن (P6-T03) |
| تكلفة APIs | تجاوز الميزانية | سقف ميزانية في P6-T01 + تنبيه |
| تنفيذ مزدوج أو بحجم خاطئ | خسارة مالية | `idempotency_key`، إعادة فحص المخاطر قبل كل أمر، سقف لوت، Kill switch، اختبارات 100% |
