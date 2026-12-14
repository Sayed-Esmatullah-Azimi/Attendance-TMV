from zoneinfo import ZoneInfo

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from .models import Question
from zk import ZK
from attendance.management.commands.auto_fetch_attendance import Command as AutoFetchCommand
from attendance.models import APIUser, AutoFetchDeviceLog, AutoFetchDeviceStatus, AutoFetchLog, AutoFetchSchedule, Device

conn = None
KABUL_TIMEZONE = ZoneInfo("Asia/Kabul")


def _kabul_now():
    return timezone.now().astimezone(KABUL_TIMEZONE)


def _kabul_today():
    return _kabul_now().date()


def _kabul_localtime(value):
    return timezone.localtime(value, KABUL_TIMEZONE)


def _title_status(status):
    return status.replace("_", " ").title()


def _final_status_label(status):
    if status == AutoFetchDeviceStatus.STATUS_FETCHED:
        return "Success"
    return _title_status(status)


def _status_actions(status):
    running_statuses = {
        AutoFetchDeviceStatus.STATUS_CONNECTING,
        AutoFetchDeviceStatus.STATUS_FETCHING,
    }
    failed_statuses = {
        AutoFetchDeviceStatus.STATUS_FAILED,
        AutoFetchDeviceStatus.STATUS_TIMEOUT,
    }

    is_running = status.final_status in running_statuses
    can_retry_again = (
        status.connection_status in failed_statuses
        or status.fetch_status in failed_statuses
        or status.final_status in failed_statuses
    )
    return can_retry_again and not is_running, is_running


def _status_payload(status, message="", success=True):
    can_retry_again, is_running = _status_actions(status)
    return {
        "success": success,
        "device_id": status.device_id,
        "connection_status": status.connection_status,
        "connection_label": _title_status(status.connection_status),
        "fetch_status": status.fetch_status,
        "fetch_label": _title_status(status.fetch_status),
        "disconnect_status": status.disconnect_status,
        "disconnect_label": _title_status(status.disconnect_status),
        "final_status": status.final_status,
        "final_label": _final_status_label(status.final_status),
        "last_attempt_at": _kabul_localtime(status.last_attempt_at).strftime("%Y-%m-%d %H:%M:%S") if status.last_attempt_at else "Not run yet",
        "last_attempt_date": _kabul_localtime(status.last_attempt_at).strftime("%Y-%m-%d") if status.last_attempt_at else "",
        "last_attempt_time": _kabul_localtime(status.last_attempt_at).strftime("%H:%M:%S") if status.last_attempt_at else "",
        "last_success_at": _kabul_localtime(status.last_success_at).strftime("%Y-%m-%d %H:%M:%S") if status.last_success_at else "",
        "last_success_date": _kabul_localtime(status.last_success_at).strftime("%Y-%m-%d") if status.last_success_at else "",
        "last_success_time": _kabul_localtime(status.last_success_at).strftime("%H:%M:%S") if status.last_success_at else "",
        "records_fetched_count": status.records_fetched_count,
        "message": status.last_error_message or message or "Ready for next scheduled run.",
        "can_retry_again": can_retry_again,
        "is_running": is_running,
    }


def _latest_auto_fetch_log(schedule, started_at, fetch_start_date, fetch_end_date):
    latest_run = (
        AutoFetchLog.objects.select_related("schedule")
        .filter(device_logs__isnull=False)
        .distinct()
        .first()
        or AutoFetchLog.objects.select_related("schedule").first()
    )
    if latest_run:
        return latest_run

    return AutoFetchLog.objects.create(
        schedule=schedule,
        started_at=started_at,
        finished_at=started_at,
        status=AutoFetchSchedule.STATUS_RUNNING,
        fetch_start_date=fetch_start_date.date(),
        fetch_end_date=fetch_end_date.date(),
        message="Manual retry is running.",
    )


