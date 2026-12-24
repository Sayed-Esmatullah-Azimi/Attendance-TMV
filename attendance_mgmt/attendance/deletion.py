"""Local record deletion. No terminal command is issued from this module."""

from django.db import transaction
from django.db.models import Q

from .branch_assignments import exclude_pair
from .models import (
    Branch, BranchAssignment, Department, Device, DeviceEnrollment, Employee,
    FingerprintCapture, FingerprintTemplate, TerminalArchive,
)


def affected_counts(record):
    """Small, direct dependency summary for the single confirmation dialog."""
    if isinstance(record, Branch):
        return {
            "departments detached": Department.objects.filter(branch=record).count(),
            "employees detached": Employee.objects.filter(branch=record).count(),
            "devices detached": Device.objects.filter(branch=record).count(),
            "local memberships removed": BranchAssignment.objects.filter(
                Q(employee__branch=record) | Q(device__branch=record)).count(),
        }
    if isinstance(record, Department):
        return {
            "subdepartments moved": Department.objects.filter(parent_department=record).count(),
            "employees moved": Employee.objects.filter(department=record).count(),
        }
    if isinstance(record, Employee):
        links = DeviceEnrollment.all_objects.filter(employee=record)
        return {
            "device assignments removed": links.count(),
            "fingerprints removed": FingerprintTemplate.objects.filter(enrollment__in=links).count(),
            "local memberships removed": BranchAssignment.objects.filter(employee=record).count(),
        }
    if isinstance(record, Device):
        links = DeviceEnrollment.all_objects.filter(device=record)
        return {
            "device assignments removed": links.count(),
            "fingerprints removed": FingerprintTemplate.objects.filter(enrollment__in=links).count(),
            "local memberships removed": BranchAssignment.objects.filter(device=record).count(),
        }
    if isinstance(record, DeviceEnrollment):
        return {
            "fingerprints removed": FingerprintTemplate.objects.filter(enrollment=record).count(),
            "captures removed": FingerprintCapture.objects.filter(enrollment=record).count(),
            "archives removed": TerminalArchive.objects.filter(enrollment=record).count(),
        }
    return {}


@transaction.atomic
def delete_local_record(record):
    """Resolve independent references, then let owned rows cascade atomically."""
    model = type(record)
    record = model._base_manager.select_for_update().get(pk=record.pk)
    if isinstance(record, Department):
        Department.objects.filter(parent_department=record).update(parent_department_id=record.parent_department_id)
        Employee.objects.filter(department=record).update(department_id=record.parent_department_id)
    elif isinstance(record, Branch):
        BranchAssignment.objects.filter(Q(employee__branch=record) | Q(device__branch=record)).delete()
    elif isinstance(record, DeviceEnrollment):
        exclude_pair(record.employee_id, record.device_id)
    record.delete()
