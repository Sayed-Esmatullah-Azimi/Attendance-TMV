# AttendFlow Employee Transfer delivery report

13 December 2026 · Software tested with simulated terminals. Physical K50 acceptance is outstanding.

## Delivered

Open Attendance → Employee Transfer or use Transfer from Employees, Employee Details, Device Details or Assigned employees. The same page handles all entry points. Type a device name, branch or address and choose a suggestion. A connection reads the terminal roster and fingerprint directory. The connection indicator describes the latest check. Operations reconnect and verify both serial numbers.

The roster distinguishes live registrations, local assignments and terminal-only users. It displays device privilege, local verification mode and credential presence. Search, sort by a column heading, filter by branch or department, and select across pages. Select all filtered adds to the selection. Deselect all clears the whole selection, including hidden rows. Review every name in Preview.

Copy keeps both registrations. Move also removes verified, already synchronized registrations from the source. Each employee is checked again at execution. The service separates the employee key, device key, PIN, terminal UID and finger slot. It checks for other owners, occupied UIDs, card and slot conflicts, unsupported privileges, algorithm mismatches and available capacity. It uses the live source directory and only reuses authenticated local templates matching live bytes. It maps source finger names through the effective Global or Custom configuration and compares complete destination template bytes and profile fields. The destination mapping and encrypted templates are saved before removal. Move archives the original enrollment with its historical UID, PIN and encrypted records. Employee, department, branch and attendance data remain unchanged.

The browser requests one employee at a time and polls saved stages. Keep the page open for continuous execution. Cancel takes effect between employees. Closing the tab does not roll back work and stops further requests. Reopen the running transfer and choose Resume. Do not start a fresh job to recover a partial write. Retry Failed rechecks saved identities and credentials. Source removal pending retries only the outstanding removal and local reconciliation. If the delete reply was lost, absence of both the original user and its slots is verified. A conflict or unsupported record needs review and a new preview. Never manually delete a source user to resolve an incomplete transfer.

Transfer History shows the initiating user, timestamps, totals, status and individual results. Already synchronized copies count as skipped. Confirmed transfer history protects referenced devices and operator accounts from deletion. Unconfirmed previews do not block device deletion. Only the initiating operator can execute, resume, cancel or retry their job.

## Windows CMD

The copied virtual environment points to a missing Python installation on another account. These commands use installed Python 3.12 and the existing project packages for this CMD session. No dependency installation is required on the tested machine.

```bat
cd /d "C:\Users\Legion\Desktop\attendance-app TMF - Wifi\New Attendance\attendance-app"
set "PYTHONPATH=%CD%\attendance-mgmt\Lib\site-packages"
cd attendance_mgmt
py -3.12 -B manage.py check
py -3.12 -B manage.py test attendance.test_transfer
py -3.12 -B manage.py test
```

Before rollout, stop web and scheduled writers. Keep the original ATTENDANCE_FINGERPRINT_KEY securely backed up separately. Do not generate a replacement key for an existing encrypted database. Use a protected backup location and retain the SQLite backup. The next commands are for the operator and were not run against production. Run each only after the previous step succeeds.

```bat
py -3.12 -B -c "import sqlite3,datetime; src=sqlite3.connect('file:db.sqlite3?mode=ro',uri=True); name='before-transfer-'+datetime.datetime.now().isoformat(timespec='seconds').replace(':','-')+'.sqlite3'; dst=sqlite3.connect(name); src.backup(dst); dst.close(); src.close(); print(name)"
py -3.12 -B manage.py migrate --plan
py -3.12 -B manage.py migrate
py -3.12 -B manage.py showmigrations attendance
py -3.12 -B manage.py runserver 127.0.0.1:8000
```

Open http://127.0.0.1:8000/transfers/ after signing in. The development server is for local checks. Use the existing deployment process for production. The new migration is attendance.0016_employee_transfer. Existing enrollments start active. Unique PIN, UID and empty-PIN assignment constraints apply to active rows. Do not downgrade after transfers without reviewing archived duplicates and retaining history. Restoring SQLite alone cannot reverse device writes.

## Authorization

Assign permissions through Django Admin → Authentication and Authorization → Groups or Users. The workspace requires attendance.view_employeetransfer, view_employee, view_deviceenrollment and view_device. Both devices require change_device globally or on the individual device through an installed object permission backend. Django's default model permissions are global. A branch is not an access boundary under that backend. Grant only the necessary additional attendance permissions.

