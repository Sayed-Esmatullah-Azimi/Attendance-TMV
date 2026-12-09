from django.http import HttpResponse
from django.shortcuts import render, redirect
from .models import Device, APIUser, LocalIP
from zk import ZK
from zk.exception import ZKErrorConnection, ZKErrorResponse, ZKNetworkError
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from django.http import JsonResponse
from django.utils import timezone

conn = None
attendance_logs = None
KABUL_TIMEZONE = ZoneInfo("Asia/Kabul")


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


def _connect_to_device(device):
    zk = ZK(device.ip, port=4370, password=device.password, timeout=15)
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

    devices_list = Device.objects.select_related("branch").all()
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
        return render(request, "device-details.html", context)
    except Device.DoesNotExist:
        return HttpResponse("Device not found", status=404)


def connect(request):
    global conn

    try:
        device_id = request.POST.get('device')
        device = Device.objects.get(id=device_id)
        conn = _connect_to_device(device)
        return JsonResponse({
            'is_connected': conn.is_connect,
            'device_id': device.id,
            'success': True,
            'message': 'Device connected successfully.'
        })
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
    if request.method != "POST":
        return JsonResponse({"error": "Invalid request method. Only POST is allowed."}, status=405)

    device_id = request.POST.get('device')
    device_conn = None
    try:
        device = Device.objects.get(id=device_id)
        device_conn = _connect_to_device(device)
        return JsonResponse({
            'device_id': device.id,
            'success': True,
            'message': 'Device connected successfully.'
        })
    except Device.DoesNotExist:
        return JsonResponse({
            'device_id': device_id,
            'success': False,
            'message': 'Device not found.',
            'error': 'Device not found.'
        }, status=404)
    except Exception as e:
        message = _format_device_error(e)
        return JsonResponse({
            'device_id': device_id,
            'success': False,
            'message': message,
            'error': message
        }, status=500)
    finally:
        if device_conn:
            try:
                device_conn.disconnect()
            except Exception:
                pass


def fetch_attendance(request):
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
            filtered_logs = _fetch_attendance_logs(None, start_date, end_date, conn)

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
