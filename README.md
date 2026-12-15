# VidLynxBot — صفحة الويب ومصنع البوتات

واجهة عربية متجاوبة بتصميم مستوحى من X/Twitter، مع بوت تيليجرام ومصنع بوتات يعملان في خدمة Render واحدة.

## إعداد المسؤول

يرسل المسؤول المحدد بالمعرّف `5653088167` الأمر `/admin` من محادثة خاصة، ثم يرفع `server.js` و`package.json`، ويرسل علامة موضع التوكن ومعرّف المالك. يجب أن يحتوي `package.json` على `scripts.start`، وأن يقرأ القالب التوكن من `process.env.TELEGRAM_BOT_TOKEN` والمالك من `process.env.OWNER_ID`.

المستودعات الناتجة عامة. لا تضع أي مفتاح API أو توكن فعلي في ملفات القالب؛ تُفحص أنماط شائعة للأسرار قبل الحفظ. لا يُكتب توكن البوت الحقيقي في المستودع: تتحول علامة القالب إلى `process.env.TELEGRAM_BOT_TOKEN`، ويُرسل السر إلى إعدادات Render الخاصة بالخدمة. كما يُمرر معرّف المالك في `OWNER_ID`.

يستخدم البوت مفتاح Render المحفوظ سابقًا لحفظ القالب مشفّرًا في إعدادات الخدمة كي يبقى بعد إعادة التشغيل. إذا تعذّر الحفظ الدائم فلا يعلن نجاحه. ويحاول حذف رسائل التوكنات بعد استلامها.

## صناعة بوت

نشر البوتات الفرعية يتطلب إعداد بيانات النشر الخاصة بـ GitHub وRender على نحو منفصل؛ حفظ القالب وحده لا يجهّز ذلك. عند اكتمال إعدادات النشر وبموافقة المستخدم، يستخدم المصنع مستودعًا عامًا وخدمة Render بخطة Free. لا يختار البوت خطة مدفوعة أو ينفذ دفعة.

## التشغيل

```bash
python -m pip install -r requirements.txt
TELEGRAM_BOT_TOKEN='<توكن البوت عبر متغير بيئة فقط>' PUBLIC_SITE_URL='http://127.0.0.1:8000' python render_app.py
```

لا تحفظ التوكنات أو مفاتيح API في ملفات المستودع أو سجلات الأوامر. صفحة الموقع على `/` وفحص صحة الخدمة على `/health`.

## إعداد Render

- Runtime: Python
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn render_app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4`
- Health check: `/health`
- الخطة: Free
- `TELEGRAM_BOT_TOKEN` و`PUBLIC_SITE_URL` متغيرا بيئة؛ لا يوضع أي سر داخل Git.

## الاختبارات المحلية

```bash
python -m unittest -v test_factory_runtime
```

الاختبارات تستخدم محاكاة لواجهات Telegram وGitHub وRender ولا تنشئ موارد خارجية.
