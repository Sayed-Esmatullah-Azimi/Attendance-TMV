import json
from datetime import datetime, time, timedelta
from time import sleep
from urllib import error, request
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand
from django.utils import timezone

from attendance.models import APIUser, AutoFetchDeviceLog, AutoFetchDeviceStatus, AutoFetchLog, AutoFetchSchedule, Device
from attendance.views import _connect_to_device, _fetch_attendance_logs, _format_device_error
from attendance.fingerprint_device import exclusive_device


CMS_TOKEN_URL = "https://cms.afganturkmaarif.org/api/token"
CMS_STORE_LOGS_URL = "https://cms.afganturkmaarif.org/api/store/logs/"
AUTO_FETCH_RETRY_COUNT = 1
AUTO_FETCH_RETRY_DELAY_SECONDS = 1
KABUL_TIMEZONE = ZoneInfo("Asia/Kabul")


class Command(BaseCommand):
    SYSTEM_SCHEDULE_NAME = "System Auto Fetch"
    help = "Automatically fetch attendance for yesterday and today when called by Windows Task Scheduler."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the automatic fetch date range and device count without connecting to devices or updating logs.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        schedule = self._get_system_schedule(create=not dry_run)
        fetch_start_date, fetch_end_date = self._get_safe_fetch_date_range()
        run_name = schedule.name if schedule else self.SYSTEM_SCHEDULE_NAME

        if dry_run:
            device_count = Device.objects.count()
            kabul_now = self._kabul_now()
            self.stdout.write(self.style.SUCCESS(
                f"[DRY RUN] {run_name}: Kabul time {kabul_now:%Y-%m-%d %H:%M}; "
                f"would fetch {fetch_start_date:%Y-%m-%d} to {fetch_end_date:%Y-%m-%d} "
                f"for {device_count} device(s)."
            ))
            return

        self._run_schedule(schedule, self._kabul_now(), fetch_start_date, fetch_end_date)

    def _get_system_schedule(self, create=True):
        schedule = AutoFetchSchedule.objects.filter(name=self.SYSTEM_SCHEDULE_NAME).order_by("id").first()
        if schedule or not create:
            return schedule
        return AutoFetchSchedule.objects.create(
            name=self.SYSTEM_SCHEDULE_NAME,
            start_time=time(0, 0),
            end_time=time(23, 59),
            fetch_start_date=self._kabul_today() - timedelta(days=1),
            fetch_end_date=self._kabul_today(),
            interval_minutes=5,
            is_active=True,
        )

    def _run_schedule(self, schedule, started_at, fetch_start_date, fetch_end_date):
        self.stdout.write(self.style.WARNING(
            f"{schedule.name}: running auto fetch at {started_at:%Y-%m-%d %H:%M} Kabul Time."
        ))
        schedule.last_status = AutoFetchSchedule.STATUS_RUNNING
        schedule.last_message = "Auto fetch is running."
        schedule.save(update_fields=["last_status", "last_message", "updated_at"])

        log = AutoFetchLog.objects.create(
            schedule=schedule,
            started_at=started_at,
            status=AutoFetchSchedule.STATUS_RUNNING,
            message="Auto fetch is running.",
            fetch_start_date=fetch_start_date.date(),
            fetch_end_date=fetch_end_date.date(),
        )

        devices = list(Device.objects.all())
        api_user = APIUser.objects.first()
        token = None
        token_error = None

        if api_user:
            try:
                token = self._get_cms_token(api_user)
            except Exception as exc:
                token_error = f"CMS authentication failed: {exc}"
                self.stderr.write(token_error)
        else:
            token_error = "CMS API user is not configured; fetched logs were not synced to CMS."

        details = []
        results = {}
        failed_devices = []

        for device in devices:
            result = self._run_device_attempt(
                log=log,
                schedule=schedule,
                device=device,
                attempt_number=1,
                fetch_start_date=fetch_start_date,
                fetch_end_date=fetch_end_date,
                token=token,
                token_error=token_error,
            )
            results[device.id] = result
            if not result["success"]:
                failed_devices.append(device)

        retry_success_count = 0
        for retry_round in range(1, AUTO_FETCH_RETRY_COUNT + 1):
            if not failed_devices:
                break
            sleep(AUTO_FETCH_RETRY_DELAY_SECONDS)
            self.stdout.write(self.style.WARNING(f"{schedule.name}: retry round {retry_round} for {len(failed_devices)} failed devices."))

            retry_failed_devices = []
            for device in failed_devices:
                result = self._run_device_attempt(
                    log=log,
                    schedule=schedule,
                    device=device,
                    attempt_number=retry_round + 1,
                    fetch_start_date=fetch_start_date,
                    fetch_end_date=fetch_end_date,
                    token=token,
                    token_error=token_error,
                    is_retry=True,
                )
                previous_result = results.get(device.id, {})
                result["previous_message"] = previous_result.get("message", "")
                results[device.id] = result
                if result["success"]:
                    retry_success_count += 1
                else:
                    retry_failed_devices.append(device)
            failed_devices = retry_failed_devices

        success_count = sum(1 for result in results.values() if result["success"])
        failed_count = len(devices) - success_count
        details = [
            {
                "device_id": result["device_id"],
                "device_name": result["device_name"],
                "status": result["status"],
                "message": result["message"],
                "fetched_logs": result["fetched_logs"],
                "attempts": result["attempt_number"],
                "fetch_start_date": fetch_start_date.strftime("%Y-%m-%d"),
                "fetch_end_date": fetch_end_date.strftime("%Y-%m-%d"),
            }
            for result in results.values()
        ]

        status = AutoFetchSchedule.STATUS_SUCCESS if failed_count == 0 else AutoFetchSchedule.STATUS_FAILED
        if not devices:
            status = AutoFetchSchedule.STATUS_SKIPPED

        finished_at = self._kabul_now()
        message = (
            f"{success_count} devices fetched successfully, {failed_count} failed. "
            f"Fetch range: {fetch_start_date:%Y-%m-%d} to {fetch_end_date:%Y-%m-%d}. "
            f"Retry successes: {retry_success_count}. "
            f"Finished at {finished_at:%Y-%m-%d %H:%M} Kabul Time."
        )
        if token_error and not token:
            message = f"{message} {token_error}"
        if not devices:
            message = "Skipped: no devices are configured."

        schedule.last_run_at = finished_at
        schedule.last_status = status
        schedule.last_message = message
        schedule.save(update_fields=["last_run_at", "last_status", "last_message", "updated_at"])

        log.finished_at = finished_at
        log.status = status
        log.total_devices = len(devices)
        log.success_count = success_count
        log.failed_count = failed_count
        log.retry_success_count = retry_success_count
        log.message = message
        log.details = details
        log.save()

        if status == AutoFetchSchedule.STATUS_SUCCESS:
            self.stdout.write(self.style.SUCCESS(f"{schedule.name}: {message}"))
        elif status == AutoFetchSchedule.STATUS_SKIPPED:
            self.stdout.write(f"{schedule.name}: {message}")
        else:
            self.stderr.write(f"{schedule.name}: {message}")

    def _get_safe_fetch_date_range(self):
        today = self._kabul_today()
        start_date = today - timedelta(days=1)
        end_date = today

        return (
            datetime.combine(start_date, datetime.min.time(), tzinfo=KABUL_TIMEZONE),
            datetime.combine(end_date, datetime.min.time(), tzinfo=KABUL_TIMEZONE),
        )

    def _kabul_now(self):
        return timezone.now().astimezone(KABUL_TIMEZONE)

    def _kabul_today(self):
        return self._kabul_now().date()

    def _run_device_attempt(self, log, schedule, device, *args, **kwargs):
        with exclusive_device(f"attendance-{device.pk}", wait=True):
            return self._fetch_device_attempt(log, schedule, device, *args, **kwargs)

    def _fetch_device_attempt(
        self,
        log,
        schedule,
        device,
        attempt_number,
        fetch_start_date,
        fetch_end_date,
        token,
        token_error,
        is_retry=False,
    ):
        detail = {
            "device_id": device.id,
            "device_name": device.name,
            "success": False,
            "status": AutoFetchDeviceLog.STATUS_FAILED,
            "message": "",
            "fetched_logs": 0,
            "attempt_number": attempt_number,
        }
        device_conn = None
        connect_started_at = None
        fetch_started_at = None

        try:
            connect_started_at = self._kabul_now()
            self._update_device_status(
                device=device,
                schedule=schedule,
                connection_status=AutoFetchDeviceStatus.STATUS_CONNECTING,
                fetch_status=AutoFetchDeviceStatus.STATUS_PENDING,
                disconnect_status=AutoFetchDeviceStatus.STATUS_PENDING,
                final_status=AutoFetchDeviceStatus.STATUS_CONNECTING,
                last_attempt_at=connect_started_at,
                last_error_message="",
                records_fetched_count=0,
                attempt_count=attempt_number,
            )
            device_conn = _connect_to_device(device)
            self._update_device_status(
                device=device,
                schedule=schedule,
                connection_status=AutoFetchDeviceStatus.STATUS_CONNECTED,
                final_status=AutoFetchDeviceStatus.STATUS_CONNECTED,
                attempt_count=attempt_number,
            )
            self._create_device_log(
                run_log=log,
                schedule=schedule,
                device=device,
                action_type=AutoFetchDeviceLog.ACTION_CONNECT,
                started_at=connect_started_at,
                status=AutoFetchDeviceLog.STATUS_SUCCESS,
                message=f"Attempt {attempt_number}: device connected successfully.",
                attempt_number=attempt_number,
                fetch_start_date=fetch_start_date.date(),
                fetch_end_date=fetch_end_date.date(),
            )

            fetch_started_at = self._kabul_now()
            self._update_device_status(
                device=device,
                schedule=schedule,
                fetch_status=AutoFetchDeviceStatus.STATUS_FETCHING,
                final_status=AutoFetchDeviceStatus.STATUS_FETCHING,
                attempt_count=attempt_number,
            )
            attendance_logs = _fetch_attendance_logs(device, fetch_start_date, fetch_end_date, device_conn)
            detail["fetched_logs"] = len(attendance_logs)

            if not token:
                message = token_error or "CMS API token is unavailable."
                detail["message"] = message
                detail["status"] = AutoFetchDeviceLog.STATUS_CMS_ERROR
                self._update_device_status(
                    device=device,
                    schedule=schedule,
                    fetch_status=AutoFetchDeviceStatus.STATUS_FAILED,
                    final_status=AutoFetchDeviceStatus.STATUS_FAILED,
                    last_error_message=message,
                    records_fetched_count=len(attendance_logs),
                    attempt_count=attempt_number,
                )
                self._create_device_log(
                    run_log=log,
                    schedule=schedule,
                    device=device,
                    action_type=AutoFetchDeviceLog.ACTION_FETCH,
                    started_at=fetch_started_at,
                    status=AutoFetchDeviceLog.STATUS_CMS_ERROR,
                    message=f"Attempt {attempt_number}: {message}",
                    error_detail=message,
                    records_fetched_count=len(attendance_logs),
                    cms_status="CMS Error",
                    attempt_number=attempt_number,
                    fetch_start_date=fetch_start_date.date(),
                    fetch_end_date=fetch_end_date.date(),
                )
                self.stderr.write(f"{device.name}: {message}")
                return detail

            try:
                self._send_logs_to_cms(token, attendance_logs, fetch_start_date.date(), fetch_end_date.date(), device.name)
            except Exception as exc:
                cms_message = f"CMS sync failed: {exc}"
                detail["message"] = cms_message
                detail["status"] = AutoFetchDeviceLog.STATUS_CMS_ERROR
                self._update_device_status(
                    device=device,
                    schedule=schedule,
                    fetch_status=AutoFetchDeviceStatus.STATUS_FAILED,
                    final_status=AutoFetchDeviceStatus.STATUS_FAILED,
                    last_error_message=cms_message,
                    records_fetched_count=len(attendance_logs),
                    attempt_count=attempt_number,
                )
                self._create_device_log(
                    run_log=log,
                    schedule=schedule,
                    device=device,
                    action_type=AutoFetchDeviceLog.ACTION_FETCH,
                    started_at=fetch_started_at,
                    status=AutoFetchDeviceLog.STATUS_CMS_ERROR,
                    message=f"Attempt {attempt_number}: {cms_message}",
                    error_detail=str(exc),
                    records_fetched_count=len(attendance_logs),
                    cms_status="CMS Error",
                    attempt_number=attempt_number,
                    fetch_start_date=fetch_start_date.date(),
                    fetch_end_date=fetch_end_date.date(),
                )
                self.stderr.write(f"{device.name}: {cms_message}")
                return detail

            detail["success"] = True
            detail["status"] = AutoFetchDeviceLog.STATUS_SUCCESS_AFTER_RETRY if is_retry else AutoFetchDeviceLog.STATUS_SUCCESS
            detail["message"] = (
                f"Fetched and synced {len(attendance_logs)} logs after retry."
                if is_retry
                else f"Fetched and synced {len(attendance_logs)} logs."
            )
            self._update_device_status(
                device=device,
                schedule=schedule,
                fetch_status=AutoFetchDeviceStatus.STATUS_FETCHED,
                final_status=AutoFetchDeviceStatus.STATUS_FETCHED,
                last_success_at=self._kabul_now(),
                last_error_message="",
                records_fetched_count=len(attendance_logs),
                attempt_count=attempt_number,
            )
            self._create_device_log(
                run_log=log,
                schedule=schedule,
                device=device,
                action_type=AutoFetchDeviceLog.ACTION_FETCH,
                started_at=fetch_started_at,
                status=detail["status"],
                message=f"Attempt {attempt_number}: {detail['message']}",
                records_fetched_count=len(attendance_logs),
                cms_status="Synced",
                attempt_number=attempt_number,
                fetch_start_date=fetch_start_date.date(),
                fetch_end_date=fetch_end_date.date(),
            )
            self.stdout.write(self.style.SUCCESS(f"{device.name}: {detail['message']}"))
            return detail
        except Exception as exc:
            message = _format_device_error(exc)
            status = self._device_log_status_for_error(message)
            display_status = self._device_status_for_error(message)
            if is_retry and status == AutoFetchDeviceLog.STATUS_FAILED:
                status = AutoFetchDeviceLog.STATUS_FAILED_AFTER_RETRY
            detail["status"] = status
            detail["message"] = message
            action_type = AutoFetchDeviceLog.ACTION_CONNECT if device_conn is None else AutoFetchDeviceLog.ACTION_FETCH
            self._update_device_status(
                device=device,
                schedule=schedule,
                connection_status=display_status if action_type == AutoFetchDeviceLog.ACTION_CONNECT else AutoFetchDeviceStatus.STATUS_CONNECTED,
                fetch_status=display_status if action_type == AutoFetchDeviceLog.ACTION_FETCH else AutoFetchDeviceStatus.STATUS_SKIPPED,
                disconnect_status=AutoFetchDeviceStatus.STATUS_SKIPPED if device_conn is None else AutoFetchDeviceStatus.STATUS_PENDING,
                final_status=display_status,
                last_error_message=message,
                attempt_count=attempt_number,
            )
            self._create_device_log(
                run_log=log,
                schedule=schedule,
                device=device,
                action_type=action_type,
                started_at=(connect_started_at or self._kabul_now()) if action_type == AutoFetchDeviceLog.ACTION_CONNECT else (fetch_started_at or self._kabul_now()),
                status=status,
                message=f"Attempt {attempt_number}: {message}",
                error_detail=str(exc),
                attempt_number=attempt_number,
                fetch_start_date=fetch_start_date.date(),
                fetch_end_date=fetch_end_date.date(),
            )
            if action_type == AutoFetchDeviceLog.ACTION_CONNECT:
                self._create_device_log(
                    run_log=log,
                    schedule=schedule,
                    device=device,
                    action_type=AutoFetchDeviceLog.ACTION_FETCH,
                    started_at=self._kabul_now(),
                    status=AutoFetchDeviceLog.STATUS_SKIPPED,
                    message=f"Attempt {attempt_number}: skipped because device connection failed.",
                    error_detail=message,
                    attempt_number=attempt_number,
                    fetch_start_date=fetch_start_date.date(),
                    fetch_end_date=fetch_end_date.date(),
                )
            self.stderr.write(f"{device.name}: {message}")
            return detail
        finally:
            if device_conn:
                try:
                    device_conn.disconnect()
                    self._update_device_status(
                        device=device,
                        schedule=schedule,
                        disconnect_status=AutoFetchDeviceStatus.STATUS_DISCONNECTED,
                        attempt_count=attempt_number,
                    )
                except Exception:
                    self._update_device_status(
                        device=device,
                        schedule=schedule,
                        disconnect_status=AutoFetchDeviceStatus.STATUS_FAILED,
                        final_status=AutoFetchDeviceStatus.STATUS_FAILED,
                        last_error_message="Device disconnect failed.",
                        attempt_count=attempt_number,
                    )
            else:
                self._update_device_status(
                    device=device,
                    schedule=schedule,
                    disconnect_status=AutoFetchDeviceStatus.STATUS_SKIPPED,
                    attempt_count=attempt_number,
                )

    def _get_cms_token(self, api_user):
        payload = json.dumps({
            "email": api_user.username,
            "password": api_user.password,
        }).encode("utf-8")
        req = request.Request(
            CMS_TOKEN_URL,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with request.urlopen(req, timeout=30) as response:
            return response.read().decode("utf-8")

    def _send_logs_to_cms(self, token, attendance_logs, start_date, end_date, branch):
        payload = json.dumps({
            "attendance_logs": attendance_logs,
            "start_date": start_date.strftime("%Y-%m-%d"),
            "end_date": end_date.strftime("%Y-%m-%d"),
            "branch": branch,
        }).encode("utf-8")
        req = request.Request(
            CMS_STORE_LOGS_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=60) as response:
                response.read()
        except error.HTTPError as exc:
            raise RuntimeError(f"CMS sync failed with status {exc.code}") from exc

    def _update_device_status(
        self,
        device,
        schedule,
        connection_status=None,
        fetch_status=None,
        disconnect_status=None,
        final_status=None,
        last_attempt_at=None,
        last_success_at=None,
        last_error_message=None,
        records_fetched_count=None,
        attempt_count=None,
    ):
        defaults = {
            "schedule": schedule,
            "device_name_snapshot": device.name,
            "device_ip_snapshot": device.ip,
        }
        optional_values = {
            "connection_status": connection_status,
            "fetch_status": fetch_status,
            "disconnect_status": disconnect_status,
            "final_status": final_status,
            "last_attempt_at": last_attempt_at,
            "last_success_at": last_success_at,
            "last_error_message": last_error_message,
            "records_fetched_count": records_fetched_count,
            "attempt_count": attempt_count,
        }
        defaults.update({key: value for key, value in optional_values.items() if value is not None})

        return AutoFetchDeviceStatus.objects.update_or_create(
            device=device,
            defaults=defaults,
        )

    def _create_device_log(
        self,
        run_log,
        schedule,
        device,
        action_type,
        started_at,
        status,
        message,
        error_detail="",
        records_fetched_count=0,
        cms_status="",
        attempt_number=1,
        fetch_start_date=None,
        fetch_end_date=None,
    ):
        finished_at = self._kabul_now()
        duration = (finished_at - started_at).total_seconds()
        return AutoFetchDeviceLog.objects.create(
            run_log=run_log,
            schedule=schedule,
            device=device,
            device_name_snapshot=device.name,
            device_ip_snapshot=device.ip,
            action_type=action_type,
            fetch_start_date=fetch_start_date,
            fetch_end_date=fetch_end_date,
            attempt_number=attempt_number,
            started_at=started_at,
            finished_at=finished_at,
            status=status,
            message=message,
            error_detail=error_detail,
            records_fetched_count=records_fetched_count,
            cms_status=cms_status,
            duration_seconds=duration,
        )

    def _device_log_status_for_error(self, message):
        lowered = message.lower()
        if "timeout" in lowered or "timed out" in lowered:
            return AutoFetchDeviceLog.STATUS_TIMEOUT
        if "cms" in lowered:
            return AutoFetchDeviceLog.STATUS_CMS_ERROR
        return AutoFetchDeviceLog.STATUS_FAILED

    def _device_status_for_error(self, message):
        lowered = message.lower()
        if "timeout" in lowered or "timed out" in lowered:
            return AutoFetchDeviceStatus.STATUS_TIMEOUT
        return AutoFetchDeviceStatus.STATUS_FAILED