def _refresh_latest_run_after_retry(log, schedule, device, result, fetch_start_date, fetch_end_date):
    statuses = AutoFetchDeviceStatus.objects.all()
    success_count = statuses.filter(final_status=AutoFetchDeviceStatus.STATUS_FETCHED).count()
    failed_count = statuses.filter(final_status__in=[
        AutoFetchDeviceStatus.STATUS_FAILED,
        AutoFetchDeviceStatus.STATUS_TIMEOUT,
    ]).count()
    retry_success_count = log.retry_success_count + (1 if result["success"] else 0)
    finished_at = _kabul_now()
    run_status = AutoFetchSchedule.STATUS_FAILED if failed_count else AutoFetchSchedule.STATUS_SUCCESS
    message = (
        f"Manual Connect & Fetch Again for {device.name} "
        f"{'succeeded' if result['success'] else 'failed'}: {result['message']}"
    )

    details = [detail for detail in (log.details or []) if detail.get("device_id") != device.id]
    details.append({
        "device_id": device.id,
        "device_name": device.name,
        "status": result["status"],
        "message": result["message"],
        "fetched_logs": result["fetched_logs"],
        "attempts": result["attempt_number"],
        "fetch_start_date": fetch_start_date.strftime("%Y-%m-%d"),
        "fetch_end_date": fetch_end_date.strftime("%Y-%m-%d"),
        "manual_retry": True,
    })

    log.schedule = schedule
    log.finished_at = finished_at
    log.status = run_status
    log.fetch_start_date = fetch_start_date.date()
    log.fetch_end_date = fetch_end_date.date()
    log.total_devices = Device.objects.count()
    log.success_count = success_count
    log.failed_count = failed_count
    log.retry_success_count = retry_success_count
    log.message = message
    log.details = details
    log.save()

    schedule.last_run_at = finished_at
    schedule.last_status = run_status
    schedule.last_message = message
    schedule.save(update_fields=["last_run_at", "last_status", "last_message", "updated_at"])

def index(request):
    if not request.user.is_authenticated:
        return redirect(f"{'/admin'}?next={request.path}")

    statuses = AutoFetchDeviceStatus.objects.select_related("schedule", "device").order_by("device_name_snapshot")
    logs = AutoFetchDeviceLog.objects.select_related("schedule", "device", "run_log").order_by("-started_at")
    run_logs = AutoFetchLog.objects.select_related("schedule").order_by("-started_at")
    if hasattr(request, "log_branch"):
        statuses = statuses.filter(device__branch_id=request.log_branch)
        logs = logs.filter(device__branch_id=request.log_branch)
        run_logs = run_logs.none()
    latest_run = run_logs.filter(device_logs__isnull=False).distinct().first() or run_logs.first()

    selected_date = request.GET.get("date", "").strip()
    selected_device = request.GET.get("device", "").strip()
    selected_status = request.GET.get("status", "").strip()
    selected_fetch_start = request.GET.get("fetch_start", "").strip()
    selected_fetch_end = request.GET.get("fetch_end", "").strip()

    if selected_date:
        statuses = statuses.filter(last_attempt_at__date=selected_date)
    if selected_device:
        statuses = statuses.filter(device_id=selected_device)
    if selected_status:
        statuses = statuses.filter(final_status=selected_status)

    status_by_device_id = {status.device_id: status for status in statuses}
    devices = Device.objects.all().order_by("name")
    if hasattr(request, "log_branch"):
        devices = devices.filter(branch_id=request.log_branch)
    status_rows = []
    for device in devices:
        if selected_device and str(device.id) != selected_device:
            continue
        status = status_by_device_id.get(device.id)
        if selected_date and not status:
            continue
        if selected_status and not status:
            continue
        is_running = bool(status and status.final_status in {
            AutoFetchDeviceStatus.STATUS_CONNECTING,
            AutoFetchDeviceStatus.STATUS_FETCHING,
        })
        can_retry_again = bool(status and not is_running and (
            status.connection_status in {
                AutoFetchDeviceStatus.STATUS_FAILED,
                AutoFetchDeviceStatus.STATUS_TIMEOUT,
            }
            or status.fetch_status in {
                AutoFetchDeviceStatus.STATUS_FAILED,
                AutoFetchDeviceStatus.STATUS_TIMEOUT,
            }
            or status.final_status in {
                AutoFetchDeviceStatus.STATUS_FAILED,
                AutoFetchDeviceStatus.STATUS_TIMEOUT,
            }
        ))
        status_rows.append({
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
            "can_retry_again": can_retry_again and not hasattr(request, "log_branch"),
            "is_running": is_running,
        })

    if selected_date:
        logs = logs.filter(started_at__date=selected_date)
    elif latest_run:
        logs = logs.filter(run_log=latest_run)
    if selected_device:
        logs = logs.filter(device_id=selected_device)
    if selected_fetch_start:
        logs = logs.filter(fetch_start_date__gte=selected_fetch_start)
    if selected_fetch_end:
        logs = logs.filter(fetch_end_date__lte=selected_fetch_end)

    logs = list(logs[:250])
    success_count = sum(1 for row in status_rows if row["final_status"] == AutoFetchDeviceStatus.STATUS_FETCHED)
    failed_count = sum(1 for row in status_rows if row["final_status"] in {AutoFetchDeviceStatus.STATUS_FAILED, AutoFetchDeviceStatus.STATUS_TIMEOUT})
    skipped_count = sum(1 for row in status_rows if row["final_status"] == AutoFetchDeviceStatus.STATUS_SKIPPED)
    active_count = sum(1 for row in status_rows if row["final_status"] in {AutoFetchDeviceStatus.STATUS_CONNECTING, AutoFetchDeviceStatus.STATUS_FETCHING})

    context = {
        "status_rows": status_rows,
        "logs": logs,
        "latest_run": latest_run,
        "devices": devices,
        "status_choices": AutoFetchDeviceStatus.STATUS_CHOICES,
        "log_status_choices": AutoFetchDeviceLog.STATUS_CHOICES,
        "selected": {
            "date": selected_date,
            "device": selected_device,
            "status": selected_status,
            "fetch_start": selected_fetch_start,
            "fetch_end": selected_fetch_end,
        },
        "summary": {
            "total": len(logs),
            "device_status_total": len(status_rows),
            "success": success_count,
            "failed": failed_count,
            "skipped": skipped_count,
            "active": active_count,
        },
    }
    return render(request, "polls/index.html", context)

