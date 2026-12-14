# AttendFlow terminal roles — completion report

Saving an employee role commits the intended value to SQLite and queues authorized assignments. After commit, Django immediately attempts each eligible device in sequence. An offline terminal can delay the response. The role monitor checks for physical changes and retries pending writes. Sync Now checks all eligible assignments in your authorized scope with one click. No device privilege creates a Django account, grants permissions, or sets staff or superuser flags.

The employee form now offers User (0) and Supervisor (14). Other roles below describe existing records only. Keep current role preserves their stored value. See [daily operations and setup](HR_SETUP.md) for the new registration workflow.

## Bidirectional synchronization

The monitor uses one roster read per device on an unchanged cycle. The installed pyzk event interface exposes enrollment and attendance events without a reliable privilege-change notification. Polling detects the values still present at the next check. Changes made and reversed between reads can go undetected. Device and employee locks coordinate local workers with transfers, enrollment and attendance collection. Busy assignments wait for a later cycle. Keep all processes on the same machine, Windows account, temporary directory and SQLite database.

Employee Details and Device Details show the last observed privilege and last successful verification independently for each assignment. Offline readings can be stale. Employee Details checks for updates every 30 seconds while visible, pausing during dialogs. Reload Device Details to see new results. History records changes and failures without adding entries for identical successful polls. A physical change has source Device and an unknown operator. Approval is recorded separately.

Start with a saved employee terminal profile and verified enrollment on each terminal. Check the employee, terminal, PIN and UID. The first matching read establishes a baseline. Review initial discrepancies and independent changes through Resolve conflict. Cancel leaves both sides unchanged. Use Django Role rechecks the live privilege before writing. Use Device Role updates the application profile. Selecting the optional propagation checkbox explicitly authorizes applying the accepted role to other eligible terminals. Otherwise those devices remain independent and differences are flagged for review.

Automatic role synchronization, both directions and offline retries default to enabled. The default interval is 60 seconds. A Django superuser can change them under Django Admin → Attendance → Role synchronization. The worker reads these settings each cycle. A paused monitor still updates its heartbeat. Last successful synchronization requires a verified read of at least one assignment. It does not imply every device was reachable. Per-assignment timestamps identify the latest recorded verification event. Repeated unchanged polls do not duplicate history.

Existing and new active assignments need a valid PIN and internal UID. An exact registration readback or the first matching roster check establishes the baseline. The monitor checks the serial, PIN, UID and owner before reconciling. A missing registration, replaced terminal or inconsistent identity requires review. Device-originated changes cannot change a linked Django operator's role. A previously verified Supervisor changing from 14 to 0 becomes User on an eligible unlinked profile. This least-privilege choice never grants Manager or Enroller permissions. A report of 0 for an existing local role preserves it.

An elevation to 14 requires an explicit decision by an authorized administrator unless a previously approved trust policy matches the assignment and terminal serial and its approver still has permission. Revoke trust disables automatic imports for that assignment. The earlier schema stored a cleared approval and a never-approved assignment identically. Prior revocation of elevation trust remains effective because neither state authorizes elevation. Historical general import opt-outs cannot be reconstructed from those cleared fields. Inactive enrollments stay excluded. New revocations are stored explicitly. The monitor never silently promotes another terminal.

## Verified software behavior and physical limits

The installed pyzk 0.9 defines four constants in zk/const.py. Its ZK.get_users() reads the privilege byte into User.privilege. ZK.set_user() in zk/base.py accepts USER_DEFAULT and USER_ADMIN. It silently replaces other codes with USER_DEFAULT. AttendFlow avoids those unsupported writes. These results describe the installed library. No K50 was connected or reconfigured. Firmware-specific enforcement remains unverified.

