# النشر على سيرفر Linux بـ Docker

**ما يعمل على السيرفر:** الواجهة، الـ API، قاعدة البيانات، Redis، محرك الإشارات، Celery (الأخبار، التقويم، التقارير)، بوت تيليجرام.
**ما لا يعمل عليه:** أسعار MT5 اللحظية وعامل التنفيذ، لأن MetaTrader 5 يعمل على Windows فقط. بدون مصدر أسعار لحظي لا تصل شموع جديدة، فلا تظهر إشارات جديدة. الحل في الخطوة 9.

---

## 1. رفع الكود إلى GitHub (من جهازك)
```bash
git push -u origin feature/ai-gate-guide-mcp
```
بعد مراجعة CI، ادمج إلى `main` إذا أردت أن يسحب السيرفر من `main`.

## 2. تجهيز السيرفر (مرة واحدة)
```bash
curl -fsSL https://get.docker.com | sh          # Docker + compose plugin
sudo usermod -aG docker $USER && newgrp docker
sudo ufw allow 22 && sudo ufw allow 80 && sudo ufw allow 443 && sudo ufw enable
```
> Docker يتجاوز ufw للمنافذ التي ينشرها، لذلك يُربط المنفذ 8080 بـ `127.0.0.1` في الخطوة 4.

## 3. جلب الكود
المستودع خاص؟ أنشئ على GitHub *Deploy key* للقراءة فقط، أو Personal Access Token.
```bash
git clone https://github.com/mhmdameen57/-GOLD.git gold && cd gold
git checkout feature/ai-gate-guide-mcp            # أو main بعد الدمج
```

## 4. ملف `.env`
```bash
cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # → SECRET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(24))"   # → كلمة مرور قاعدة البيانات
nano .env
```
| المتغير | القيمة |
|---|---|
| `APP_ENV` | `production` (يرفض التشغيل بلا `SECRET_KEY` قوي) |
| `SECRET_KEY` | الناتج الأول |
| `POSTGRES_PASSWORD` | الناتج الثاني، **ونفسه** داخل `DATABASE_URL` |
| `HTTP_PORT` | `127.0.0.1:8080` (لا يُفتح للإنترنت مباشرة، و HTTPS أمامه) |
| `COOKIE_SECURE` | `true` (يتطلب HTTPS، الخطوة 6) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_ADMIN_CHAT_IDS` | اختياري |
| `ANTHROPIC_API_KEY` أو `AI_BASE_URL` + `AI_API_KEY` | اختياري (بدونه قوالب ثابتة، ولا سكالبينغ AI) |
| `FRED_API_KEY` | اختياري |

لا تضع على السيرفر `MT5_TRADING_PASSWORD`، فلا حاجة له هناك.

## 5. التشغيل
```bash
docker compose up -d --build
docker compose logs migrate          # يجب أن يطبّق الترحيلات حتى 0012 وينتهي بنجاح
docker compose ps                    # api و nginx: healthy
curl -s http://127.0.0.1:8080/api/v1/health
```

## 6. HTTPS (إلزامي: الكوكيز Secure)
تحتاج دومين يشير إلى IP السيرفر. أسهل طريق هو Caddy، الذي يجلب الشهادة تلقائياً:
```bash
sudo apt install -y caddy
echo 'gold.example.com {
    reverse_proxy 127.0.0.1:8080
}' | sudo tee /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

## 7. حساب المدير (فوراً)
التسجيل العام مغلق (`REGISTRATION_ENABLED=false`)، ولا يصبح أي حساب مسجَّل مديراً. أنشئ حسابك من الخادم **مباشرة بعد الخطوة 6**:
```bash
docker compose run --rm api python -m app.users create-admin you@example.com
```
يطلب كلمة المرور مرتين دون أن تظهر. الأمر نفسه يرقّي حساباً موجوداً إلى مدير. ثم ادخل من `/login.html` وفعّل التحقق بخطوتين من الإعدادات.

## 8. البيانات التاريخية (مرة واحدة، 2–3 ساعات)
```bash
docker compose run -d --name import worker python -m app.data.importer dukascopy --from 2021-09-01
docker logs -f import
docker compose run --rm worker python -m app.ai.memory seed      # ذاكرة الإعدادات (اختياري)
```

## 9. الأسعار اللحظية والتنفيذ من جهاز Windows
تبقى طرفية MT5 على جهازك، وتكتب في قاعدة السيرفر و Redis عبر نفق SSH، فلا تُفتح منافذهما للإنترنت. هذا يتطلب نشر `db` و `redis` على `127.0.0.1` في السيرفر (تعديل صغير على `docker-compose.yml`)، ثم:
```powershell
ssh -N -L 5432:127.0.0.1:5432 -L 6379:127.0.0.1:6379 user@server
# في backend\.env على جهازك: DATABASE_URL و REDIS_URL إلى localhost، بكلمة مرور السيرفر
uv run --extra mt5 python -m app.data.live mt5
uv run --extra mt5 python -m app.execution.worker      # اختياري: التنفيذ على Demo
```
إذا انقطع النفق تتوقف الأسعار، وتعرض `/status.html` أن البيانات قديمة. البديل الأبسط: سيرفر Windows (VPS) يشغّل كل شيء بـ `start.bat`.

## 10. التحديث لاحقاً
```bash
cd gold && git pull
docker compose exec db pg_dump -U gold gold | gzip > backup-$(date +%F).sql.gz   # نسخة قبل الترحيلات
docker compose up -d --build
```

## فحص سريع بعد كل نشر
- `https://gold.example.com/status.html`: كل الخدمات خضراء (البيانات «قديمة» متوقعة بلا الخطوة 9).
- `docker compose logs --tail 50 engine telegram worker` بلا أخطاء.