def detail(request, question_id):
    return HttpResponse("You're looking at question %s." % question_id)


def results(request, question_id):
    response = "You're looking at the results of question %s."
    return HttpResponse(response % question_id)


def vote(request, question_id):
    return HttpResponse("You're voting on question %s." % question_id)

def connect(request):
    global conn
    zk = ZK('192.168.12.4', port=4370, password='2022')
    conn = zk.connect()
    return HttpResponse(f'{conn.is_connect}')


@login_required(login_url="/admin/")
@require_POST
def retry_connect_fetch(request, device_id):
    try:
        device = Device.objects.get(id=device_id)
    except Device.DoesNotExist:
        return JsonResponse({"success": False, "message": "Device not found."}, status=404)

    command = AutoFetchCommand()
    schedule = command._get_system_schedule(create=True)
    fetch_start_date, fetch_end_date = command._get_safe_fetch_date_range()
    started_at = _kabul_now()
    log = _latest_auto_fetch_log(schedule, started_at, fetch_start_date, fetch_end_date)
    schedule = log.schedule
    api_user = APIUser.objects.first()
    token = None
    token_error = None

    if api_user:
        try:
            token = command._get_cms_token(api_user)
        except Exception as exc:
            token_error = f"CMS authentication failed: {exc}"
    else:
        token_error = "CMS API user is not configured; fetched logs were not synced to CMS."

    status = AutoFetchDeviceStatus.objects.filter(device=device).first()
    attempt_number = (status.attempt_count if status else 0) + 1
    result = command._run_device_attempt(
        log=log,
        schedule=schedule,
        device=device,
        attempt_number=attempt_number,
        fetch_start_date=fetch_start_date,
        fetch_end_date=fetch_end_date,
        token=token,
        token_error=token_error,
        is_retry=True,
    )
    _refresh_latest_run_after_retry(log, schedule, device, result, fetch_start_date, fetch_end_date)
    status = AutoFetchDeviceStatus.objects.get(device=device)
    payload = _status_payload(status, result["message"], success=result["success"])
    http_status = 200 if result["success"] else 500
    return JsonResponse(payload, status=http_status)
