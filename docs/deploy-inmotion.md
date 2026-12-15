# النشر على سيرفر InMotion (ded7207) — gold.nowtzkara.com

**السيرفر (فُحص 2026-11-18):** AlmaLinux 8.10، cPanel 138، 16 نواة، 125 GB ذاكرة، 1.5 TB فارغة، KernelCare مفعّل، الساعة دقيقة (chrony).
**ما يُستخدم:** podman 4.9.4 (موجود ويعمل `naqla-osrm`) + `docker-compose` كملف تنفيذي فوقه. **لا يُثبَّت Docker.**
**الدومين:** `gold.nowtzkara.com` تحت حساب cPanel `nowtzkara`. Apache يوجّهه إلى المنصة على `127.0.0.1:8080`، وتبقى شهادة AutoSSL.
**قيود السيرفر:** Dukascopy محجوب من السيرفر، فالبيانات التاريخية تُرفع كملف (الخطوة 7). CSF يمسح قواعد شبكة الحاويات عند إعادة تشغيله (الخطوة 2).

كل الأوامر في **WHM ← Terminal** (root).

---

## 0. من جهازك (قبل كل شيء)
```bash
git push -u origin feature/ai-gate-guide-mcp
```

## 1. أداة compose فوق podman (مرة واحدة)
```bash
curl -fsSL -o /usr/local/bin/docker-compose \
  https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-x86_64
chmod +x /usr/local/bin/docker-compose
systemctl enable --now podman.socket
podman compose version          # يجب أن يطبع: Docker Compose version v2.29.7
```

## 2. CSF: إعادة شبكة الحاويات بعد كل `csf -r` (مرة واحدة)
```bash
cat > /etc/csf/csfpost.sh <<'EOF'
#!/bin/sh
/usr/bin/podman network reload --all >/dev/null 2>&1 || true
EOF
chmod 700 /etc/csf/csfpost.sh
```

## 3. جلب الكود
المستودع خاص؟ عند السؤال: اسم المستخدم = حسابك على GitHub، وكلمة المرور = **Personal Access Token** (Fine-grained، قراءة فقط لهذا المستودع).
```bash
git clone https://github.com/mhmdameen57/-GOLD.git /opt/gold
cd /opt/gold && git checkout feature/ai-gate-guide-mcp
```

## 4. ملف `.env`
```bash
cd /opt/gold && cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # → SECRET_KEY
python3 -c "import secrets; print(secrets.token_urlsafe(24))"   # → كلمة مرور قاعدة البيانات
nano .env
```
| المتغير | القيمة |
|---|---|
| `APP_ENV` | `production` |
| `SECRET_KEY` | الناتج الأول |
| `POSTGRES_PASSWORD` | الناتج الثاني، **ونفسه** في `DATABASE_URL=postgresql+asyncpg://gold:<هنا>@db:5432/gold` |
| `HTTP_PORT` | `127.0.0.1:8080` (لا يُفتح للإنترنت؛ Apache أمامه) |
| `COOKIE_SECURE` | `true` |
| `TELEGRAM_*` | اختياري (تيليجرام يصل من السيرفر ✅) |
| `ANTHROPIC_API_KEY` أو `AI_BASE_URL`+`AI_API_KEY` | اختياري (Anthropic و Gemini يصلان ✅) |

## 5. التشغيل
```bash
cd /opt/gold
podman compose up -d --build          # أول مرة: 5–10 دقائق (تحميل الصور والبناء)
podman compose logs migrate | tail     # آخرها: ترحيل حتى 0012 بلا أخطاء
podman compose ps                      # api و nginx: healthy
curl -s http://127.0.0.1:8080/api/v1/health
```
**فحص اتصال الحاويات بالخارج** (CSF قد يحجبه):
```bash
podman compose exec api python -c "import urllib.request as u; print(u.urlopen('https://api.telegram.org', timeout=10).status)"
```
إذا فشل: في `/etc/csf/csf.conf` ضع `DOCKER = "1"` و`DOCKER_DEVICE` = اسم جسر الشبكة من
`podman network inspect gold-platform_default --format '{{.NetworkInterface}}'`، ثم `csf -r`.

