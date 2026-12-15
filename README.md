# VidLynxBot — صفحة الويب والبوت

واجهة عربية متوافقة مع الجوال بتصميم مستوحى من تخطيط X/Twitter، مرتبطة بحساب تيليجرام @VidLynxBot. يعمل الموقع والبوت معًا في خدمة Render Web Service واحدة.

## التشغيل

```bash
python -m pip install -r requirements.txt
TELEGRAM_BOT_TOKEN='<توكن البوت عبر متغير بيئة فقط>' PUBLIC_SITE_URL='http://127.0.0.1:8000' python render_app.py
```

لا تحفظ التوكن في ملفات المستودع أو سجلات الأوامر. صفحة الموقع على `/` وفحص الحالة على `/health`.

## النشر على Render

- Runtime: Python
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn render_app:app --bind 0.0.0.0:$PORT --workers 1 --threads 4`
- Health check: `/health`
- الخطة: Free
- المتغير `TELEGRAM_BOT_TOKEN` يُضبط في إعدادات البيئة فقط، ولا يدخل في Git.
- المتغير `PUBLIC_SITE_URL` يحمل نطاق الخدمة ويظهر في رسائل الترحيب داخل البوت.

البوت يقبل المحادثة من المالك المحدد داخل `bot.py`، ويستخدم اتصال Telegram طويل الاستطلاع. خطط Free قد توقف الخدمة عند الخمول؛ أول زيارة للموقع تعيد تشغيلها.
