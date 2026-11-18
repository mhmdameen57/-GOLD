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
ProxyPass / http://127.0.0.1:8080/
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
**فحص كاش NGINX (مهم للأمان):** cPanel يضع NGINX بكاش أمام Apache. إذا خزّن ردود الـ API فقد يرى مستخدم بيانات غيره.
```bash
curl -sI https://gold.nowtzkara.com/api/v1/health | grep -i -E "x-cache|cache-control"
curl -sI https://gold.nowtzkara.com/api/v1/health | grep -i x-cache
```
إذا ظهر `X-Cache-Status: HIT` في الطلب الثاني: **WHM ← NGINX Manager ← عطّل الكاش لحساب `nowtzkara`**.

## 7. أول حساب = المدير (فوراً)
افتح `https://gold.nowtzkara.com/register.html` وأنشئ حسابك **مباشرة بعد الخطوة 6**. أول حساب يصبح مدير المنصة. ثم فعّل التحقق بخطوتين من الإعدادات.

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

## 9. الأسعار اللحظية والتنفيذ (لاحقاً)
MT5 يعمل على Windows فقط. بدونه لا تصل شموع جديدة، فلا إشارات جديدة، لكن الواجهة والتحليل والتقارير تعمل. الطريق المقترح: شبكة خاصة مشفّرة (Tailscale أو WireGuard) بين جهازك والسيرفر، ونشر `db` و `redis` على عنوان تلك الشبكة فقط، ثم تشغيل `app.data.live mt5` و `app.execution.worker` على جهازك. خطوة منفصلة تُجهَّز عند الحاجة.

## 10. التحديث لاحقاً
```bash
cd /opt/gold
podman compose exec db pg_dump -U gold gold | gzip > /root/gold-backup-$(date +%F).sql.gz
git pull
podman compose up -d --build
```

## فحص بعد كل نشر
- `https://gold.nowtzkara.com/status.html`: الخدمات خضراء. «البيانات قديمة» متوقعة بلا الخطوة 9.
- `podman compose logs --tail 50 api engine worker telegram`: بلا أخطاء.
- `naqla-osrm` ما زال يعمل: `podman ps`.