| Application role | Linked operator restriction | Device behavior through installed pyzk |
| --- | --- | --- |
| Invalid | Management, enrollment, new credentials and transfers blocked | No verified per-user disable command. Unsupported. Existing authentication and attendance may still work physically. |
| User (default) | No employee management. Personal attendance uses the terminal's enrolled credentials. | USER_DEFAULT = 0. Readback required. |
| Enroller | Register normal employees and update permitted enrollment information in the same branch and department | USER_ENROLLER = 2 exists but is not writable. New registrations use User 0. Local Only. |
| Manager | Manage authorized employees in the same unit, manage enrollment and view authorized branch device logs | USER_MANAGER = 6 exists but is not writable. New registrations use User 0. Local Only. |
| Supervisor | May use management, transfer and configuration capabilities separately granted by Django | USER_ADMIN = 14. Full terminal administrator, subject to firmware and readback. |

Enroller and Manager retain their application role when the device reports 0. Unsupported codes, including 2 and 6, are reported without conversion. A move or role update cannot remove or downgrade the last recognized administrator. A backup administrator linked to an Invalid profile does not count. Verify a separate working administrator before changes.

The application cannot guarantee that an undocumented firmware credential or a value hidden by firmware can be recovered. Updates use the live PIN, UID, name, card, password and group, reject known unsupported or masked data, and compare the profile and fingerprint slots after writing. A mismatch requires terminal review. A network interruption may occur after the hardware accepted a write. Retry reads the current state first. Do not interpret a failed request as a rollback.

Verification mode is a separate local preference. Card-mode registration can send a numeric RFID value on initial creation and verifies it. Sync Now does not change cards, passwords or verification methods. A Django password hash cannot be converted to a terminal password. Existing physical credentials and actual sensor behavior must be checked on authorized test equipment before rollout.

## Deployment in Windows CMD

For this installation, migration 0019 is applied and the scheduled task is registered for the current Windows user's sign-in. An older manually started worker and a server using --noreload were left running. At a quiet time after any active terminal operations finish, stop the old worker and server using Ctrl+C in their original consoles. Restart Django using the existing deployment command. Start the scheduled task once or sign out and back in. Never start it alongside the older manual worker.

For a fresh installation on the same machine, run these commands from Windows CMD under the account that runs Django. Stop on error. Preserve the fingerprint encryption key separately. The backup uses the SQLite backup API and is stored outside the repository. The copied virtual environment launcher references another Windows user, so use Python 3.12 with the project's existing packages.

```bat
cd /d "C:\Users\Legion\Desktop\attendance-app TMF - Wifi\New Attendance\attendance-app"
set "PYTHONPATH=%CD%\attendance-mgmt\Lib\site-packages"
cd attendance_mgmt
py -3.12 -B manage.py check
py -3.12 -B -c "import os,datetime,sqlite3,pathlib; root=pathlib.Path(os.environ['LOCALAPPDATA'])/'AttendFlow'/'Backups'; root.mkdir(exist_ok=True,parents=True); path=root/('before-0019-'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.sqlite3'); src=sqlite3.connect('file:db.sqlite3?mode=ro',uri=True); dst=sqlite3.connect(path); src.backup(dst); assert dst.execute('pragma quick_check').fetchall()==[('ok',)]; dst.close(); src.close(); print(path)"
py -3.12 -B manage.py migrate --plan
py -3.12 -B manage.py migrate
py -3.12 -B manage.py showmigrations attendance
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\install-role-sync.ps1
```

Verify [X] 0019_automatic_roles. This migration adds a nullable assignment opt-out column and creates one settings row, preserving the previous tables. The installer checks the launcher and registers a limited interactive task with a sign-in trigger, a one-minute failure restart delay and duplicate starts suppressed. The script execution policy applies to the installer process only. Registration does not start a live poll.

## Windows startup

After the old worker exits, the following commands activate the new worker immediately, check the task and start the local Django development server. If a server is managed separately, keep its existing startup method. The role task starts at sign-in, not before a user logs in. No extra console is required. Allow a full cycle before checking the worker heartbeat in Django Admin. Running the worker can apply approved pending changes to reachable terminals.

```bat
schtasks /Run /TN "AttendFlow Role Synchronization"
schtasks /Query /TN "AttendFlow Role Synchronization" /FO LIST /V
py -3.12 -B manage.py runserver 127.0.0.1:8000
```

Use the same Django settings, SQLite database, Windows account and temporary directory for all local workers. The scheduler uses the Admin interval. An explicit --interval on a manually started diagnostic worker overrides it for that process. The --once option performs a live sweep. Disable automatic synchronization in Admin to pause normal operation without deleting the task. Avoid stopping the process during a terminal write.

