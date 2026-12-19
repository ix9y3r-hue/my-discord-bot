# بوت الموسيقى لديسكورد

نسخة جاهزة للنشر على GitHub ثم Render باستخدام Docker. يتضمن المشروع تثبيت FFmpeg تلقائيًا، لذلك لا تحتاج إلى تثبيته يدويًا على Render.

## قبل النشر

1. أنشئ بوتًا من [Discord Developer Portal](https://discord.com/developers/applications).
2. من **Bot → Privileged Gateway Intents** فعّل **Message Content Intent**.
3. أضف البوت إلى سيرفرك بصلاحيات قراءة القنوات، إرسال الرسائل، الاتصال بالروم الصوتي والتحدث.
4. ارفع كل ملفات هذا المجلد إلى مستودع GitHub جديد. لا ترفع توكن البوت أبدًا.

## النشر على Render أو أي استضافة Docker

1. اربط مستودع GitHub بخدمة Docker.
2. أضف متغير البيئة الإلزامي `DISCORD_TOKEN`.
3. إذا كانت خطتك تدعم قرصًا دائمًا، اربطه بمسار `/data`. خطة Render المجانية لا توفر قرصًا دائمًا؛ لذلك ملفات الحالة داخل الحاوية قد تُفقد عند إعادة التشغيل أو النشر.
4. أضف `YOUTUBE_COOKIES` بصيغة Netscape. يمكن إضافة ملفات احتياطية في `YOUTUBE_COOKIES_2` إلى `YOUTUBE_COOKIES_8`. لا تضع محتوى أي كوكيز في GitHub. البوت يتذكر آخر ملف نجح في التشغيل ويجربه أولًا، ثم ينتقل مباشرةً إلى الملفات الأخرى عند الفشل.
5. ابدأ النشر وتأكد من ظهور تسجيل دخول البوت وخادم الصحة في السجلات. خادم PO Token اختياري ويعمل فقط إذا لم يتم تعطيله وكان المسار المستخدم يحتاجه.

حدود التنزيل الافتراضية: `YOUTUBE_MAX_DURATION_SECONDS=7200` (ساعتان) و`YOUTUBE_MAX_FILESIZE_MB=100` (100 ميجابايت). يمكن تعديلهما كمتغيرات بيئة.

## أوامر البوت

- `!ادخل` — يدخل الروم الصوتي الذي أنت فيه.
- `ش اسم الأغنية` — يبحث عن أغنية ويضيفها للتشغيل.
- `وقف` — إيقاف مؤقت.
- `ك` أو `كمل` — استكمال التشغيل.
- `س` أو `سكب` — تخطي الأغنية.
- `كرر` — تشغيل الأغنية الحالية بشكل متكرر.
- `طابور` — عرض قائمة الانتظار.
- `!اخرج` — الخروج من الروم الصوتي.

## ملاحظات مهمة

- يجب أن تكون صلاحية **Message Content Intent** مفعّلة في بوابة Discord؛ تفعيلها في الكود وحده لا يكفي.
- خطة Render المجانية قد توقف الخدمة أو تدخلها في وضع السكون، لذلك لا تضمن تشغيل البوت الصوتي على مدار الساعة. للاستمرارية، استخدم استضافة لا تنام وتسمح باتصالات Discord الصوتية.
- يجب ربط Volume بمسار `/data` في الاستضافة؛ بدون Volume ستبقى ملفات الإعدادات داخل الحاوية وقد تُفقد عند إعادة النشر.
- روابط Spotify لا تعمل مباشرة؛ اكتب اسم الأغنية بدلًا منها.
- إذا تعطل البحث أو التشغيل، راجع **Logs**؛ مواقع بث الموسيقى قد تغيّر آلياتها، وقد تحتاج مكتبة `yt-dlp` إلى تحديث.

## Small hosts (Render Free: 0.15 vCPU, 512 MB)

Optional environment variables, all inert unless set:

| Variable | Purpose |
| --- | --- |
| `DISABLE_POT_SERVER=1` | Skip the PO Token provider (about 110 MB less RAM). The default clients (`default`, then `web_embedded`) do not need it. |
| `DENO_V8_FLAGS=--max-old-space-size=160` | Cap Deno's heap; yt-dlp's JS challenge solver peaked near 440 MB of the 512 MB limit. |
| `YTDLP_YOUTUBE_CLIENTS=a,b,c` | Override the yt-dlp YouTube client list. |
| `DISCORD_429_COOLDOWN_SECONDS` | Seconds to wait before one more login attempt after a Discord 429 (default 3600, `0` = wait for a manual restart). |
| `YT_SELFTEST_ENABLE=1` + `YT_SELFTEST_QUERY="song"` | Opt in to a startup search, stream-resolution and 5 s FFmpeg diagnostic. Disabled by default to avoid repeated CPU/RAM spikes. Separate cases with `\|`; append `@@client,client` to test a client list. |

Notes: the signed-in JS solver needs about 20-25 s per song on 0.15 vCPU (`default` clients; `web_embedded` is the slower fallback at about 45 s). `davey` is pinned below 0.2 in `requirements.txt` because 0.2.x makes discord.py 2.7.1 play silently.
