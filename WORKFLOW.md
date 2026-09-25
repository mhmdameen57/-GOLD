# سير العمل (Workflow) — منصة تحليل الذهب وتوليد الصفقات (XAU/USD)

> الإصدار 0.1 — 2026-09-24 — مبني على [GOLD_TRADING_PLATFORM.md](GOLD_TRADING_PLATFORM.md)
> المخططات مكتوبة بصيغة Mermaid (تُعرض في GitHub وVS Code مع إضافة Markdown Preview Mermaid).

---

## 1. نظرة عامة على التدفق الرئيسي

من وصول البيانات إلى إغلاق الصفقة وتقييمها:

```mermaid
flowchart LR
    A[مصادر البيانات<br/>Broker / FRED / News / COT] --> B[جمع البيانات<br/>Ingestion Workers]
    B --> C[(TimescaleDB)]
    B --> R[(Redis pub/sub)]
    R --> D[محرك التحليل<br/>فني + أساسي + AI]
    C --> D
    D --> E[محرك الإشارات<br/>تصويت الاستراتيجيات]
    E --> F{مدير المخاطر}
    F -- مرفوضة --> X[تسجيل السبب<br/>Audit Log]
    F -- مقبولة --> G[إصدار الإشارة]
    G --> H[الإشعارات<br/>Telegram / Email / Push]
    G --> I[لوحة التحكم]
    G --> J{وضع التنفيذ}
    J -- إشارات فقط --> K[المستخدم ينفذ يدوياً]
    J -- نصف آلي --> L[تأكيد المستخدم] --> M[خدمة التنفيذ]
    J -- آلي بالكامل --> M
    M --> N[الوسيط MT5 / OANDA]
    N --> O[متابعة الصفقة<br/>BE / Trailing]
    O --> P[إغلاق + تسجيل النتيجة]
    P --> Q[إحصائيات الأداء]
```

---

## 2. سير عمل جمع البيانات

```mermaid
flowchart TD
    S[مجدول المهام<br/>Celery / APScheduler] --> P1[جلب الشموع لكل إطار زمني]
    S --> P2[جلب البيانات الكلية FRED<br/>DXY، العوائد الحقيقية]
    S --> P3[جلب التقويم الاقتصادي]
    S --> P4[جلب عناوين الأخبار]
    P1 --> V{البيانات سليمة؟<br/>لا فجوات / لا تكرار}
    V -- لا --> RT[إعادة المحاولة<br/>+ تنبيه عند التكرار]
    V -- نعم --> DB[(حفظ في candles)]
    DB --> EV[نشر حدث candle_closed<br/>على Redis]
    P4 --> AI[تصنيف المشاعر<br/>Claude Haiku] --> DBN[(news)]
    P2 --> DBM[(macro)]
    P3 --> DBE[(economic_events)]
```

**القواعد:**
- الشموع تُحفظ فقط بعد إغلاقها (لا تحليل على شمعة مفتوحة).
- انقطاع مصدر الأسعار أكثر من دقيقتين → تنبيه للمشرف وإيقاف توليد الإشارات مؤقتاً.

---

## 3. سير عمل التحليل وتوليد الإشارة

يُطلق عند كل حدث `candle_closed`:

```mermaid
flowchart TD
    E[حدث candle_closed] --> I[حساب المؤشرات<br/>EMA, RSI, MACD, ATR, BB]
    I --> MT[تحليل متعدد الأطر<br/>اتجاه D1/H4 + دخول H1/M15]
    MT --> ST[تشغيل الاستراتيجيات المفعّلة]
    ST --> S1[Trend Pullback]
    ST --> S2[London Breakout]
    ST --> S3[S/R Bounce]
    ST --> S4[RSI Divergence]
    S1 & S2 & S3 & S4 --> VO[دمج الأصوات بالأوزان]
    VO --> FU[تطبيق درجة البيئة الكلية<br/>Macro Score]
    FU --> C{الثقة ≥ الحد الأدنى؟}
    C -- لا --> DROP[تجاهل + تسجيل]
    C -- نعم --> NF{خبر عالي التأثير<br/>خلال ±30 دقيقة؟}
    NF -- نعم --> DROP
    NF -- لا --> SP{السبريد طبيعي؟}
    SP -- لا --> DROP
    SP -- نعم --> RM[إلى مدير المخاطر]
```

---

## 4. سير عمل إدارة المخاطر

```mermaid
flowchart TD
    IN[إشارة مرشحة] --> K{Kill switch مفعّل؟}
    K -- نعم --> REJ[رفض]
    K -- لا --> DL{تم بلوغ حد الخسارة<br/>اليومي 3% / الأسبوعي 6%؟}
    DL -- نعم --> REJ
    DL -- لا --> OP{عدد الصفقات المفتوحة<br/>أقل من الحد الأقصى؟}
    OP -- لا --> REJ
    OP -- نعم --> SL{وقف الخسارة موجود<br/>وR:R ≥ الحد الأدنى؟}
    SL -- لا --> REJ
    SL -- نعم --> LOT[حساب اللوت<br/>lot = balance×risk% / SL$×contract]
    LOT --> CAP{اللوت ضمن<br/>الحد الأقصى المسموح؟}
    CAP -- لا --> CLAMP[تقليص إلى الحد الأقصى]
    CAP -- نعم --> OK[إشارة معتمدة]
    CLAMP --> OK
    REJ --> LOG[(Audit Log مع السبب)]
    OK --> LOG
```

---

## 5. سير عمل التنفيذ ومتابعة الصفقة