**تشغيل تلقائي بعد إعادة تشغيل السيرفر:**
```bash
cat > /etc/systemd/system/gold-platform.service <<'EOF'
[Unit]
Description=Gold platform (podman compose)
Requires=podman.socket
After=network-online.target podman.socket

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/gold
ExecStart=/usr/bin/podman compose up -d
ExecStop=/usr/bin/podman compose stop
TimeoutStartSec=900

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload && systemctl enable gold-platform.service
```

## 6. ربط الدومين (Apache، مع إبقاء شهادة AutoSSL)
```bash
dnf install -y ea-apache24-mod_proxy ea-apache24-mod_proxy_http ea-apache24-mod_proxy_wstunnel ea-apache24-mod_headers

mkdir -p /etc/apache2/conf.d/userdata/ssl/2_4/nowtzkara/gold.nowtzkara.com
cat > /etc/apache2/conf.d/userdata/ssl/2_4/nowtzkara/gold.nowtzkara.com/gold-proxy.conf <<'EOF'
ProxyPreserveHost On
ProxyPass /.well-known/ !
ProxyPass /ws ws://127.0.0.1:8080/ws
ProxyPassReverse /ws ws://127.0.0.1:8080/ws
ProxyPass / http://127.0.0.1:8080/ upgrade=websocket
ProxyPassReverse / http://127.0.0.1:8080/
RequestHeader set X-Forwarded-Proto "https"
EOF

mkdir -p /etc/apache2/conf.d/userdata/std/2_4/nowtzkara/gold.nowtzkara.com
cat > /etc/apache2/conf.d/userdata/std/2_4/nowtzkara/gold.nowtzkara.com/gold-https.conf <<'EOF'
RewriteEngine On
RewriteCond %{REQUEST_URI} !^/\.well-known/
RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [R=301,L]
EOF

/usr/local/cpanel/scripts/rebuildhttpdconf && /usr/local/cpanel/scripts/restartsrv_httpd
```

**WebSocket خلف NGINX الخاص بـ cPanel:** يقف NGINX الخاص بـ cPanel على المنفذين 80 و443 أمام Apache، وApache يُسقط ترقية WebSocket. لذلك يمرّر NGINX هذين المسارين مباشرة إلى المنصة على `127.0.0.1:8080`:
- `/ws`: البث الحي للمنصة.
- `/mt5-terminal/`: سطح مكتب الطرفية الذي يفتحه المدير من لوحة الإدارة.

بدون الثاني يظهر سطح المكتب بعلامة منع ولا يتصل. وخيار `upgrade=websocket` في Apache أعلاه احتياطي فقط.
```bash
d=/etc/nginx/conf.d/users/nowtzkara/gold.nowtzkara.com
mkdir -p "$d"
cat > "$d/gold-ws.conf" <<'EOF'
# Gold platform: WebSocket straight to the platform (Apache behind this NGINX drops Upgrade).
location = /ws {
    proxy_pass http://127.0.0.1:8080/ws;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_read_timeout 3600s;
    proxy_buffering off;
}
EOF
cat > "$d/gold-terminal.conf" <<'EOF'
# Gold platform: the MT5 terminal's web desktop (admins only, checked by the platform's nginx),
# straight to the platform like /ws: Apache behind this NGINX drops the WebSocket Upgrade.
location /mt5-terminal/ {
    proxy_pass http://127.0.0.1:8080;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $http_connection;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;
}
EOF
nginx -t && systemctl reload nginx
```
**فحص كاش NGINX (مهم للأمان):** cPanel يضع NGINX بكاش أمام Apache. إذا خزّن ردود الـ API فقد يرى مستخدم بيانات غيره.
```bash
curl -sI https://gold.nowtzkara.com/api/v1/health | grep -i -E "x-cache|cache-control"
curl -sI https://gold.nowtzkara.com/api/v1/health | grep -i x-cache
```
إذا ظهر `X-Cache-Status: HIT` في الطلب الثاني: **WHM ← NGINX Manager ← عطّل الكاش لحساب `nowtzkara`**.

## 7. حساب المدير (فوراً)
التسجيل العام مغلق (`REGISTRATION_ENABLED=false`)، ولا يصبح أي حساب مسجَّل مديراً. أنشئ حسابك من الخادم **مباشرة بعد الخطوة 6**:
```bash
podman compose run --rm api python -m app.users create-admin you@example.com
```
يطلب كلمة المرور مرتين دون أن تظهر. الأمر نفسه يرقّي حساباً موجوداً إلى مدير. ثم ادخل من `/login.html` وفعّل التحقق بخطوتين من الإعدادات.

