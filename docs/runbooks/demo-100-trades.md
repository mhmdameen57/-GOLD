# تجربة أول 100 صفقة على حساب الديمو

**الهدف:** تشغيل المنصة كاملة على حساب Demo (MetaQuotes-Demo): أسعار حية، وذكاء اصطناعي، ولجنة الوكلاء، وتنبيهات تيليجرام، وتنفيذ تلقائي. ثم جمع 100 صفقة مغلقة للحكم على النتائج. **لا مال حقيقي.** الحسابات الحقيقية مرفوضة في الكود (`EXECUTION_ALLOW_LIVE=false`).

**القاعدة في الكود (app.execution.modes):**
- في وضع «تلقائي» تُنفَّذ إشارات الاستراتيجيات «المؤهلة» فقط.
- على الديمو تتأهل استراتيجية لم تثبت بعد، **إن كانت مُعلَّمة لاختبار أمامي على الديمو**. حالياً `ai_scalper` وحدها معلَّمة بذلك.
- `ai_scalper` تحتاج مزوّد ذكاء اصطناعي، وبدونه لا تصدر إشارات.
- بعد 100 صفقة مغلقة يُحكم عليها بالسجل الحي: عامل ربح ≥ 1.3، وأقصى تراجع < 15%.

## كل الإعدادات بأداة واحدة

```bash
cd /opt/gold
bash scripts/server/setenv.sh KEY            # سر: يُطلب مخفياً
bash scripts/server/setenv.sh KEY value      # قيمة غير سرية
bash scripts/server/setenv.sh --unset KEY    # حذف
```
- الأداة تأخذ نسخة احتياطية من `.env` في `/root/env-backups` قبل كل تغيير.
- **شغّل أمراً سرياً واحداً في كل مرة، واكتب السر بيدك.** اللصق المتعدد يجعل السطر الملصوق التالي يُقرأ كأنه السر.

## 1. الذكاء الاصطناعي (إلزامي لـ ai_scalper)
مفتاح من Google AI Studio:
```bash
bash scripts/server/setenv.sh AI_PROVIDER openai
bash scripts/server/setenv.sh AI_BASE_URL https://generativelanguage.googleapis.com/v1beta/openai
bash scripts/server/setenv.sh AI_MODEL_FAST gemini-flash-lite-latest
bash scripts/server/setenv.sh AI_MODEL_SMART gemini-flash-latest
bash scripts/server/setenv.sh AI_API_KEY
```

## 2. لجنة الوكلاء (اختياري، وضع الظل)
خمسة مفاتيح منفصلة، أو مفتاح مشترك `AGENTS_API_KEY`:
```bash
bash scripts/server/setenv.sh AGENTS_MODE shadow
bash scripts/server/setenv.sh AGENT_REGIME_API_KEY
bash scripts/server/setenv.sh AGENT_NEWS_API_KEY
bash scripts/server/setenv.sh AGENT_SETUP_API_KEY
bash scripts/server/setenv.sh AGENT_RISK_API_KEY
bash scripts/server/setenv.sh AGENT_JUDGE_API_KEY
```

## 3. تيليجرام (اختياري)
- **رمز البوت:** من `@BotFather` (الأمر `/newbot`).
- **رقم محادثتك:** من `@userinfobot`.
```bash
bash scripts/server/setenv.sh TELEGRAM_BOT_TOKEN
bash scripts/server/setenv.sh TELEGRAM_BOT_USERNAME <اسم البوت بدون @>
bash scripts/server/setenv.sh TELEGRAM_ADMIN_CHAT_IDS '[<رقم محادثتك>]'
```
بعد التشغيل: الإعدادات ← الإشعارات ← «ربط تيليجرام».

## 4. FRED (اختياري)
مفتاح مجاني من `fred.stlouisfed.org`:
```bash
bash scripts/server/setenv.sh FRED_API_KEY
```

## 5. التنفيذ التلقائي على الديمو
- **كلمة المرور الرئيسية:** تُستخدم كلمة المرور الرئيسية للحساب (Password)، لا كلمة المستثمر.
- **حذف كلمة المستثمر:** يجب حذفها، لأن الطرفية واحدة، وتسجيل خدمة الأسعار الدخول بكلمة المستثمر يسحب صلاحية التداول من عامل التنفيذ.
```bash
bash scripts/server/setenv.sh MT5_TRADING_PASSWORD
bash scripts/server/setenv.sh --unset MT5_PASSWORD
bash scripts/server/setenv.sh COMPOSE_PROFILES mt5,execution
```

## 6. التشغيل
```bash
podman compose up -d
sleep 90
podman compose ps
podman compose logs --tail 20 execution live engine
```

## 7. من الواجهة (حساب المدير)
1. **الإعدادات ← التنفيذ:** الوضع «تلقائي». تأكد أن الحساب يظهر «Demo».
2. **الإعدادات ← التداول والمخاطر:** نسبة المخاطرة لكل صفقة (مثلاً 1%)، وحدود الخسارة اليومية والأسبوعية، وأقصى صفقات مفتوحة.
3. **الإعدادات ← الاستراتيجيات ← ai_scalper:**
   - تأكد أنها مفعّلة.
   - قائمة الأهلية يجب أن تُظهر «ديمو فقط».
   - فعّل «التنفيذ الآلي».

## 8. المتابعة حتى 100 صفقة
- **الصفقات ← سجل التنفيذ:** كل أمر، وأسباب أي فشل.
- **الأداء:** عامل الربح والتراجع.
- **الإدارة ← لجنة الوكلاء:** ميزة الاختيار، أي هل كانت الصفقات التي رفضتها اللجنة خاسرة فعلاً.
- **من السيرفر:**
  ```bash
  podman compose exec api python -m app.ai.reviews --strategy ai_scalper
  podman compose exec api python -m app.ai.agents.report
  ```

**الإيقاف الفوري:** زر «إيقاف الطوارئ» في الشريط العلوي. يوقف كل التنفيذ، ويمكنه إغلاق الصفقات المفتوحة.