```mermaid
sequenceDiagram
    autonumber
    participant SE as Signal Engine
    participant U as المستخدم
    participant EX as Execution Service
    participant BR as الوسيط
    participant DB as قاعدة البيانات
    participant N as الإشعارات

    SE->>N: إشارة جديدة (سعر، SL، TP، ثقة، شرح)
    alt وضع نصف آلي
        N->>U: إشعار + زر "تنفيذ"
        U->>EX: تأكيد التنفيذ
    else وضع آلي
        SE->>EX: تنفيذ مباشر
    end
    EX->>EX: التحقق من صلاحية الإشارة (valid_until) والسعر الحالي
    EX->>BR: أمر (نوع، لوت، SL، TP) — الوقف والهدف مع الأمر نفسه
    BR-->>EX: broker_order_id / رفض
    EX->>DB: حفظ trade
    EX->>N: تأكيد الفتح أو سبب الرفض
    loop كل تحديث سعري
        EX->>BR: مراقبة الصفقة
        opt وصول TP1
            EX->>BR: إغلاق جزئي + نقل الوقف لنقطة الدخول
        end
        opt Trailing مفعّل
            EX->>BR: تحديث الوقف المتحرك
        end
    end
    BR-->>EX: إغلاق (TP / SL / يدوي)
    EX->>DB: تحديث pnl وclosed_at
    EX->>N: نتيجة الصفقة
```

---

## 6. دورة حياة الإشارة (State Machine)

```mermaid
stateDiagram-v2
    [*] --> Candidate: توليد
    Candidate --> Rejected: رفض المخاطر / الفلاتر
    Candidate --> Active: اعتماد
    Active --> Expired: انتهاء valid_until دون تنفيذ
    Active --> Cancelled: إلغاء من المستخدم
    Active --> Executed: تنفيذ
    Executed --> Open: تأكيد الوسيط
    Executed --> Failed: رفض الوسيط
    Open --> PartiallyClosed: TP1
    PartiallyClosed --> Closed: TP2 / BE / Trailing
    Open --> Closed: SL / TP / إغلاق يدوي / Kill switch
    Closed --> [*]
    Rejected --> [*]
    Expired --> [*]
    Cancelled --> [*]
    Failed --> [*]
```

---

## 7. سير عمل الاختبار الخلفي والانتقال للحساب الحقيقي

```mermaid
flowchart TD
    A[اختيار استراتيجية + معاملات] --> B[تحميل 5 سنوات بيانات]
    B --> C[تشغيل الباك تست<br/>مع السبريد والعمولة والانزلاق]
    C --> D[Walk-forward<br/>داخل/خارج العينة]
    D --> E{PF > 1.3 داخل وخارج العينة<br/>و Max DD < 15%؟}
    E -- لا --> F[تعديل / استبعاد الاستراتيجية] --> A
    E -- نعم --> G[تفعيل على Demo]
    G --> H[مراقبة ≥ 100 صفقة]
    H --> I{النتائج قريبة من الباك تست؟}
    I -- لا --> F
    I -- نعم --> J[السماح بالوضع الآلي]
    J --> K{قرار المستخدم}
    K -- حساب حقيقي --> L[تفعيل Live بمخاطرة مخفضة]
    K -- البقاء على Demo --> G
```

---

## 8. سير عمل الطوارئ

```mermaid
flowchart TD
    T1[انقطاع اتصال الوسيط] --> A1[إعادة اتصال تلقائية<br/>Backoff أسي]
    A1 --> Q1{نجحت خلال 60 ثانية؟}
    Q1 -- لا --> AL[تنبيه عاجل للمستخدم<br/>+ إيقاف الإشارات الآلية]
    Q1 -- نعم --> SY[مزامنة الصفقات المفتوحة مع الوسيط]
    T2[ضغط زر Kill switch] --> K1[إيقاف كل التنفيذ الآلي]
    K1 --> K2{إغلاق الصفقات المفتوحة؟}
    K2 -- نعم --> K3[إغلاق الكل بسعر السوق]
    K2 -- لا --> K4[إبقاؤها مع SL/TP عند الوسيط]
    T3[بلوغ حد الخسارة اليومي] --> D1[إيقاف فتح صفقات حتى اليوم التالي] --> AL
```

---

## 9. سير عمل التطوير (مراحل المشروع)

```mermaid
gantt
    title خطة التنفيذ
    dateFormat YYYY-MM-DD
    section التأسيس
    المرحلة 0 - هيكل المشروع والبيانات   :p0, 2026-10-01, 7d
    section التحليل
    المرحلة 1 - المؤشرات والباك تست     :p1, after p0, 21d
    section الإشارات
    المرحلة 2 - Signal Engine والمخاطر وتيليجرام :p2, after p1, 14d
    section الواجهة
    المرحلة 3 - لوحة التحكم              :p3, after p2, 21d
    section التنفيذ
    المرحلة 4 - الربط بالوسيط Demo       :p4, after p3, 14d
    مراقبة Demo                          :p4b, after p4, 30d
    section الذكاء الاصطناعي
    المرحلة 5 - الأخبار والمشاعر وML     :p5, after p3, 21d
```

**بوابات الانتقال بين المراحل:**

| من → إلى | الشرط |
|---|---|
| 1 → 2 | استراتيجية واحدة على الأقل تحقق PF > 1.3 خارج العينة |
| 2 → 3 | إشارات تصل تيليجرام خلال أقل من 5 ثوانٍ من إغلاق الشمعة |
| 4 → 6 (Live) | 100 صفقة Demo + معايير القبول في SRS |
