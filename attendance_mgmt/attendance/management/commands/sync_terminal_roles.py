import time
from threading import Event, Thread
from attendance.fingerprint_backup import serve, sweep

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections
from django.utils import timezone

from attendance.fingerprint_device import DeviceBusy, exclusive_device
from attendance.models import RoleSyncSettings
from attendance.role_sync import poll


class Command(BaseCommand):
    help = "Run automatic role synchronization using Django Admin settings."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=int, help="Override the configured interval for this process.")

    def handle(self, *args, **options):
        interval = options["interval"]
        if interval is not None and not 1 <= interval <= 86400:
            raise CommandError("Interval must be between 1 and 86400 seconds.")
        try:
            with exclusive_device("role-worker"):
                stop = Event()
                if not options["once"]:
                    Thread(target=serve, args=(stop,), daemon=True, name="fingerprint-backup").start()
                try:
                    self.run_worker(options["once"], interval)
                    if options["once"]:
                        sweep()
                finally:
                    stop.set()
                    RoleSyncSettings.objects.filter(pk=1).update(worker_state="Stopped")
        except DeviceBusy:
            self.stdout.write("A role worker is already running.")

    def run_worker(self, once, interval):
        delay = interval or 60
        while True:
            started = time.monotonic()
            close_old_connections()
            try:
                config = RoleSyncSettings.current()
                delay = interval or config.interval
                active = config.enabled and (config.inbound or config.outbound)
                verified = poll(config) if active else False
                now = timezone.now()
                state = {"heartbeat": now, "worker_state": "Running" if active else "Paused"}
                if verified:
                    state["last_success"] = now
                RoleSyncSettings.objects.filter(pk=1).update(**state)
                if once:
                    self.stdout.write("Role check complete." if active else "Automatic synchronization paused.")
            except DeviceBusy:
                self.stdout.write("A role check is already running.")
            except DatabaseError as error:
                if once:
                    raise CommandError("Role database unavailable.") from error
                self.stderr.write("Role database unavailable. Retrying next cycle.")
            if once:
                return
            time.sleep(max(1, delay - (time.monotonic() - started)))
