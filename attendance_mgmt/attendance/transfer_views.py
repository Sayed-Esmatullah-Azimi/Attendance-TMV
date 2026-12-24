import json

from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import transfer_service as service
from .fingerprint_device import DeviceBusy
from .management_views import management_access
from .models import Device, DeviceEnrollment, EmployeeTransfer
from .roles import device_access
from .transfer_devices import Conflict, Disconnected, Incomplete, Unsupported, connected, locked


access = management_access("view_employeetransfer", "view_employee", "view_deviceenrollment", "view_device")


def can_manage(user, device):
    return device_access(user, device)


def devices_for(user):
    return [device for device in Device.objects.select_related("branch").order_by("name", "pk")
            if can_manage(user, device)]


def validate_devices(user, *devices):
    if not all(can_manage(user, device) for device in devices):
        raise PermissionDenied
    if len({device.ip for device in devices}) != len(devices):
        raise Conflict("Select two different terminals.")


def read_job(user, pk):
    job = get_object_or_404(EmployeeTransfer.objects.select_related("source", "destination", "operator"), pk=pk)
    if job.source_id and job.destination_id:
        validate_devices(user, job.source, job.destination)
    elif not user.has_perm("attendance.view_transfer_history"):
        raise PermissionDenied
    if user.pk != job.operator_id and not user.has_perm("attendance.view_transfer_history"):
        raise PermissionDenied
    return job


@access
@require_GET
def workspace(request):
    from . import exchange_service, exchange_views
    if (exchange_service.allowed(request.user) and request.GET.get("tab") != "devices"
            and "employee" not in request.GET and "page" not in request.GET):
        return exchange_views.department_workspace(request)
    devices = devices_for(request.user)
    allowed = [device.pk for device in devices]
    employee = request.GET.get("employee", "")
    source = request.GET.get("source", "")
    if employee.isdecimal() and len(employee) <= 18:
        assigned = DeviceEnrollment.objects.filter(device_id__in=allowed, employee_id=int(employee))
        source = source or str(assigned.values_list("device_id", flat=True).first() or "")
    jobs = EmployeeTransfer.objects.filter(source_id__in=allowed, destination_id__in=allowed)
    history = None
    if request.user.has_perm("attendance.view_transfer_history"):
        history_jobs = EmployeeTransfer.objects.filter(
            Q(source_id__in=allowed) | Q(source__isnull=True),
            Q(destination_id__in=allowed) | Q(destination__isnull=True),
        )
        history = Paginator(history_jobs.exclude(started=None).select_related(
            "source", "destination", "operator",
        ).prefetch_related("items").order_by("-started"), 20).get_page(request.GET.get("page"))
        for job in history:
            job.counts = service.summary(list(job.items.all()))
    return render(request, "management/transfers.html", {
        "devices": devices, "source": source, "employee": employee, "history": history,
        "unfinished": jobs.filter(operator=request.user, status="Running"),
        "sides": ("Source", "Destination"),
    })


@access
@require_GET
def details(request, pk):
    return render(request, "management/transfers.html", {"job": read_job(request.user, pk)})


def result(job, user):
    items = list(job.items.all())
    current = next((item.pk for item in items if item.status not in service.FINAL), None)
    return JsonResponse(dict(
        id=str(job.pk), url=reverse("transfer_details", args=[job.pk]), operation=job.operation,
        source=str(job.source) if job.source_id else "Deleted device",
        destination=str(job.destination) if job.destination_id else "Deleted device", status=job.status,
        counts=service.summary(items), current=current, owner=job.operator_id == user.pk,
        retry=bool(job.source_id and job.destination_id and user.has_perm("attendance.retry_transfers")
                   and service.check_access(user, job.operation)),
        items=[dict(id=item.pk, employee=item.employee_id, name=item.name, pin=item.pin,
                    status=item.status, message=item.message) for item in items],
    ))


