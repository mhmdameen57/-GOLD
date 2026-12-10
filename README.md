# منصة تحليل الذهب وتوليد الصفقات (XAU/USD)

منصة ويب تجمع بيانات الذهب، تحللها، تولّد إشارات بإدارة مخاطر صارمة، وتنفّذ الصفقات عبر وسيط.

> ⚠️ تداول الذهب بالرافعة المالية عالي المخاطر. المنصة أداة مساعدة ولا تضمن الربح. البدء إلزامياً على حساب Demo.

## الوثائق

| الوثيقة | المحتوى |
|---|---|
| [GOLD_TRADING_PLATFORM.md](GOLD_TRADING_PLATFORM.md) | فكرة المشروع والتصميم العام |
| [SRS.md](SRS.md) | المتطلبات الوظيفية وغير الوظيفية |
| [USER_STORIES.md](USER_STORIES.md) | قصص المستخدم ومعايير القبول |
| [WORKFLOW.md](WORKFLOW.md) | مخططات سير العمل |
| [BUILD_PLAN.md](BUILD_PLAN.md) | خطة البناء بالمراحل والمهام |
| [docs/adr/](docs/adr/) | القرارات المعمارية |
| [docs/reports/](docs/reports/) | تقارير القرار (نتائج الاختبار الخلفي) |

## التقنيات

- **الواجهة:** HTML + CSS + JavaScript (ES Modules) — بدون إطار عمل وبدون Build.
- **الخلفية:** Python 3.12 + FastAPI + SQLAlchemy (async) + Celery.
- **البيانات:** PostgreSQL 16 + TimescaleDB، Redis.
- **التشغيل:** Docker Compose + Nginx.

## التشغيل

### الطريقة الكاملة (Docker)

```bash
make up          # ينسخ .env.example إلى .env ويشغّل كل الخدمات
# افتح http://localhost:8080
make logs        # السجلات
make down        # الإيقاف
```

### بدون Docker (للتطوير المحلي)

