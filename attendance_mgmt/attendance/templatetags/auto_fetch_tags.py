import sys

from django import template
from django.conf import settings
from django.urls import reverse

from attendance.models import AutoFetchDeviceStatus, AutoFetchLog, Device

register = template.Library()


def _final_status_label(status):
    if status == AutoFetchDeviceStatus.STATUS_FETCHED:
        return "Success"
    return status.replace("_", " ").title()


@register.simple_tag
def auto_fetch_dashboard():
    latest_run = (
        AutoFetchLog.objects.select_related("schedule")
        .filter(device_logs__isnull=False)
        .distinct()
        .first()
        or AutoFetchLog.objects.select_related("schedule").first()
    )
    statuses = AutoFetchDeviceStatus.objects.select_related("schedule", "device")
    status_by_device_id = {status.device_id: status for status in statuses}
    device_statuses = []
    for device in Device.objects.all().order_by("name"):
        status = status_by_device_id.get(device.id)
        device_statuses.append({
            "device": device,
            "status": status,
            "run_name": status.schedule.name if status and status.schedule else "System Auto Fetch",
            "connection_status": status.connection_status if status else AutoFetchDeviceStatus.STATUS_SKIPPED,
            "fetch_status": status.fetch_status if status else AutoFetchDeviceStatus.STATUS_SKIPPED,
            "disconnect_status": status.disconnect_status if status else AutoFetchDeviceStatus.STATUS_SKIPPED,
            "final_status": status.final_status if status else AutoFetchDeviceStatus.STATUS_SKIPPED,
            "final_label": _final_status_label(status.final_status) if status else _final_status_label(AutoFetchDeviceStatus.STATUS_SKIPPED),
            "last_attempt_at": status.last_attempt_at if status else None,
            "last_success_at": status.last_success_at if status else None,
            "records_fetched_count": status.records_fetched_count if status else 0,
            "message": status.last_error_message if status and status.last_error_message else ("Waiting for first scheduled run." if not status else ""),
        })

    device_names = sorted({row["device"].name for row in device_statuses})
    run_counts = {
        "success": sum(1 for row in device_statuses if row["final_status"] == AutoFetchDeviceStatus.STATUS_FETCHED),
        "failed": sum(1 for row in device_statuses if row["final_status"] == AutoFetchDeviceStatus.STATUS_FAILED),
        "skipped": sum(1 for row in device_statuses if row["final_status"] == AutoFetchDeviceStatus.STATUS_SKIPPED),
        "timeout": sum(1 for row in device_statuses if row["final_status"] == AutoFetchDeviceStatus.STATUS_TIMEOUT),
        "active": sum(1 for row in device_statuses if row["final_status"] in {AutoFetchDeviceStatus.STATUS_CONNECTING, AutoFetchDeviceStatus.STATUS_FETCHING}),
        "retry_success": latest_run.retry_success_count if latest_run else 0,
    }
    cms_status = "OK"
    if latest_run and "cms" in latest_run.message.lower():
        cms_status = "CMS Warning"

    return {
        "latest_run": latest_run,
        "device_statuses": device_statuses,
        "device_names": device_names,
        "run_counts": run_counts,
        "cms_status": cms_status,
        "log_url": reverse("admin:attendance_autofetchlog_changelist"),
        "device_log_url": "/polls/",
        "python_executable": sys.executable,
        "manage_py": settings.BASE_DIR / "manage.py",
        "working_directory": settings.BASE_DIR,
    }