def advance(job, user, data):
    action = data["action"]
    if not job.source_id or not job.destination_id:
        raise Conflict("A device was deleted. Transfer history is read-only.")
    if not service.check_access(user, job.operation) or job.operator_id != user.pk:
        raise PermissionDenied
    with locked(job.source, job.destination):
        job.refresh_from_db()
        if action == "cancel":
            if job.status in ("Running", "Preview"):
                with transaction.atomic():
                    job.items.filter(status="Pending", removing=True).update(status=service.REMOVAL)
                    job.items.filter(status="Pending", writing=True).update(status="Failed")
                    statuses = ("Ready", service.SYNC) if job.status == "Preview" else ("Pending",)
                    job.items.filter(status__in=statuses).update(status="Cancelled")
                    if job.items.exclude(status__in=service.FINAL).exists():
                        raise Conflict("Resume the interrupted employee before cancelling.")
                    job.status = "Cancelled"
                    job.finished = timezone.now()
                    job.save()
            return
        if action in ("confirm", "retry"):
            if data.get("operation") != job.operation:
                raise Conflict("Confirm the correct operation.")
            if action == "retry" and not user.has_perm("attendance.retry_transfers"):
                raise PermissionDenied
            if action == "confirm" and job.status != "Preview":
                raise Conflict("This preview has already been submitted.")
            if action == "retry" and (job.status == "Running" or not job.items.filter(status__in=service.FAILED).exists()):
                raise Conflict("There are no failed results to retry.")
            devices = (job.source_id, job.destination_id)
            others = EmployeeTransfer.objects.filter(status="Running").exclude(pk=job.pk)
            if others.filter(source_id__in=devices).exists() or others.filter(destination_id__in=devices).exists():
                raise Conflict("A transfer is already running on one of these devices. Resume or cancel it first.")
            with transaction.atomic():
                statuses = service.FAILED if action == "retry" else ("Ready", service.SYNC)
                job.items.filter(status__in=statuses).update(status="Pending", message="")
                job.started = job.started or timezone.now()
                job.finished = None
                job.status = "Running"
                job.save()
        elif action == "next" and job.status == "Running":
            item = job.items.exclude(status__in=service.FINAL).first()
            if item and data.get("item") == item.pk:
                service.execute(user, job, item)
        else:
            raise Conflict("Refresh transfer details to continue.")
        if not job.items.exclude(status__in=service.FINAL).exists():
            job.status = "Completed with issues" if job.items.filter(
                status__in=(*service.FAILED, "Conflict", "Unsupported"),
            ).exists() else "Completed"
            job.finished = timezone.now()
            job.save()


@access
@require_POST
def api(request):
    try:
        data = json.loads(request.body)
        action = data["action"]
        if action == "connect":
            device = get_object_or_404(Device, pk=int(data["device"]))
            validate_devices(request.user, device)
            with locked(device):
                try:
                    with connected(device, inspect_only=True) as (terminal,):
                        return JsonResponse(dict(
                            connected=True, identity=terminal.identity, users=len(terminal.users),
                            userSpace=terminal.capacity("users"),
                            fingerSpace=None if terminal.read_error else terminal.capacity("fingers"),
                            readError=terminal.read_error, warnings=terminal.warnings,
                            rows=terminal.roster() if data.get("source") else [],
                        ))
                except (Conflict, Incomplete, Unsupported) as error:
                    return JsonResponse(dict(connected=not isinstance(error, Disconnected), readError=str(error),
                                             warnings=[], rows=[]))
        if action == "preview":
            if not service.check_access(request.user, data["operation"]):
                raise PermissionDenied
            source, target = [get_object_or_404(Device, pk=int(data[key])) for key in ("source", "destination")]
            validate_devices(request.user, source, target)
            keys = set(data["keys"])
            if not keys or not all(type(key) is int for key in keys):
                raise Conflict("Select registered employees first.")
            with locked(source, target), connected(source, target) as terminals:
                job = service.preview(request.user, *terminals, data["operation"], keys, data["identities"])
        else:
            job = read_job(request.user, data["id"])
            if action != "status":
                advance(job, request.user, data)
        return result(job, request.user)
    except (PermissionDenied, Http404):
        raise
    except DeviceBusy:
        return JsonResponse({"error": "Terminal busy. Wait for the current operation and retry."}, status=409)
    except (Conflict, Unsupported, Incomplete) as error:
        return JsonResponse({"error": str(error)}, status=409)
    except (TypeError, ValueError, KeyError):
        return JsonResponse({"error": "Invalid selection or unreadable terminal data."}, status=400)
    except Exception:
        return JsonResponse({"error": "Connection or storage unavailable. Check terminals and retry."}, status=503)
