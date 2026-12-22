from django.http import HttpResponse
from django.db.models import Count, OuterRef, Q
from django.db.models.functions import Coalesce
from django.shortcuts import render, redirect
from .models import BranchAssignment, Device, APIUser, LocalIP
from zk import ZK
from zk.exception import ZKErrorConnection, ZKErrorResponse, ZKNetworkError
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from django.http import JsonResponse
from django.utils import timezone

conn = None
attendance_logs = None
KABUL_TIMEZONE = ZoneInfo("Asia/Kabul")
DEVICE_PORT = 4370


def _format_device_error(error):
    if isinstance(error, ZKNetworkError):
        return f"Device offline or network timeout: {str(error)}"
    if isinstance(error, ZKErrorConnection):
        return f"Connection failure: {str(error)}"
    if isinstance(error, ZKErrorResponse):
        if "Unauthenticated" in str(error):
            return f"Authentication failure: {str(error)}"
        return f"Device response error: {str(error)}"
    return f"Unexpected error: {str(error)}"


def _as_kabul_aware(value):
    if timezone.is_naive(value):
        return timezone.make_aware(value, KABUL_TIMEZONE)
    return value.astimezone(KABUL_TIMEZONE)


def _fetch_attendance_logs(device, start_date, end_date, active_conn=None):
    device_conn = active_conn
    created_connection = False
    device_disabled = False
    start_date = _as_kabul_aware(start_date)
    end_date = _as_kabul_aware(end_date)
    exclusive_end_date = end_date + timedelta(days=1)

    try:
        if device_conn is None:
            zk = ZK(device.ip, port=4370, password=device.password, timeout=15)
            device_conn = zk.connect()
            created_connection = True

        device_conn.disable_device()
        device_disabled = True
        attendance_logs = device_conn.get_attendance()

        return [
            {
                "user_id": log.user_id,
                "timestamp": log.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                "punch": log.punch
            }
            for log in attendance_logs if start_date <= _as_kabul_aware(log.timestamp) < exclusive_end_date
        ]
    finally:
        if device_conn and device_disabled:
            try:
                device_conn.enable_device()
            except Exception:
                pass
        if device_conn and created_connection:
            try:
                device_conn.disconnect()
            except Exception:
                pass


def _connect_to_device(device, *, timeout=15, transport=None):
    options = {}
    if transport:
        options = {"ommit_ping": True, "force_udp": transport == "udp"}
    zk = ZK(device.ip, port=DEVICE_PORT, password=device.password, timeout=timeout, **options)
    if transport == "tcp":
        # The caller has already probed the port with its own bounded timeout.
        zk.helper.test_tcp = lambda: 0
    try:
        return zk.connect()
    except Exception:
        sock = getattr(zk, "_ZK__sock", None)
        if sock is not None:
            sock.close()
        raise


def index(request):
    if not request.user.is_authenticated:
        return redirect(f"{'/admin'}?next={request.path}")

    devices_list = Device.objects.select_related("branch").order_by("branch__branch_name", "branch_id", "name", "pk")
    if request.user.has_perms(("attendance.view_employee", "attendance.view_deviceenrollment")):
        local_counts = BranchAssignment.objects.filter(device_id=OuterRef("pk"), active=True).values(
            "device_id"
        ).annotate(total=Count("pk")).values("total")
        devices_list = devices_list.annotate(
            employee_count=Count("enrollments__employee_id", filter=Q(enrollments__active=True), distinct=True)
            + Coalesce(local_counts, 0)
        )
    api_user = APIUser.objects.first()
    localIP = LocalIP.objects.first()
    context = {
        "device_list": devices_list,
        "api_user": api_user,
        "localIP": localIP,
        "today": timezone.localdate(),
    }
    return render(request, "index.html", context)


def device_details(request, device_id):
    from . import roles
    from .role_sync import synchronizing
    from .role_access import scoped_employees
    from .models import Employee

    try:
        device = Device.objects.get(id=device_id)
        api_user = APIUser.objects.first()
        localIP = LocalIP.objects.first()
        context = {
            "device": device,
            "api_user": api_user,
            "localIP": localIP,
            "today": timezone.localdate(),
        }
        if request.user.has_perms(("attendance.view_employee", "attendance.view_deviceenrollment",
                                   "attendance.view_device")) and roles.device_access(request.user, device):
            employees = scoped_employees(request.user, Employee.objects.all())
            rows = device.enrollments.filter(employee__in=employees).select_related(
                "employee__terminal_profile",
            ).prefetch_related("role_events")
            syncing = synchronizing(device.pk)
            for row in rows:
                roles.describe_assignment(row, roles.role_for(row.employee))
                if syncing:
                    row.sync_status = "Synchronizing"
            context["role_rows"] = rows
        if request.user.is_superuser:
            from .models import FingerprintSync
            context["backup"] = getattr(device, "fingerprint_sync", None) or FingerprintSync(device=device)
        return render(request, "device-details.html", context)
    except Device.DoesNotExist:
        return HttpResponse("Device not found", status=404)


