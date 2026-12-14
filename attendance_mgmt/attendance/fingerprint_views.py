from urllib.parse import urlencode

from django.http import JsonResponse
from django.template.defaultfilters import date
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from . import fingerprint_service as service
from . import roles
from .fingerprint_device import DeviceBusy, exclusive_device
from .fingerprint_slots import FINGERS, slot_mapping
from .fingerprint_targets import eligible_devices, picker_id, picker_options
from .management_views import management_access
from .models import FingerprintCapture


@management_access("view_employee", "view_deviceenrollment", "enroll_fingerprint")
@require_POST
def fingerprint_devices(request):
    return JsonResponse(picker_options(
        request.user, picker_id(request.POST.get("branch")), picker_id(request.POST.get("employee")),
    ))


@management_access("view_employee", "view_deviceenrollment", "enroll_fingerprint")
@require_POST
def fingerprint_connection(request, device_pk):
    device = eligible_devices(
        request.user, picker_id(request.POST.get("branch")), picker_id(request.POST.get("employee")),
    ).filter(pk=device_pk).first()
    if device is None:
        return JsonResponse({"error": "Select an eligible terminal."}, status=403)
    connected = False
    busy = False
    message = ""
    try:
        with exclusive_device(device.pk):
            adapter = service.PyzkFingerprintAdapter(device)
            adapter.close()
            connected = True
    except DeviceBusy:
        busy = True
        message = "This terminal is busy. Open fingerprint enrollment to review the attempt."
    except Exception:
        message = "Check the terminal’s connection and retry."
    return JsonResponse({"connected": connected, "busy": busy, "mapping_mode": slot_mapping(device).source,
                         "checked_at": timezone.now().isoformat(), "message": message})


def capture_status(request, run, error=""):
    other, locked = service.terminal_activity(run)
    run.refresh_from_db()
    device = run.enrollment.device
    remote_enrollment_enabled = device.remote_enrollment_enabled
    mapped_fingers = [run.finger] if run.slot is not None else list(slot_mapping(device).slots)
    running = locked and not other and run.state in (*service.HARDWARE_STATES, service.State.PENDING)
    busy = bool(other) or (locked and not running) or error == service.DEVICE_BUSY
    recovery = not locked and run.state in service.HARDWARE_STATES
    blocker = None
    if other and (other.operator_id == request.user.pk or request.user.has_perm("attendance.change_device")):
        blocker = {
            "url": reverse("fingerprint_capture", args=[other.pk]),
            "description": f"{other.enrollment.employee} · {other.get_state_display()} · "
                           f"opened {date(timezone.localtime(other.created_at), 'Y-m-d H:i T')} · {other.pk}",
        }
    label = "Device busy" if busy else "Recover enrollment" if recovery else run.get_state_display()
    message = error or run.message
    if busy:
        if blocker:
            message = ("Another attempt is associated with this terminal. Open it to resume or cancel it."
                       if locked else "A previous attempt still reserves this terminal. Open it to resume or cancel it.")
        else:
            message = "The terminal is in use. Wait for it to finish or ask a device administrator to review the attempt."
    elif recovery and not message:
        retry = "Start" if remote_enrollment_enabled else "Use terminal sensor manually"
        message = f"No Django operation is running. Choose {retry} to retry after restoring normal verification, or Cancel to release this attempt."
    role = roles.role_for(run.enrollment.employee)
    roles.describe_assignment(run.enrollment, role)
    return {
        "role_status": run.enrollment.role_status,
        "state": run.state, "label": label, "message": message,
        "remote_enrollment_enabled": remote_enrollment_enabled,
        "mapping_mode": "Global" if device.use_global_finger_slots else "Custom",
        "mapped_fingers": mapped_fingers,
        "blocker": blocker, "busy": busy, "running": running,
        "read_only": bool(run.verified_digest) and run.state != service.State.SAVED,
        "closed": run.state == service.State.CANCELLED, "cancel_requested": run.cancel_requested,
        "registered": run.registered, "verified": run.verified,
        "saved": run.state == service.State.SAVED,
        "read_allowed": run.slot_approved and run.state != service.State.SAVED,
        "replacement_required": run.state == service.State.OCCUPIED,
        "owner_confirmation_required": run.message == service.OWNER_CONFIRMATION,
        "slot": run.slot,
        "cancelling": run.cancel_requested and running,
        "finger": run.finger,
    }


@management_access("view_employee", "view_deviceenrollment", "enroll_fingerprint")
@require_http_methods(["GET", "POST"])
def fingerprint_capture(request, pk):
    attempts = FingerprintCapture.objects.select_related(
        "enrollment__employee", "enrollment__device__branch",
    )
    if not request.user.has_perm("attendance.change_device"):
        attempts = attempts.filter(operator=request.user)
    run = get_object_or_404(attempts, pk=pk)
    if request.method == "POST":
        action = request.POST.get("action")
        error = ""
        if action == "cancel":
            error = service.cancel_operation(run)
        else:
            error = service.capture_operation(
                run, action, request.POST.get("finger", ""), request.POST.get("replace") == "on",
                request.POST.get("confirm_owner") == "on",
                operator=request.user,
            )
        return JsonResponse(capture_status(request, run, error))
    if request.GET.get("status") == "1":
        return JsonResponse(capture_status(request, run))
    initial_status = capture_status(request, run)
    device = run.enrollment.device
    selected_finger = run.finger or request.GET.get("finger", "")
    if selected_finger not in FINGERS:
        selected_finger = ""
    setup_url = ""
    if (request.user.is_staff and device.use_global_finger_slots and
            request.user.has_perm("attendance.change_globalfingerslotconfiguration")):
        setup_url = reverse("admin:attendance_globalfingerslotconfiguration_changelist")
    elif request.user.is_staff and request.user.has_perm("attendance.change_device"):
        setup_url = reverse("admin:attendance_device_finger_slots", args=[device.pk]) + "?" + urlencode({
            "capture": run.pk, "finger": selected_finger,
        })
    has_reserved_slot = run.slot is not None
    mapped_fingers = initial_status["mapped_fingers"]
    mapping_ready = has_reserved_slot or selected_finger in mapped_fingers
    setup_required = not has_reserved_slot and (not mapped_fingers or bool(selected_finger and not mapping_ready))
    return render(request, "management/fingerprint_capture.html", {
        "run": run, "fingers": FINGERS, "selected_finger": selected_finger,
        "mapping_ready": mapping_ready, "setup_required": setup_required,
        "mapped_fingers": mapped_fingers,
        "capture_label": initial_status["label"] if initial_status["busy"] or initial_status["closed"] or has_reserved_slot else (
            "Finger-slot setup required" if setup_required else "Ready" if selected_finger else "Choose a finger"
        ),
        "capture_message": initial_status["message"],
        "capture_status": initial_status,
        "setup_url": setup_url,
        "owner_confirmation_required": run.message == service.OWNER_CONFIRMATION,
        "remote_enrollment_disabled_message": service.REMOTE_ENROLLMENT_DISABLED,
        "employee_url": reverse("employee_details", args=[run.enrollment.employee_id]),
        "pin_url": reverse("edit_enrollment", args=[run.enrollment.employee_id, run.enrollment_id]),
    })