## Operator permissions

Use Django Admin → Users or Groups. All codenames below belong to attendance.

- Existing view_employee, add_employee and change_employee govern the employee forms. Creating a normal User needs no special role grant.
- manage_terminal_roles is required to change roles. assign_supervisor is additionally required to assign, change or administer Supervisor privileges.
- Sync Now requires view_employee, view_deviceenrollment, sync_terminal_roles and change_device for each authorized device. Supervisor operations additionally require assign_supervisor. Standard Django model permissions are global unless an object-permission backend is installed.
- Existing enrollment and assignment permissions still apply. Supervisor registration through fingerprint enrollment also requires device and role sync authorization.
- Copy and Move retain their existing permissions. Administrator transfers additionally require transfer_privileged and assign_supervisor. A source mismatch, unsupported role, destination mismatch or failed verification prevents source removal.
- view_terminalroleevent plus employee and assignment view permissions exposes the latest 50 events on Employee Details. Events record operator, employee, assignment/device, previous and new roles, observed privilege values, time and result. They do not store passwords, card numbers, biometric data or encryption keys.
- Optional linking is configured by a Django superuser under Administration → Terminal operators. Select an existing non-superuser account and its employee profile. Never infer links from names or email. A link restricts the operator's existing Django permissions. Unlinked operators continue using their Django permissions. Removing a link removes that restriction, so review the account's underlying permissions first.
- Linked Enrollers and Managers need a branch and department and operate within that unit. Managers can view branch device-level attendance logs with view_autofetchdevicelog. Device logs do not identify employee departments. Linked users cannot manage their own role through the scoped employee forms. Supervisor access still requires the relevant Django permissions. The staff login policy is unchanged.

## راهنمای راه‌اندازی یک‌باره به زبان دری

۱. در این کمپیوتر، مایگریشن ۰۰۱۹ تطبیق شده و وظیفهٔ «AttendFlow Role Synchronization» در ویندوز ثبت شده است. فعلاً وضعیت «Ready» به معنی آماده بودن برای اجرا است.

۲. پس از پایان ثبت اثر انگشت، انتقال کارمندان و دریافت حاضری، در پنجرهٔ قدیمی همگام‌سازی با Ctrl+C برنامهٔ قبلی را متوقف کنید. سرور فعلی جنگو با گزینهٔ --noreload اجرا شده است. آن را نیز در زمان مناسب متوقف کنید و با دستور قبلی خود دوباره راه‌اندازی کنید تا تغییرات جدید نمایش داده شود.

۳. برای فعال‌سازی فوری، پس از توقف برنامهٔ قبلی، در Task Scheduler روی «AttendFlow Role Synchronization» کلیک راست کنید و «Run» را بزنید. راه دیگر این است که از حساب ویندوز خارج شوید و دوباره وارد شوید. پس از آن، با هر بار ورود به همین حساب، وظیفه خودکار اجرا می‌شود و به پنجرهٔ دوم CMD ضرورت ندارید.

۴. در Django Admin به «Attendance» و سپس «Role synchronization» بروید. همگام‌سازی خودکار، هر دو جهت و تلاش مجدد به صورت پیش‌فرض فعال‌اند. فاصلهٔ بررسی ۶۰ ثانیه است. پس از یک دور، وضعیت «Running»، زمان آخرین فعالیت و آخرین همگام‌سازی موفق را بررسی کنید. اگر دستگاه قطع باشد، نتیجهٔ همان دستگاه را در جزئیات کارمند ببینید.

۵. برای کارمند جدید، پروفایل و ثبت واقعی روی دستگاه را تکمیل کنید. پس از تأیید شمارهٔ کاربری و UID، تغییر نقش در برنامه با «Save» کافی است. دکمهٔ «Sync Now» اختیاری است و همهٔ دستگاه‌های مجاز کارمند را بررسی می‌کند. نیازی به انتخاب دستگاه‌ها یا فعال‌سازی جداگانه برای هر نفر نیست.

