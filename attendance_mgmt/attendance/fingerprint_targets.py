from django.db.models import Exists, OuterRef, Q
from django.urls import reverse

from .models import Device, DeviceEnrollment


def picker_id(value):
    value = "" if value is None else str(value)
    if value.isascii() and value.isdecimal() and len(value) <= 19 and int(value) <= 2 ** 63 - 1:
        return int(value)
    return None


def eligible_devices(user, branch_id, employee_id):
    assigned = DeviceEnrollment.objects.filter(device_id=OuterRef("pk"), employee_id=employee_id)
    devices = Device.objects.annotate(assigned_to_employee=Exists(assigned)).select_related("branch")
    permitted = Q(assigned_to_employee=True)
    if branch_id is not None and user.has_perm("attendance.add_deviceenrollment"):
        permitted |= Q(branch_id=branch_id)
    return devices.filter(permitted).order_by("name", "pk")


def picker_options(user, branch_id, employee_id):
    configured = Device.objects.all()
    devices = [
        {"id": str(device.pk), "label": device.assignment_label,
         "check_url": reverse("fingerprint_connection", args=[device.pk])}
        for device in eligible_devices(user, branch_id, employee_id)
    ]
    empty = ""
    if not devices:
        if not configured.exists():
            empty = "No devices configured"
        elif not user.has_perm("attendance.add_deviceenrollment"):
            empty = "No devices assigned to this employee. Ask an operator with assignment permission."
        elif branch_id is None:
            empty = "Select a branch to see its devices"
        else:
            empty = "No device assigned to this branch"
    return {
        "devices": devices, "empty": empty,
        "unassigned": configured.filter(branch__isnull=True).exists(),
    }
