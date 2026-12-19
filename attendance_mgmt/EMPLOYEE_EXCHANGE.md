# راهنمای دریافت و انتقال کارمندان در AttendFlow

## فایل‌های پیاده‌سازی

مسیرهای زیر نسبت به پوشهٔ attendance_mgmt هستند.

| بخش | فایل‌ها |
|---|---|
| ذخیره، تشخیص هویت و رمزنگاری | `attendance/models.py`، `attendance/exchange_archive.py`، `attendance/fingerprint_service.py`، `attendance/organization.py` |
| پردازش و انتقال | `attendance/exchange_service.py`، `attendance/transfer_service.py` |
| مسیرها و صفحات | `attendance/urls.py`، `attendance/views.py`، `attendance/management_views.py`، `attendance/exchange_views.py` |
| پشتیبان دوره‌ای و تنظیمات | `attendance/fingerprint_backup.py`، `attendance/fingerprint_backup_views.py`، `attendance/admin.py`، `attendance/management/commands/sync_terminal_roles.py` |
| مهاجرت‌ها | `attendance/migrations/0021_fingerprint_backup.py`، `attendance/migrations/0022_employee_exchange.py` |
| دستگاه‌ها | `attendance/templates/index.html`، `attendance/templates/device-details.html`، `attendance/templates/management/download.html`، `attendance/templates/management/download_dialog.html`، `attendance/templates/management/department_tree.html` |
| قالب‌های داخل attendance/templates/management | `exchange.html`، `transfers.html`، `employee_details.html`، `employee_fingers.html`، `fingerprint_panel.html`، `fingerprint_report.html` |
| رابط کاربری | `static/css/exchange.css`، `static/js/exchange.js`، `static/css/download-employees.css`، `static/js/download-employees.js` |
| آزمایش | `attendance/test_exchange.py`، `attendance/test_management.py` |
| راهنما | `EMPLOYEE_EXCHANGE.md` |

نسخهٔ موجود پروژه فایل‌های مهاجرت 0021 و سرویس پشتیبان قبلی را نداشت. مدل‌ها و مسیرهای پشتیبان با توجه به ساختار موجود SQLite بازسازی شدند. در دیتابیس اصلی 0021 قبلاً ثبت شده است. آن را دوباره اجرا یا جعل نکنید. تنها مهاجرت جدید 0022 است.

## نصب در ویندوز

پیش از به‌روزرسانی، عملیات دستگاه‌ها را تکمیل و سرویس وب و کارگر قبلی را متوقف کنید. از همان حساب ویندوز که به کلید اصلی ATTENDANCE_FINGERPRINT_KEY دسترسی دارد استفاده کنید. از پوشهٔ اصلی پروژه در CMD دستورهای زیر را به ترتیب اجرا کنید. اگر خطایی رخ داد، ادامه ندهید.

```bat
set "PYTHONPATH=%CD%\attendance-mgmt\Lib\site-packages"
cd attendance_mgmt
py -3.12 -B manage.py check
py -3.12 -B manage.py check_fingerprint_config
py -3.12 -B manage.py migrate attendance 0022_employee_exchange --plan
py -3.12 -B manage.py shell -c "from attendance.organization import backup_database; print(backup_database('before-employee-exchange'))"
py -3.12 -B manage.py migrate attendance 0022_employee_exchange
py -3.12 -B manage.py check_fingerprint_config
```

در دیتابیس دارای 0021_fingerprint_backup پلان باید فقط ساخت سه جدول جدید را نشان بدهد. اگر نسخهٔ متفاوتی از 0021 دارید یا برگشت مهاجرت پیشنهاد شده است، ابتدا تفاوت نسخه‌ها را بررسی کنید. فایل‌های استاتیک را طبق روش معمول محیط نشر کنید. در صورت استفاده از STATIC_ROOT دستور `py -3.12 -B manage.py collectstatic --noinput` را اجرا کنید و سپس سرویس وب و کارگر قبلی را دوباره راه‌اندازی کنید. بستهٔ اضافی لازم نیست.

## دریافت از دستگاه

1. با حساب فعال مدیر کل Django در صفحهٔ Devices روی Download Employees در سطر دستگاه مورد نظر کلیک کنید.
2. دیپارتمنت یا زیردیپارتمنت مقصد را از درخت انتخاب کنید. شعبه از همان شاخه تعیین می‌شود.
3. فهرست دستگاه به‌صورت خودکار باز می‌شود. جدول وسط کارمندان موجود و جدول راست افراد جدید را نشان می‌دهد. هر جدول جستجو و انتخاب جداگانه دارد. برای همهٔ افراد All Users، برای افراد جدید New Users و برای انتخاب دستی Selected Users را بزنید.
4. Include Fingerprints به‌صورت پیش‌فرض فعال است. برای تغییر عضویت قبلی افراد انتخاب‌شده فقط در صورت داشتن صلاحیت و قصد انتقال، گزینهٔ Reassign را فعال کنید.
5. Download را بزنید. در View Details موارد نیازمند بررسی و خطاهای اثر انگشت را جداگانه ببینید.