| Permission | Effect |
| --- | --- |
| copy_employees | Preview and execute Copy |
| move_employees | Preview and execute Move |
| view_transfer_history | Browse history and open authorized results |
| retry_transfers | Retry own failures with the corresponding operation permission |
| transfer_privileged | Permit supported privileged accounts, subject to the last-admin check |

Django superusers have these permissions automatically. An unverified source needs the correct local PIN, internal UID and matching employee name or a previously verified enrollment. Resolve mismatches through the existing enrollment workflow. Never infer ownership from PIN alone.

## Tests and limits

- Python 3.12.10, project Django 5.1.7, pyzk 0.9. In-memory SQLite test run found 93 tests. 89 passed, 4 existing opt-in Playwright tests skipped, 0 failures. All 22 new simulated transfer tests passed. Django checks, migration drift and JavaScript syntax checks passed.
- Chrome rendered the Django template with simulated API responses at 1366, 768 and 375 px. All 22 selections persisted on page two, the preview showed 44 fingerprints, and the roster scrolled inside its container. This was a browser smoke test, not a live terminal test.
- Tests cover single and batch Copy and Move, one and multiple fingers, custom/global remapping, encrypted round trips, wrong keys, UID allocation, duplicate cards/PINs, synchronization, capacity, authorization, last administrator, concurrent submissions, cancellation, network loss, partial writes, changed identities, removal retries, fetch history and synthetic attendance preservation.
- pyzk 0.9 exposes get_users, get_templates, get_fp_version, set_user, save_user_template and delete_user. It has no per-user verification-mode setter in this API. The displayed mode remains local. It cannot reconstruct a password from a Django hash. Only device-returned, representable credentials can be checked. It may normalize or omit fields. The service rejects obvious masked passwords, unrepresentable fields and unsupported privilege codes. UID deletion uses a signed short. Move refuses source UIDs above 32767 and terminals reporting face records.
- The device protocol does not provide an encrypted transport guarantee. Use authorized isolated trusted networks. The web response includes PIN and registration flags, never password, card value or template bytes. Transfer records store keyed comparison digests. Keep the Django secret stable during recovery.
- Matching nonzero algorithm versions and exact readback are necessary software checks. Firmware may reject writes, normalize bytes, hide credentials or fail to match a finger. Only a physical sensor test establishes usability. Capacity is shown when reported. Neither terminal changes by third-party tools nor manual edits can be locked by Django. Schedule an exclusive maintenance window. Repeated full-directory reads can be slow on large terminals. A partial destination write may remain for recovery. The source is retained on incomplete verification.
- No live device was contacted, no production migration was applied and no physical scan has been verified.

## راهنمای کاربر به زبان دری

### کاپی کردن کارمند (Copy)

۱. با حساب مجاز وارد شوید. از بخش «Attendance» گزینهٔ «Employee Transfer» را باز کنید. از فهرست کارمندان یا صفحهٔ معلومات کارمند نیز می‌توانید «Transfer» را انتخاب کنید.

۲. در «Source device» نام، شعبه یا آدرس دستگاه مبدأ را جستجو و انتخاب کنید. در «Destination device» دستگاه مقصد را انتخاب کنید. نام، شعبه، آدرس و وضعیت اتصال هر دو دستگاه را بررسی کنید. در صورت قطع ارتباط، «Retry» را بزنید.

۳. نام یا شمارهٔ کارمند را جستجو کنید. در صورت نیاز شعبه یا دیپارتمنت را انتخاب کنید. کارمندان مورد نظر را علامت بزنید. «Select all filtered» تمام نتایج فیلترشده را در همهٔ صفحات انتخاب می‌کند. برای پاک کردن همهٔ انتخاب‌ها «Deselect all» را بزنید.

۴. گزینهٔ «Copy» را نگه دارید. «Preview transfer» را بزنید. فهرست نام‌ها، شماره‌های کاربری، تعداد اثر انگشت‌ها و موارد ناسازگار را بررسی کنید. اگر کارمند فقط در سیستم ثبت است و در دستگاه نیست، نخست ثبت او را بررسی کنید.

