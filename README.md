# منصة المرصد القضائي والإعلامي (النسخة المحصّنة والمفصولة معمارياً)

منصة متكاملة للرصد الإخباري القضائي (الوطني المغربي والدولي)، مع ترجمة وتلخيص فوري عبر **Gemini AI**، بحث نصي فائق السرعة عبر **SQLite FTS5**، تصدير تقارير يومية (**PDF / Word**)، وتنبيهات **تلغرام** محمية بقائمة صلاحيات.

## أبرز التحسينات المنفّذة (المراحل 1 و2 و3)
1. **التحصين الأمني (المرحلة 1):**
   - إزالة جميع المفاتيح الثابتة ورمز المشرف من الكود المصدري وتحميلها حصراً عبر `st.secrets` أو متغيرات البيئة.
   - تجزئة رمز المشرف بخوارزمية `PBKDF2-HMAC-SHA256` مع مقارنة زمنية ثابتة وقفل مؤقت بعد 5 محاولات فاشلة.
   - حماية بوت تلغرام بقائمة بيضاء (`TELEGRAM_ALLOWED_CHAT_IDS`) لمنع الوصول غير المصرح به.
   - حماية `inspect_domain_recon` والروابط المخصصة ضد ثغرات **SSRF** وحظر العناوين الداخلية و`169.254.169.254`.
   - تعقيم جميع روابط `<a href>` و`<img src>` لمنع ثغرات `javascript:` XSS، واستخدام `defusedxml` لتأمين تحليل RSS/Sitemap، وتمرير مفتاح Gemini عبر الترويسة `x-goog-api-key`.
2. **إعادة الهيكلة وفصل المسؤوليات (المرحلة 2):**
   - تفكيك `app.py` (كان 11,874 سطراً) إلى حزم مستقلة: `config/`, `core/`, `scrapers/`, `services/`, `ui/`, `workers/`, `tests/`.
   - نظام تسجيل أخطاء منظم (`core/logging_config.py`) وترقية تكامل الذكاء الاصطناعي إلى `google-genai`.
3. **تحسين الأداء والموثوقية (المرحلة 3):**
   - تفعيل وضع **SQLite WAL** وفهرسة البحث النصي **FTS5** مع الترقيم على مستوى SQL.
   - تفعيل `@st.cache_data` وتوليد ملفات PDF/Word والنسخة الاحتياطية عند الطلب فقط (Lazy Generation).
   - فصل عامل الرصد السحابي في `workers/monitor_runner.py` وتحديث `.github/workflows/auto_monitor.yml` لتغطية توقيت المغرب صيفاً وشتاءً وفي رمضان.

## خطوات التفعيل الآمن (مهم جداً)
1. **دوّر (Revoke & Rotate) المفاتيح القديمة** (توكن بوت تلغرام ومفتاح Gemini API) فور النشر.
2. في **Streamlit Cloud** ← **App Settings** ← **Secrets**، انسخ محتوى `.streamlit/secrets.toml.example` وأدخل القيم الحقيقية الجديدة.
3. في **GitHub** ← **Settings** ← **Secrets and variables** ← **Actions**، أضف المتغيرات التالية:
   - `STREAMLIT_APP_URL`
   - `GEMINI_API_KEY`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `TELEGRAM_ALLOWED_CHAT_IDS`
   - `ADMIN_PIN`

## التشغيل المحلي والاختبارات
```bash
cp .env.example .env
pip install -r requirements.txt
python -m unittest discover -s tests -v
streamlit run app.py
```

## تتبع قنوات يوتيوب بشكل دقيق وفوري (الوضع الهجين)
1. **المسار الأساسي (كل 5 دقائق تلقائياً — جاهز للعمل مباشرة):**
   - سير العمل `.github/workflows/youtube_fast_watch.yml` يشغّل `workers/youtube_watcher.py` كل 5 دقائق لفحص خلاصات Atom RSS الرسمية لليوتيوب، ويحفظ الفيديوهات الجديدة في قاعدة البيانات ويرسل تنبيهاً فورياً إلى تلغرام.
   - أضف قنوات يوتيوب عبر قسم **«الرصد المخصص»** داخل المنصة أو عبر سرّ `YOUTUBE_TRACKED_CHANNELS` في GitHub Secrets (بصيغة `@handle` أو رابط القناة أو معرّف `UC...` مفصولة بفاصلة).
2. **المسار اللحظي الإضافي (اختياري — بالثانية عبر WebSub):**
   - انشر الملف `cloudflare_worker/youtube_websub_worker.js` على حساب Cloudflare Workers المجاني وأضف له أسرار `TELEGRAM_BOT_TOKEN` و`TELEGRAM_CHAT_ID` (واختيارياً `YOUTUBE_WEBSUB_SECRET`).
   - أضف رابط الـ Worker إلى سرّ `YOUTUBE_WEBSUB_CALLBACK_URL` في GitHub Secrets، وسيقوم `youtube_watcher.py` تلقائياً بتسجيل وتجديد اشتراك كل قناة كل 4 أيام.
