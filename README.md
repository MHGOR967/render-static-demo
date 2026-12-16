# VidLynxBot — صفحة الويب ومصنع البوتات

واجهة عربية متجاوبة مع بوت تيليجرام لصناعة بوتات فرعية من قالب Node.js محفوظ.

## ملفات القالب

من المحادثة الخاصة أرسل `/admin` واختر **رفع قالب**. ارفع الملفات بهذا الترتيب:

1. `server.js` — يقرأ `data.json` ويستخدم `process.env.TELEGRAM_BOT_TOKEN`.
2. `data.json` — يحتوي الحقول `token` و`id` و`host`. اجعل `token` مساويًا للنص `${TELEGRAM_BOT_TOKEN}` فقط، ولا تضع فيه توكنًا حقيقيًا.
3. `package.json` — يجب أن يحتوي `scripts.start`.

يتحقق المصنع من الملفات الثلاثة ويحفظها مشفّرة ضمن إعداداته. مجلد `bot-template/` يحتوي مثالًا جاهزًا للرفع. عند إنشاء بوت، يكتب المصنع معرّف المنشئ في `id`، ورابط خدمة Render في `host`، ويبقي `token` مرجعًا لمتغير البيئة فقط. يوضع التوكن الحقيقي في متغير Render السري `TELEGRAM_BOT_TOKEN` ولا يُرفع إلى GitHub. يحذف المصنع `README.md` الافتراضي الذي ينشئه GitHub، لتبقى الملفات الثلاثة فقط في مستودع البوت.

اسم خدمة Render يتضمن لاحقة عشوائية تشفيرية طويلة لتقليل احتمال تعارض الاسم. المستودعات الناتجة عامة.

## قالب تطبيق APK

من `/admin` اختر «رفع قالب APK». يجب أن يحتوي التطبيق على `assets/connection.json` وقيمة `host` فيه هي `urlwahm`. بعد نشر الخدمة يستبدل المصنع القيمة برابطها، ثم يوقّع التطبيق ويرسله لمنشئ البوت. الحد الأقصى لتنزيل القالب عبر Telegram Bot API هو 20 MB.

يتطلب التوقيع `APK_SIGNING_KEYSTORE_B64` و`APK_SIGNING_KEYSTORE_PASSWORD` كمتغيرين سريين في Render. يمكن تحديد `APK_SIGNING_KEY_ALIAS` اختياريًا. يثبت `setup_apk_tools.py` أدوات Android وJava أثناء البناء؛ لا ترفع ملف JKS أو كلمة مروره إلى المستودع.

## إعداد المسؤول

- **ربط Render:** أرسل مفتاح Render API؛ يتحقق البوت منه ويحفظ الإعدادات مشفّرة.
- **ربط GitHub:** أرسل مفتاحًا يملك صلاحية إنشاء مستودع ورفع الملفات.
- **حالة الإعداد:** تعرض جاهزية القالب والربطين.
- **خدمات المصنع:** تعرض الخدمات التي تطابق نمط الاسم المولّد. حذف الخدمة يتطلب تأكيدًا ثانيًا ولا يحذف مستودعات GitHub.

## تشغيل المصنع

```bash
python -m pip install -r requirements.txt
TELEGRAM_BOT_TOKEN='<توكن البوت عبر متغير بيئة فقط>' PUBLIC_SITE_URL='http://127.0.0.1:8000' python render_app.py
```

صفحة الموقع على `/` وفحص صحة الخدمة على `/health`.

## إعداد Render للمصنع

- Runtime: Python
- Build command: `pip install -r requirements.txt && python3 setup_apk_tools.py`
- Start command: `gunicorn render_app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4`
- Health check: `/health`
- `TELEGRAM_BOT_TOKEN` و`PUBLIC_SITE_URL` متغيرا بيئة؛ لا تضع الأسرار في Git.

## الاختبارات المحلية

```bash
python -m unittest -v test_factory_runtime
```

تستخدم الاختبارات محاكاة لواجهات Telegram وGitHub وRender ولا تنشئ موارد خارجية.
