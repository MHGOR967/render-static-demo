# VidLynxBot — صفحة الويب ومصنع البوتات

واجهة عربية متجاوبة بتصميم مستوحى من X/Twitter، مع بوت تيليجرام ومصنع بوتات يعملان في خدمة Render واحدة.

## إعداد المسؤول

يرسل المسؤول المحدد بالمعرّف `5653088167` الأمر `/admin` من محادثة خاصة، ثم يرفع `server.js` و`package.json`، ويرسل علامة موضع التوكن ومعرّف المالك، ثم مفتاحي Render وGitHub. يجب أن يحتوي `package.json` على `scripts.start`، وأن يقرأ القالب التوكن من `process.env.TELEGRAM_BOT_TOKEN` والمالك من `process.env.OWNER_ID`.

المستودعات الناتجة عامة. لا تضع أي مفتاح API أو توكن فعلي في ملفات القالب؛ تُفحص أنماط شائعة للأسرار قبل الحفظ. لا يُكتب توكن البوت الحقيقي في المستودع: تتحول علامة القالب إلى `process.env.TELEGRAM_BOT_TOKEN`، ويُرسل السر إلى إعدادات Render الخاصة بالخدمة. كما يُمرر معرّف المالك في `OWNER_ID`.

تُحفظ إعدادات القالب والمفاتيح مشفّرة، ويحاول البوت حذف رسائل المفاتيح والتوكنات بعد استلامها. على Render، يحفظ نسخة مشفّرة في متغير إعدادات الخدمة كي تبقى بعد إعادة التشغيل.

## صناعة بوت

يضغط المستخدم «صناعة بوت» ويرسل توكنه. ينشئ البوت مستودع GitHub عامًّا مستقلًا ويرفع إليه `server.js` و`package.json`، ثم يطلب خدمة Render بخطة Free. إذا انقطع الاتصال أثناء طلب إنشاء مستودع أو خدمة، لا يعيد البوت الطلب تلقائيًا لتفادي التكرار؛ يجب التحقق من GitHub أو Render أولًا. لا يختار البوت خطة مدفوعة أو ينفذ دفعة.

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