۶. ارتقا به «Supervisor» از روی دستگاه به تأیید مدیر مجاز ضرورت دارد، مگر این‌که قبلاً اجازهٔ معتبر برای همان ثبت و دستگاه داده شده باشد. برای بررسی اختلاف، «Resolve conflict» را باز کنید و پس از مقایسهٔ مشخصات، نقش درست را انتخاب کنید. «Cancel» هیچ تغییری نمی‌دهد. نقش دستگاه برای حساب‌های وصل‌شده به جنگو به‌صورت خودکار وارد نمی‌شود.

## آزمایش عملی با دو دستگاه K50

۱. فقط با اجازهٔ مسؤول، از دو دستگاه آزمایشی و یک کارمند آزمایشی استفاده کنید. روی هر دستگاه یک مدیر پشتیبان فعال را بررسی کنید. قبل از آزمایش مشخصات، کارت، تعداد اثرهای انگشت و سوابق حاضری را مقایسه و از دیتابیس نسخهٔ پشتیبان بگیرید.

۲. نقش اولیه را در هر دو دستگاه و جنگو «User» بگذارید. پس از یک دور، امتیاز ۰ را بررسی کنید. سپس با اجازهٔ مدیر به «Supervisor» تغییر دهید و امتیاز ۱۴ را روی هر دو دستگاه بررسی کنید.

۳. روی دستگاه اول نقش آزمایشی را به کاربر عادی برگردانید. برای پروفایل واجد شرایط و بدون ارتباط با حساب جنگو، نقش برنامه باید خودکار «User» شود. دستگاه دوم را بررسی و هرگونه اختلاف مدیریتی را جداگانه حل کنید.

۴. روی دستگاه اول بدون اجازهٔ اعتماد قبلی امتیاز را به ۱۴ تغییر دهید. پس از یک دور باید «Conflict» نمایش داده شود. لغو پنجره نباید نقش برنامه یا دستگاه دوم را تغییر دهد. پس از بررسی مدیر پشتیبان، با «Use Django Role» نقش اصلی را برگردانید.

۵. ارتباط دستگاه دوم را موقتاً قطع کنید، یک تغییر مجاز را ذخیره کنید و وضعیت «Offline» را بررسی کنید. پس از وصل شدن، نتیجهٔ دور بعدی را ببینید. در پایان نقش اصلی را بازگردانید، روش‌های ورود و سوابق حاضری را بررسی کنید و مطمئن شوید که دورهای بدون تغییر، تاریخچهٔ تکراری نساخته‌اند.

## Verification and changes

Django 5.1.7 ran 138 tests with isolated SQLite and simulated terminals. 134 passed including all 36 role tests. Four optional Playwright fingerprint tests were skipped. System checks, migration drift, JavaScript syntax and whitespace checks passed. Chrome at mobile width showed the conflict badge, zero assignment checkboxes and a single Sync Now submission with no selected IDs. No physical K50 was used in automated tests.

The SQLite backup passed quick_check. After migration, quick_check and foreign_key_check passed. Pre-existing employee, device, enrollment, profile, fingerprint and role event values matched the backup. The task was verified as Ready with duplicate instances ignored. Its first live sign-in cycle and physical firmware behavior remain unverified.

Paths are relative to attendance_mgmt.

- attendance/models.py, attendance/admin.py and attendance/migrations/0019_automatic_roles.py define central policy, health and opt-outs.
- attendance/role_sync.py, attendance/roles.py, attendance/fingerprint_service.py, attendance/transfer_devices.py and attendance/transfer_service.py handle readback, identity and automatic reconciliation.
- attendance/management/commands/sync_terminal_roles.py and install-role-sync.ps1 manage scheduling and worker health using the existing sync_terminal_roles.cmd launcher.
- attendance/management_views.py, attendance/templates/management/employee_details.html, attendance/templates/management/record_form.html, static/js/terminal-roles.js and static/css/terminal-roles.css provide one-click checks and assignment status.
- attendance/test_role_sync.py contains the new regression coverage. TERMINAL_ROLES.md contains the setup and verification report.

Suggested commit — Enable verified automatic K50 role sync with global Django Admin controls
