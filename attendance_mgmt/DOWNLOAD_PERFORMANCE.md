# AttendFlow employee download performance

## Devices → Download Employees, selected employees (17 December 2026)

The Devices picker now reads the roster on open. The installed pyzk get_users API returns full records without a field selector. Only PIN, UID and name are retained from each device user. The listing requests no templates. A zero count is displayed when get_users reports an empty fingerprint directory. Per-person counts otherwise require reading biometric data and are omitted before selection.

These are paired observations from the previous automatic workflow and the new selection workflow. Both used 314 simulated users, a temporary file-backed SQLite database, a real local backup, a background thread and Django HTTP test client. The picker selected all rows immediately. Polling waited 1.5 seconds between responses. Times are seconds, without human selection time. Each cell is baseline → new. The client measurement includes roster loading for the new picker.

| Fixture | Worker | Client to final result | SQL executions | New fingerprints written |
|---|---:|---:|---:|---:|
| 314 authorized, initial | 2.064 → 1.006 | 3.083 → 1.581 | 5,680 → 2,119 | 628 |
| 314 authorized, repeat | 1.731 → 0.680 | 3.078 → 1.560 | 2,459 → 1,115 | 0 |
| 205 authorized and 109 ambiguous, initial | 8.242 → 7.722 | 9.104 → 9.106 | 4,177 → 1,867 | 410 |
| 205 authorized and 109 ambiguous, repeat | 7.618 → 7.205 | 9.070 → 7.608 | 2,074 → 1,202 | 0 |

The first fully authorized worker run took 51% less time and the first mixed worker run took 6% less. The mixed result arrived on the same poll as before. Each eligible user had two simulated prints. The mixed fixture models the permission split and does not reproduce the real template distribution or K50 network latency. Each targeted SDK call requested a simulated delay of 2 ms. Other SDK calls had no simulated delay. SQL counts include CursorWrapper.execute calls across both threads, including savepoints. Results vary with host load.

The new flow used one connection per run. It lists users once, rechecks UID and PIN after selection before biometric access and checks ownership again between verification passes. The previous workflow used two roster reads without the picker. An idle picker releases the connection after 45 seconds and can reconnect using the signed selection for up to 30 minutes. The single-process server used for these measurements reused the connection. With multiple web processes, a different process cannot reuse the first process's open socket.

Both versions used two bulk fingerprint reads for a fully authorized device. Mixed rosters required 2,460 individual slot reads in both versions. Only selected, authorized UIDs are queried. The SDK has no bulk method for a subset. A selective read cannot establish that every slot was returned or certify original device validity. Existing encrypted copies are preserved. Full terminal credential restoration remains a separate workflow.

## Earlier 100-employee benchmark

### نتیجه به زبان دری

درخواست‌های تکراری مرورگر تنها وضعیت کار را بررسی می‌کردند. در دستگاهی که هویت بعضی کاربران روشن نبود، برنامه هر ده جایگاه اثر انگشت را برای هر کارمند مجاز دو بار می‌خواند. بررسی کلید رمزگذاری و ذخیرهٔ جداگانهٔ معلومات نیز وقت زیادی می‌گرفت.

اکنون سیستم در چنین دستگاهی بار دوم فقط نمونه‌های پیدا‌شده را برای تصدیق دوباره می‌خواند. معلومات کارمندان در دسته‌های کوچک ذخیره می‌شود. در آزمایش شبیه‌سازی‌شده با ۱۰۰ کارمند مجاز، زمان دریافت نخست برای فهرست کاملاً مجاز حدود ۷۶ درصد و برای فهرست مختلط حدود ۵۱ درصد کاهش یافت. سرعت واقعی دستگاه فزیکی به شبکه و دستگاه بستگی دارد.

## Measurements

Isolated temporary file-backed SQLite, real Django background thread and database backup, simulated pyzk terminal, 100 eligible employees with two fingerprints each. The first run had one existing employee and 99 new employees. A repeat used the same local records. The mixed fixture added one ambiguous user who was excluded from every template request. The single-slot stub requested a 2 ms delay per call. Other terminal calls had no artificial delay. No physical terminal or production database was used.