def connect(request):
    global conn
    from .fingerprint_device import DeviceBusy, exclusive_device
    from .transfer_devices import Conflict, locked

    try:
        device_id = request.POST.get('device')
        device = Device.objects.get(id=device_id)
        with exclusive_device(f"attendance-{device.pk}"), locked(device):
            conn = _connect_to_device(device)
            conn._attendflow_device_pk = device.pk
        return JsonResponse({
            'is_connected': conn.is_connect,
            'device_id': device.id,
            'success': True,
            'message': 'Device connected successfully.'
        })
    except (DeviceBusy, Conflict):
        return JsonResponse({"success": False, "message": "Another terminal operation is in progress."}, status=409)
    except Device.DoesNotExist:
        return JsonResponse({
            'device_id': request.POST.get('device'),
            'success': False,
            'message': 'Device not found.',
            'error': 'Device not found.'
        }, status=404)
    except Exception as e:
        message = _format_device_error(e)
        return JsonResponse({
            'device_id': request.POST.get('device'),
            'success': False,
            'message': message,
            'error': message
        }, status=500)


def check_connection(request):
    from .fingerprint_device import DeviceBusy, exclusive_device
    from .transfer_devices import Conflict, locked

    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed."}, status=405)
    if not request.user.is_authenticated or not request.user.has_perm("attendance.view_device"):
        return JsonResponse({"message": "Device permission required."}, status=403)
    key = request.POST.get("device")
    try:
        device = Device.objects.get(pk=key)
        with exclusive_device(f"attendance-{device.pk}"), locked(device):
            device_conn = _connect_to_device(device)
            try:
                return JsonResponse({"device_id": device.pk, "success": True, "status": "Connected",
                                     "message": "Device connected successfully."})
            finally:
                try:
                    device_conn.disconnect()
                except Exception:
                    pass
    except (ValueError, Device.DoesNotExist):
        return JsonResponse({"success": False, "message": "Device not found."}, status=404)
    except (DeviceBusy, Conflict):
        state, message = "Busy", "Another terminal operation is in progress. Please retry."
    except (ZKNetworkError, OSError):
        state, message = "Offline", "Terminal unreachable. Check power, IP and network."
    except ZKErrorConnection:
        state, message = "Disconnected", "Connection closed by the terminal."
    except Exception:
        state, message = "Failed", "Connection failed. Check device authentication and settings."
    return JsonResponse({"device_id": key, "success": False, "status": state, "message": message}, status=503)


def fetch_attendance(request):
    from .fingerprint_device import exclusive_device

    global conn
    if request.method != "POST":
        return JsonResponse({"error": "Invalid request method. Only POST is allowed."}, status=405)

    device_id = request.POST.get('device')
    try:
        start_date = datetime.strptime(request.POST.get('start_date'), '%Y-%m-%d')
        end_date = datetime.strptime(request.POST.get('end_date'), '%Y-%m-%d')
        today = timezone.localdate()

        if start_date.date() > today or end_date.date() > today:
            return JsonResponse({
                "status": "failed",
                "success": False,
                "failed": True,
                "message": "Future dates are not allowed.",
                "device_id": int(device_id) if device_id else None,
                "error": "Future dates are not allowed."
            }, status=400)

        if device_id:
            device = Device.objects.get(id=device_id)
            with exclusive_device(f"attendance-{device.pk}", wait=True):
                filtered_logs = _fetch_attendance_logs(device, start_date, end_date)
        else:
            if conn is None:
                return JsonResponse({
                    "status": "failed",
                    "success": False,
                    "failed": True,
                    "message": "Device is not connected. Please connect first.",
                    "device_id": None,
                    "error": "Device is not connected. Please connect first."
                }, status=500)
            active = conn
            with exclusive_device(f"attendance-{active._attendflow_device_pk}", wait=True):
                filtered_logs = _fetch_attendance_logs(None, start_date, end_date, active)

        return JsonResponse({
            "status": "success",
            "success": True,
            "failed": False,
            "message": "Attendance logs fetched successfully.",
            "device_id": int(device_id) if device_id else None,
            "attendance_logs": filtered_logs
        }, safe=False)

    except Device.DoesNotExist:
        return JsonResponse({
            "status": "failed",
            "success": False,
            "failed": True,
            "message": "Device not found.",
            "device_id": int(device_id) if device_id else None,
            "error": "Device not found."
        }, status=404)

    except Exception as e:
        message = _format_device_error(e)
        return JsonResponse({
            "status": "failed",
            "success": False,
            "failed": True,
            "message": message,
            "device_id": int(device_id) if device_id else None,
            "error": message
        }, status=500)

    finally:
        if conn and not device_id:
            try:
                conn.disconnect()
            except Exception:
                pass
            conn = None