المتطلبات: [uv](https://docs.astral.sh/uv/) و Node.js 20+.

```bash
# الخلفية
cd backend
uv sync
uv run uvicorn app.main:app --reload      # http://localhost:8000/api/docs

# الواجهة (في طرفية أخرى، من جذر المشروع)
npm install
npm run serve                             # http://localhost:5173
```

**الدخول لأول مرة:** أنشئ حساب المدير من الطرفية: `cd backend && uv run python -m app.users create-admin you@example.com` (يطلب كلمة المرور مرتين، ويرقّي الحساب إن كان موجوداً). ثم ادخل من http://localhost:5173/login.html. التسجيل العام مغلق افتراضياً (`REGISTRATION_ENABLED`)، وأي حساب منه مستخدم عادي يرى الإشارات فقط، ولا يدير المخاطرة ولا التنفيذ ولا يرى الحساب.

**بدون خلفية إطلاقاً (بيانات وهمية):** افتح http://localhost:5173/?mock=1. تعمل كل الصفحات بأسعار وإشارات وصفقات وهمية تتحرك لحظياً، ومعرض المكوّنات في `/dev/components.html?mock=1`. للعودة إلى الخادم الحقيقي استخدم `?mock=0`. وضع البيانات الوهمية يعمل على localhost فقط ويظهر شريط تنبيه واضح.
حساب الوضع الوهمي: `demo@example.com` / `Demo-2026-gold`، ورمز التحقق بخطوتين `123456`.

| الصفحة | المسار |
|---|---|
| لوحة التحكم | `/` |
| الإشارات (تصفية + درج التفاصيل وسجل القرارات) | `/signals.html` |
| الصفقات (ورقية حتى P5، ربح/خسارة لحظي) | `/trades.html` |
| الأداء (منحنى رأس المال، شهري، مقارنة بالاختبار الخلفي) | `/performance.html` |
| الاختبار الخلفي | `/backtest.html` |
| الإعدادات (المخاطرة، أوقات التداول، الاستراتيجيات، تيليجرام، التحقق بخطوتين، اللغة) | `/settings.html` |
| دليل الاستخدام (مع حاسبة حجم الصفقة) | `/guide.html` |
| لوحة المشرف | `/admin.html` |
| الدخول / التسجيل | `/login.html`, `/register.html` |
| فحص صحة الخدمات (بدون دخول) | `/status.html` |

بدون PostgreSQL و Redis تعرض صفحة `/status.html` "بعض الخدمات متوقفة" ويعيد `/api/v1/health` الرمز 503 — هذا متوقع. بدون Redis تعمل المنصة لكن بلا تحديث لحظي، ويستغرق الدخول ثانيتين إضافيتين لأن محدِّد المحاولات ينتظر Redis.
لتشغيلهما محلياً ضع عناوينهما في `backend/.env` (`DATABASE_URL`, `REDIS_URL`) ثم `uv run alembic upgrade head`.

## الأسعار الحقيقية من MetaTrader 5 (Windows)

المتطلبات: طرفية MT5 مفتوحة ومسجّلة الدخول، والإعدادات في `backend/.env` (`MT5_LOGIN`، `MT5_SERVER`، `MT5_SYMBOL`، `MT5_PATH`). التفاصيل في [ADR 001](docs/adr/001-broker.md).

`MT5_PASSWORD` اختياري: **بدونه** تتصل خدمة الأسعار بالحساب المفتوح في الطرفية ولا تبدّله أبداً، وتتوقف برسالة واضحة إذا كان الحساب المفتوح غير `MT5_LOGIN`. **معه** (كلمة مرور المستثمر) تسجّل الدخول بنفسها، أي تُرجع الطرفية إلى هذا الحساب بعد كل انقطاع.

كل أمر يُشغَّل في طرفية مستقلة من داخل `backend/`:

```powershell
powershell -File scripts/dev-redis.ps1                        # Redis للتطوير (Garnet، يُنزَّل أول مرة)
uv run --extra mt5 uvicorn app.main:app --port 8000           # الـ API
uv run --extra mt5 python -m app.data.live mt5                # السعر اللحظي + ملء الفجوات
uv run --extra mt5 python -m app.signals.worker               # محرك الإشارات
uv run --extra mt5 celery -A app.workers.celery_app worker --pool=solo
uv run --extra mt5 celery -A app.workers.celery_app beat --schedule=.data/celerybeat-schedule
uv run --extra mt5 python -m app.notifications.bot            # تيليجرام (اختياري)
uv run --extra mt5 python -m app.execution.worker             # التنفيذ على Demo (P5، اختياري): يحتاج MT5_TRADING_PASSWORD و Algo Trading
```

**نسيت كلمة مرور المنصة؟** من مجلد `backend` (تُكتب الكلمة الجديدة مخفية، وتُسجَّل خروج كل الجلسات):
```bash
uv run --extra mt5 python -m app.users list
uv run --extra mt5 python -m app.users reset-password owner@example.com   # أضف --disable-2fa إذا ضاع جهاز التحقق
```

ثم من جذر المشروع: `npm run serve` وافتح http://localhost:5173. للتحقق من الاتصال بالطرفية وحده: `uv run --extra mt5 python scripts/check_mt5.py`.

> `--extra mt5` ضروري في كل أمر. `uv run` بدونه يُزيل مكتبة MetaTrader5 من البيئة.

## التحليل والتنفيذ من Claude عبر MCP

خادم MCP ([app/mcp_server.py](backend/app/mcp_server.py)) يعطي Claude تحليل السوق من بيانات المنصة نفسها: `gold_overview` (صورة كاملة متعددة الأطر في استدعاء واحد)، و`market_status`، و`market_structure`، و`levels`، و`indicators`، و`candles`، و`economic_events`، و`signals`، و`signal_detail`، و`performance`، و`strategies`، و`account` (الحساب ووضع التنفيذ وجاهزية الوسيط)، و`trades`.

أداتا التداول `execute_signal` و`close_trade` هما زرّا «تنفيذ» و«إغلاق» في الواجهة نفسها: تضعان الأمر في طابور عامل التنفيذ، وهو يعيد كل الفحوص (مفتاح الإيقاف، وضع التنفيذ، الحساب التجريبي فقط ما لم يُسمح بالحقيقي، انزياح السعر، حدود المخاطرة وحدود الحساب الممول) ويحسب حجم اللوت بنفسه. وأداة `place_order` تفتح صفقة من تحليل Claude نفسه (اتجاه، وقف، هدف أو هدفان، وسبب يُحفظ مع الصفقة): تُرفض قرب الأخبار عالية التأثير (فلتر الأخبار في الإعدادات) وتحت الحد الأدنى للعائد/المخاطرة، ثم تُسجَّل كإشارة باسم الاستراتيجية `claude_manual` وتمر بالعامل نفسه. وأداة `place_pending_order` تضع أمراً معلقاً (Buy/Sell Limit أو Stop) بطريقتين: `where="broker"` أمر حقيقي عند الوسيط يتنفذ حتى لو كان الجهاز نائماً، تُجرى فحوص المخاطرة ويُحسب اللوت عند وضعه، وتلغيه المنصة عند انتهاء صلاحيته أو تفعيل مفتاح الإيقاف أو تجاوز حدود الحساب الممول؛ و`where="platform"` لا يُرسل شيئاً، بل تراقب المنصة السعر وتنفذ بسعر السوق عند لمس الدخول بعد إعادة كل الفحوص، ولا يتنفذ والمنصة متوقفة. `cancel_pending_order` تلغيه و`pending_orders` تعرض المعلّق منها، وزر «إغلاق» في صفحة الصفقات يلغي الأمر المعلق عند الوسيط. وأداة `modify_trade` تحرّك وقف صفقة مفتوحة أو أهدافها عبر العامل نفسه: الوقف يبقى في جهة الخسارة من السعر ولا يتجاوز الوقف الأصلي (عليه حُسب اللوت)، والهدف الأول قبل النهائي وقبل بلوغه. وكل رفض يذكر أرقامه: الحد الذي بلغته الخسارة ومتى يرتفع، والأهداف أو الوقف التي تحقق الحد الأدنى للعائد/المخاطرة. أدوات التداول معلَّمة كمدمّرة، فيطلب Claude Code الموافقة قبل كل استدعاء، وتُسجَّل في سجل التدقيق باسم `user:claude-mcp`. لا تعمل إلا في وضع `semi_auto` أو `auto` مع عامل تنفيذ متصل.

```bash
claude mcp add gold-platform --scope local -- uv run --directory "<مسار المشروع>/backend" --extra mt5 python -m app.mcp_server
```

## بيانات السوق (P1)

```bash
cd backend
# 5 سنوات M1 مجاناً من Dukascopy (قابل للاستئناف، ~2–3 ساعات)، ثم بناء M5…W1 تلقائياً
uv run python -m app.data.importer dukascopy --from 2021-09-01
# أو من ملف مُصدَّر من MetaTrader 5
uv run python -m app.data.importer csv --file XAUUSD_M1.csv --tf M1 --tz server
# فحص الجودة: فجوات، عطل، قفزات، اتساق الأطر
uv run python -m app.data.validator --from 2021-09-01 --out report.json
```n
### تقرير الصمود (قبل اعتماد أي استراتيجية)

```bash
# نتائج كل سنة، هضبة المعاملات، مضاعفة التكاليف، Monte Carlo، مقارنة باتجاه عشوائي.
# آخر 6 أشهر محجوزة: --final يفتحها مرة واحدة فقط للحكم النهائي.
uv run --extra mt5 python -m app.backtest.robustness london_breakout --from 2022-01-01   --params '{"window_start": 8}' --hypothesis "سبب منطقي لعمل الفكرة، في سطر واحد"
```

كل تشغيل يُسجَّل في `docs/research/experiments.jsonl` مع فرضيته ورقم محاولته.

### الاختبار الخلفي (P2)

```bash
# فترة كاملة، أو walk-forward (12 شهر تحسين / 3 أشهر اختبار) مع شبكة معاملات ≤ 50 تركيبة
uv run python -m app.backtest.cli trend_pullback --from 2022-01-01
uv run python -m app.backtest.cli london_breakout --from 2022-01-01 --walk-forward --grid '{"rr1": [1.0, 1.5, 2.0]}'
```n
### الإشارات وتيليجرام (P3)

```bash
cd backend
uv run python -m app.signals.worker        # محرك الإشارات: يستمع لإغلاق الشموع → إشارات + نتائج ورقية + صحة الاستراتيجيات
uv run python -m app.notifications.bot     # بوت تيليجرام (يحتاج TELEGRAM_BOT_TOKEN، وبدونه يبقى خاملاً)
# بلا وسيط: إعادة تشغيل يوم مخزَّن كأنه لحظي (×600 = ساعة كل 6 ثوانٍ)
uv run python -m app.data.live replay --from 2026-09-15 --to 2026-09-16 --speed 600
```

زر الطوارئ: `POST /api/v1/kill-switch` بالجسم `{"active": true}`، أو `/stop` في تيليجرام. الإعدادات: `GET/PUT /api/v1/engine/settings` و `/api/v1/strategy-configs`. سجل التدقيق: `GET /api/v1/audit`. لربط تيليجرام: `POST /api/v1/telegram/link`، ثم أرسل الأمر الناتج `/start <token>` للبوت خلال 10 دقائق.

في Docker تعمل الخدمتان `engine` و `telegram` تلقائياً.

أو عبر الـ API: `POST /api/v1/backtests` (ينفّذه Celery) ثم `GET /api/v1/backtests/{id}`.

التفاصيل والقرارات في [docs/adr/002-data-sources.md](docs/adr/002-data-sources.md). مزامنة FRED والتقويم والأخبار ومراقب البيانات تعمل تلقائياً عبر Celery beat.

## الأوامر

| الأمر | الوظيفة |
|---|---|
| `make test` | اختبارات الخلفية والواجهة |
| `npm run test:e2e` | اختبارات المتصفح (Playwright): عربي/إنجليزي، فاتح/داكن، جوال/سطح مكتب |
| `make lint` | ruff + mypy + eslint + stylelint + prettier |
| `make fmt` | تنسيق تلقائي |
| `make migrate` | تطبيق ترحيلات قاعدة البيانات |
| `make shell-db` | psql داخل حاوية قاعدة البيانات |

اختبارات التكامل مع PostgreSQL و Redis حقيقيين: `INTEGRATION=1 uv run pytest` (تعمل تلقائياً في CI).

## قواعد الكود

- **CSS:** خصائص منطقية فقط (`margin-inline-start` لا `margin-left`) — Stylelint يفرضها لضمان RTL.
- **JS:** ممنوع `innerHTML` مع بيانات خارجية، ممنوع السكربتات inline (CSP صارم) — ESLint يفرضها.
- **المال:** `Decimal` / `numeric` دائماً، لا `float`.
- **كل قرار مالي** يُسجَّل في `audit_log` عبر `app.core.audit.audit()`.

## الحالة

| المرحلة | الحالة |
|---|---|
| P0 التأسيس | ✅ منجزة (عدا P0-T00: [اختيار الوسيط](docs/adr/001-broker.md)) |
| P4-A أساس الواجهة | ✅ منجزة (على بيانات وهمية) |
| P1 البيانات | ✅ منجزة عدا التدفق اللحظي (P1-T05) وجزء الوسيط من P1-T02 — [ADR 002](docs/adr/002-data-sources.md) |
| P2 التحليل + الباك تست | ✅ منجزة — [تقرير القرار](docs/reports/backtest-phase2.md): كسر لندن نجح بشكل حدّي (PF 1.39 خارج العينة) |
| P4-T18 صفحة الاختبار الخلفي | ✅ منجزة |
| P4 الواجهة كاملة | ✅ منجزة: المصادقة (Argon2id، JWT في كوكيز httpOnly، CSRF، التحقق بخطوتين، حد المحاولات)، كل الصفحات، إمكانية الوصول (axe)، اختبارات E2E على Chromium و WebKit. Lighthouse لم يُقس بعد |
| سكالبينغ AI (اختبار أمامي) | ⏳ إعدادات M5 تُعرض على نموذج ذكاء اصطناعي يقرر الدخول والمستويات ضمن حواجز (وقف دائماً، هدف أول صغير). لا اختبار خلفي صادق لها، فتُعتمد للتنفيذ الآلي فقط بسجل حي: 100 إشارة بـ PF ≥ 1.3 (docs/research/ai-scalper.md). يعمل مع أي مزوّد: Anthropic أو أي خادم متوافق مع OpenAI (Groq/OpenRouter/Gemini/Ollama) |
| P6 الذكاء الاصطناعي | ✅ منجزة كوداً: تكلفة وسقف شهري، مشاعر الأخبار، شرح عربي للإشارات، تقرير يومي 07:00 (يعمل بدون مفتاح عبر القوالب). Macro و ML اختُبرا ولم يُعتمدا (docs/reports/macro-score.md و ml-study.md). يحتاج `ANTHROPIC_API_KEY` للأجزاء الذكية |
| P5 التنفيذ على Demo | ✅ منجزة كوداً: عامل تنفيذ MT5، فحوص قبل الأمر، منع التكرار، إغلاق جزئي عند الهدف 1، مطابقة بعد إعادة التشغيل، زر تنفيذ في الويب وتيليجرام، تقرير الفوضى. تنتظر كلمة المرور الرئيسية لحساب Demo ثم 30 يوماً / 100 صفقة مراقبة |
| P3 الإشارات والمخاطر | ✅ منجزة كوداً: محرك الإشارات، المخاطر، زر الطوارئ، تيليجرام، WS. بوابة "أسبوع حقيقي" تنتظر الوسيط. S/R و RSI divergence [بلا ميزة](docs/reports/backtest-phase2.md) فهما معطلتان |