این عملیات فقط نام، PIN و نمونه‌های قابل تأیید افراد انتخاب‌شده را همراه با ارتباط دستگاه، UID و جایگاه انگشت ذخیره می‌کند. برای دیدن فهرست هیچ اثر انگشتی خوانده نمی‌شود. وقتی دستگاه از نبود تمام اثر انگشت‌ها خبر می‌دهد، تعداد صفر نمایش داده می‌شود. pyzk در فهرست عادی تعداد اثر انگشت هر فرد را جداگانه ارائه نمی‌کند.

ستون Fingers آخرین تعداد ذخیره‌شده برای همین دستگاه را نشان می‌دهد. خط تیره یعنی تعداد معلوم نیست. ثبت کارمند پیش از خواندن اثر انگشت نهایی می‌شود. ناکامی خواندن یا رمزگذاری اثر انگشت ثبت کارمند را لغو نمی‌کند.

بدون انتخاب صریح تغییر دیپارتمنت، عضویت قبلی حفظ می‌شود و عضویت خالی در صورت سازگاری تکمیل می‌شود. Already Saved یعنی ثبت موجود به تغییر نیاز نداشت. Fingerprints Saved تعداد نمونه‌های نوشته‌شده در همین عملیات است. نتیجهٔ خواندن انفرادی به تنهایی برای بازیابی کامل اعتبارنامه‌ها کافی نیست.

قبل از ذخیره، نسخهٔ کامل SQLite با quick_check در `%LOCALAPPDATA%\\AttendFlow\\Backups` مربوط به حساب سرویس وب ساخته می‌شود. دسترسی و نگهداری پشتیبان‌ها تابع پالیسی اداره است. کلید را جداگانه به شکل مصون حفظ کنید.

## انتقال کارمندان

1. در Employee Transfer صفحهٔ Device to Department به‌صورت پیش‌فرض باز می‌شود. دستگاه را انتخاب کنید. بعد از نمایش تعداد کارمندان، دیپارتمنت مقصد را از هر شعبهٔ فعال انتخاب و Copy Employees را کلیک کنید. برای تغییر عمدی عضویت قبلی از View Details و سپس Review assignment استفاده کنید.
2. در Department to Device دیپارتمنت مبدأ و دستگاه مقصد را انتخاب کنید. کارمندان همان دیپارتمنت که یک آرشیف معتبر دارند انتخاب می‌شوند. برای انتخاب انفرادی یا تعیین آرشیف از Choose employees استفاده کنید. بعد از Copy Employees شمار موارد سازگار را تأیید کنید. گزارش‌ها و گزینه‌های پیشرفته از Transfer reports & advanced options در دسترس است.
3. در Device to Device انتقال مستقیم Copy یا Move را انجام دهید. حذف ثبت مبدأ در Move به تأیید مقصد نیاز دارد.

[گزارش آزمایش سرعت دریافت](DOWNLOAD_PERFORMANCE.md)

## حدود دستگاه و بررسی خطا

- سطح دسترسی ۲ (Enroller) و ۶ (Manager) با مقدار اصلی در آرشیف نگهداری می‌شود. کتابخانهٔ نصب‌شده هنگام نوشتن، این دو مقدار را به ۰ تبدیل می‌کند. برای جلوگیری از تغییر نقش، بازیابی این موارد مسدود است. دریافت معلومات هیچ صلاحیت اداری Django نمی‌دهد.

- رمز قابل خواندن دستگاه و معلومات لازم برای بازیابی داخل پروفایل رمزگذاری‌شدهٔ AES-GCM نگهداری می‌شود. رمز پوشیده یا غیرقابل بازیابی به تنظیم دوباره نیاز دارد. روش اصلی تصدیق و تاریخ ثبت اثر انگشت در خروجی معمول K50 موجود نیست.
- موجودی کامل اثر انگشت فقط وقتی خوانده می‌شود که تمام هویت‌های دستگاه مجاز باشند. در دستگاه دارای کاربران تأییدنشده، pyzk فقط سلات‌های کاربر مجاز را به صورت جداگانه می‌خواند. این API پرچم اصلی اعتبار را برنمی‌گرداند، گاهی بایت‌های آخر را حذف می‌کند و UID بالاتر از ۳۲۷۶۷ را پشتیبانی نمی‌کند. نتیجهٔ غیرقابل تأیید Partial است و برای بازیابی خودکار استفاده نمی‌شود.
- نسخهٔ قدیمی اثر انگشت به تنهایی مشخصات حساب، کارت و رمز را ثابت نمی‌کند. برای ساخت آرشیف کامل از Device to Department در Employee Transfer استفاده کنید. Download Employees در صفحهٔ Devices آرشیف رمز، کارت و نقش نمی‌سازد. بعد از تغییر نقش، اثر انگشت یا اعتبارنامه، آرشیف را تازه کنید. ثبت مجدد انگشت برای نمونهٔ سالم و سازگار لازم نیست.
- گزارش پشتیبان‌گیری دوره‌ای اثر انگشت در `/fingerprints/backups/` قرار دارد. پس از تغییر نسخه یک پیش‌نمایش تازه بگیرید. کارگر موجود `sync_terminal_roles` برای پشتیبان دوره‌ای استفاده می‌شود. دریافت و کاپی از صفحه در پس‌زمینهٔ سرویس وب اجرا می‌شوند و نیاز به CMD جدا ندارند.