## 8. البيانات التاريخية (من ملف، لأن Dukascopy محجوب من السيرفر)
على جهازك: `backend\.data\export\xauusd-history.zip` (27 MB): M1 من 2021-09 إلى 2026-10-08، و H1 من 2007.
1. cPanel حساب `nowtzkara` ← File Manager ← ارفع الملف إلى المجلد الرئيسي ← Extract.
2. في WHM Terminal:
```bash
mkdir -p /opt/gold-import && mv /home/nowtzkara/XAUUSD_*.csv /opt/gold-import/
cd /opt/gold
podman compose run --rm -v /opt/gold-import:/import:ro worker \
  python -m app.data.importer csv --file /import/XAUUSD_H1_2007_2021.csv --tf H1
podman compose run --rm -v /opt/gold-import:/import:ro worker \
  python -m app.data.importer csv --file /import/XAUUSD_M1_2021_2026.csv --tf M1
podman compose run --rm worker python -m app.ai.memory seed      # ذاكرة الإعدادات (اختياري، طويل)
rm -rf /opt/gold-import /home/nowtzkara/xauusd-history.zip
```
الفجوة من 2026-10-08 إلى اليوم تُملأ تلقائياً عند تشغيل مصدر MT5 اللحظي (الخطوة 9).

## 9. الأسعار اللحظية: MT5 على السيرفر نفسه (الحاوية mt5)
MT5 يعمل تحت Wine في الحاوية `mt5` (مجلد `mt5/`)، وتقرأ خدمة `live` الأسعار منه عبر جسر RPyC (`app.mt5_bridge`). لا حاجة لجهاز Windows.

**ما جُرّب على هذا السيرفر (2026-11-19..23) وصار في الصورة:**
| المشكلة | الحل |
|---|---|
| `A debugger has been found running in your system` | Wine 11.10. الإصدارات 10.x و 11.0 تسببها، و 11.11 حزمها ناقصة لـ bookworm |
| `No IPC connection` | Python 64-bit داخل Wine. النسخة 32-bit لا تصل إلى `terminal64.exe` |
| `SyntaxError` في الجسر | `mt5linux 0.1.9` و `rpyc 5.0.1` في الجهتين |
| nginx الحاوية يدور على `[::]:3000` | `DISABLE_IPV6=true` |
| نوافذ LiveUpdate ومعالج الحساب | `dismiss_dialogs.py` يجيبها كل دقيقة |

**الأمان:** الجسر على 8001 بلا كلمة مرور، فلا يُنشر أي منفذ للحاوية، ولا يصل إليها إلا شبكة المنصة. الحساب **Demo**. للأسعار تكفي كلمة مرور المستثمر (قراءة فقط).

**في `.env`:**
```
COMPOSE_PROFILES=mt5
MT5_LOGIN=<رقم حساب Demo>
MT5_SERVER=MetaQuotes-Demo
MT5_SYMBOL=XAUUSD
MT5_WEB_PASSWORD=<من /root/mt5-webui.txt>
MT5_BRIDGE_TOKEN=<python3 -c "import secrets; print(secrets.token_urlsafe(32))">
```
`MT5_BRIDGE_TOKEN` إلزامي: سر الجسر بين الحاوية `mt5` وخدمتي `live` و`execution`. بدونه لا يبدأ الجسر، ولا تصل الأسعار.
`MT5_PASSWORD` اختياري: بدونه تتصل خدمة الأسعار بالحساب المسجّل في الطرفية. معه (كلمة مرور المستثمر) تسجّل الدخول بنفسها بعد كل انقطاع.

**التشغيل:** `podman compose up -d --build`. أول بناء لصورة `mt5` يأخذ نحو 10 دقائق. التحقق:
```bash
podman compose logs --tail 20 live      # mt5_connected ثم backfill
podman compose logs --tail 20 mt5 | grep '\[mt5\]'
```

