import schedule
import subprocess
import time
import os
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def fetch_attendance():
    print(f"Running: {datetime.now()}")

    try:
        subprocess.run([
            "python",
            "manage.py",
            "auto_fetch_attendance"
        ], cwd=BASE_DIR)

        print("Attendance fetch completed.")

    except Exception as e:
        print(f"Error: {e}")


times = [
    "08:15",
    "09:00",
    "10:30",
    "12:30",
    "13:30",
    "16:30",
    "17:00"
]

for t in times:
    schedule.every().day.at(t).do(fetch_attendance)


print("Attendance Scheduler Started...")

while True:
    schedule.run_pending()
    time.sleep(10)