۵. «Confirm Copy» را بزنید و صفحه را تا پایان کار باز نگه دارید. نتیجهٔ هر کارمند را ببینید. اثر انگشت کارمند را روی هر دو دستگاه آزمایش کنید. ثبت مبدأ باقی می‌ماند.

### انتقال و حذف از دستگاه مبدأ (Move)

۱. نخست با «Copy» سازگاری دو دستگاه را آزمایش کنید. مطمئن شوید که اثر انگشت کارمند در دستگاه مقصد کار می‌کند.

۲. دستگاه مبدأ، مقصد و کارمندان را دوباره بررسی کنید. گزینهٔ «Move» را انتخاب کنید و «Preview transfer» را بزنید.

۳. توجه کنید که پس از تأیید موفق، ثبت کارمند از دستگاه مبدأ حذف می‌شود. این کار شامل کسانی هم می‌شود که «Already synchronized» نشان داده شده‌اند. سوابق حاضری، دوسیهٔ کارمند، شعبه و دیپارتمنت تغییر نمی‌کنند.

۴. فقط پس از اطمینان، «Confirm Move» را بزنید و پیام هشدار را تأیید کنید. برای توقف، «Cancel after current employee» را بزنید. نتایج تکمیل‌شده حفظ می‌شوند.

۵. در «Transfer History» جزئیات را باز کنید. اگر ارتباط قطع شد، همان انتقال را با «Resume» ادامه دهید. برای موارد ناکام «Retry Failed» را بزنید. «Source removal pending» یعنی حذف از مبدأ هنوز تأیید نشده است. کارمند را دستی حذف نکنید. ارتباط و هویت هر دو دستگاه را بررسی کرده و همان عملیات را دوباره اجرا کنید.

۶. اگر «Conflict» یا «Unsupported» دیده شد، شمارهٔ کاربری، مالکیت حساب، نسخهٔ الگوریتم و تنظیمات جایگاه انگشت‌ها را با مسؤول سیستم بررسی کنید. تا رفع مشکل، ثبت مبدأ را نگه دارید.

## Physical acceptance procedure — pending

1. Use two authorized isolated test terminals A and B and one consenting, non-admin test employee. Keep a separate administrator on each. Back up test configurations and data. Record serial numbers, firmware, fingerprint versions, free capacity, branch, assignment, existing punch count and finger mappings. Do not use a production database or live attendance devices.
2. Verify the employee's PIN and UID on A and its local assignment. Enroll two fingers on A using the existing workflow. Test both scans, record a test punch, and verify the employee is absent on B. Use only synthetic test credentials.
3. Connect A and B. Preview Copy for that one employee. Expect one ready employee, two templates, no conflicts. Confirm Copy. Check the exact PIN, destination UID, privilege, group, supported card/password behavior and mapped slots. Verify both fingers physically on B without re-enrollment and again on A. Confirm two active mappings, unchanged employee and historical punches.
4. Preview Copy again. Expect Already synchronized and no new registration. If either scan fails or readback is incompatible, stop. Retain A and review firmware, configuration and device behavior.
5. Only after both fingers work on B, preview Move from A to B for the same test employee. Confirm the warning. Verify one registration on B, no registration on A, an inactive original mapping, unchanged employee and branch, and the original attendance records on A. Test B again. Review history and record the result without biometric or credential values.
6. If recovery is required, use the same transfer details. Stop on any discrepancy. Restore only the authorized test setup under the test plan. Record acceptance separately for each terminal and firmware combination.

## File inventory

Paths relative to attendance_mgmt.

New files
- attendance/migrations/0016_employee_transfer.py
- attendance/transfer_devices.py
- attendance/transfer_service.py
- attendance/transfer_views.py
- attendance/test_transfer.py
- attendance/templates/management/transfers.html
- static/css/transfers.css
- static/js/transfers.js
- EMPLOYEE_TRANSFER.md

Modified files
- attendance/models.py
- attendance/urls.py
- attendance/management_views.py
- attendance/fingerprint_service.py
- attendance/templates/device-details.html
- attendance/templates/management/navigation.html
- attendance/templates/management/employees.html
- attendance/templates/management/employee_details.html
- attendance/templates/management/device_employees.html

Suggested commit message — Add verified employee copy and move between attendance terminals