**الصحة والإعادة التلقائية:** `start.sh` داخل الحاوية يعيد تشغيل الطرفية أو الجسر إذا توقف أحدهما. وفحص الصحة (`mt5/healthcheck.py`) يتأكد أن الجسر يجيب وأن الطرفية متصلة بالوسيط:
```bash
podman compose ps mt5                                                  # (healthy)
podman compose exec mt5 python3 /Metatrader/healthcheck.py; echo $?   # 0 = سليم
```

**التنفيذ على Demo (بقرار):** `MT5_TRADING_PASSWORD` = كلمة المرور الرئيسية، و`COMPOSE_PROFILES=mt5,execution` لتشغيل خدمة `execution` بالجسر نفسه. حينها احذف `MT5_PASSWORD` من `.env`، لأن الطرفية واحدة، وتسجيل الدخول بكلمة المستثمر من خدمة الأسعار يسحب صلاحية التداول من عامل التنفيذ. الخدمة ترفض الإقلاع بلا `SECRET_KEY` قوي.

## 10. التحديث لاحقاً (بالسكربتات)

ثلاثة سكربتات في `scripts/server/`:

- **`check.sh` (قراءة فقط):** يعرض:
  - إصدار الكود، وكم هو متأخر عن GitHub.
  - الحاويات والصحة.
  - الترحيل المطبّق مقابل آخر ترحيل في الكود.
  - إعدادات `.env` بالأسماء فقط، دون القيم.
  - المساحة، وأخطاء آخر ساعة، والنسخ الاحتياطية.
- **`deploy.sh <الفرع>`:** خطوات النشر:
  1. **الفحص قبل أي تغيير:** الكود نظيف، و`SECRET_KEY` قوي، و`MT5_BRIDGE_TOKEN` موجود مع حاوية mt5، والمساحة كافية.
  2. **العرض والتأكيد:** يعرض ما سيتغير (الـ commits والترحيلات الجديدة) ويطلب التأكيد.
  3. **النسخ الاحتياطي:** نسخة من قاعدة البيانات في `/root/gold-backups`، ويحتفظ بآخر 10.
  4. **البناء:** يبني الصور والإصدار القديم ما زال يعمل.
  5. **التبديل:** ينتقل إلى الإصدار الجديد.
  6. **فحص الصحة:** حتى 3 دقائق. إذا فشل يعود تلقائياً إلى الكود السابق.
- **`rollback.sh`:** العودة يدوياً إلى الكود الذي سبق آخر نشر.

**أول مرة** (السكربتات غير موجودة بعد في الكود الحالي على السيرفر):
```bash
cd /opt/gold && git fetch origin
mkdir -p /root/gold-scripts
for f in check deploy rollback; do
  git show origin/feat/agents-committee:scripts/server/$f.sh > /root/gold-scripts/$f.sh
done
bash /root/gold-scripts/check.sh                              # افحص أولاً وأرسل الناتج
bash /root/gold-scripts/deploy.sh feat/agents-committee       # ثم انشر
```

**بعد ذلك** تكون السكربتات داخل الكود:
```bash
cd /opt/gold
bash scripts/server/check.sh
bash scripts/server/deploy.sh main      # أو الفرع المطلوب
```

**استرجاع نسخة احتياطية** (نادراً؛ الرجوع بالكود يكفي عادة لأن الترحيلات تضيف جداول فقط). TimescaleDB يحتاج تهيئة قبل الاسترجاع وبعده، ولذلك يظهر تحذير `circular foreign-key constraints` عند أخذ النسخة، وهو طبيعي:
```bash
cd /opt/gold
podman compose stop api engine worker scheduler telegram nginx
podman compose exec -T db psql -U gold -d postgres -c "DROP DATABASE gold" -c "CREATE DATABASE gold"
podman compose exec -T db psql -U gold -d gold -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
gunzip -c /root/gold-backups/<الملف>.sql.gz | podman compose exec -T db psql -U gold -d gold
podman compose exec -T db psql -U gold -d gold -c "SELECT timescaledb_post_restore()"
podman compose up -d
```

## فحص بعد كل نشر
- `https://gold.nowtzkara.com/status.html`: الخدمات خضراء. «البيانات قديمة» متوقعة بلا الخطوة 9.
- `podman compose logs --tail 50 api engine worker telegram`: بلا أخطاء.
- `naqla-osrm` ما زال يعمل: `podman ps`.