Each cell shows baseline → optimized. Worker time includes backup, connection, validation, storage and disconnect. End-to-end time includes waiting for the final HTTP poll. These are individual observed runs, not guarantees or statistical averages.

| Scenario | Worker seconds | Reduction | End-to-end seconds | Connections | Device API calls | SQL executions | HTTP requests |
|---|---:|---:|---:|---:|---:|---:|---:|
| Fully authorized, first | 3.361 → 0.792 | 76.4% | 3.704 → 1.554 | 1 → 1 | 9 → 9 | 4,582 → 1,861 | 5 → 2 |
| Fully authorized, repeat | 2.454 → 0.365 | 85.1% | 2.753 → 1.531 | 1 → 1 | 9 → 9 | 3,578 → 832 | 4 → 2 |
| Mixed, first | 8.263 → 4.071 | 50.7% | 9.195 → 4.565 | 1 → 1 | 2,007 → 1,207 | 5,018 → 2,076 | 11 → 4 |
| Mixed, repeat | 7.764 → 3.734 | 51.9% | 8.197 → 4.540 | 1 → 1 | 2,007 → 1,207 | 4,014 → 1,047 | 10 → 4 |

Counts use Django test client POSTs from start through final status, with 900 ms then 1,500 ms between responses and the next poll. Opening the picker is separate. The transfer tab also does a separate read-only connection and count on selection, then closes it while the operator chooses a department. SQL counts cover Django CursorWrapper.execute calls on both threads including transaction and savepoint statements. They exclude setup, internal SQLite backup operations and executemany. Device API calls exclude connect and disconnect and count four serial checks, two roster reads, one algorithm read and either two directory reads or individual slot calls. SDK calls may involve multiple packets and retries.

### First-run timing breakdown in seconds

| Instrumented operation | Fully authorized | Mixed |
|---|---:|---:|
| Backup | 0.013 → 0.013 | 0.014 → 0.011 |
| Simulated connect and user reads | <0.001 → <0.001 | <0.001 → <0.001 |
| Roster matching | 0.012 → 0.014 | 0.019 → 0.011 |
| Fingerprint collection and verification reads | 0.003 → 0.003 | 5.423 → 3.331 |
| Per-employee persistence including encryption and verification | 3.067 → 0.529 | 2.534 → 0.490 |
| Fingerprint saving including encryption and readback | 0.674 → 0.202 | 0.586 → 0.190 |
| Encryption key configuration and check | 0.360 → 0.029 | 0.076 → 0.025 |
| SQL execution | 0.497 → 0.169 | 0.568 → 0.248 |

Timings overlap. Key initialization moved outside the employee loop. Cold imports, host scheduling and polling affect the results. No isolated AES throughput claim is implied.

## Integrity and limitations

- One background job, one locked terminal session and one independent verification pass. No parallel device commands. Status reads never start work. The client awaits each response before scheduling another poll.
- Full access permits two bulk directory reads. Mixed access requires checking slots 0–9 for each authorized UID. Each observed template must match the second read. The 100 eligible users retained 200 templates in both scenarios. Selective results remain partial and cannot be restored automatically. The installed pyzk single-slot method can retry three times and does not reliably report original validity. An empty slot is not proof that a template never existed.
- Employee identity, terminal identity, permissions, key validity and authenticated decryption remain required. Writes use 16-person transactions with per-person and per-template savepoints. Existing employee and enrollment signals are retained, with local membership reconciliation grouped by transaction. Existing job, enrollment and template foreign keys and unique indexes cover these lookups. No schema change.
- Stage counts measure completed checks. Overall employee counts include skipped outcomes. Estimated time appears only after observed saving throughput is available. K50 latency, packet loss, firmware, mixed authorization, backup size and disk speed will affect real timing.
