"""Branch membership has no PIN, UID, registration queue or terminal side effects."""
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from django.db import transaction
from django.db.models import Count, F, Q
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Branch, BranchAssignment, Department, Device, DeviceEnrollment, Employee

INACTIVE = ("Resigned", "Terminated")


def eligible_devices():
    duplicated = Device.objects.values("ip").annotate(total=Count("pk")).filter(total__gt=1).values("ip")
    return Device.objects.filter(branch__isnull=False).exclude(branch__status="Inactive").exclude(ip__in=duplicated)


def eligible_employees():
    return Employee.objects.filter(branch__isnull=False).exclude(employment_status__in=INACTIVE).filter(
        Q(department__isnull=True) | Q(department__branch__isnull=True) | Q(department__branch_id=F("branch_id"))
    )


@transaction.atomic
def reconcile(employee_id=None, *, employee_ids=None):
    """Reconcile only local rows. Active and archived enrollments both reserve their pairs."""
    people = eligible_employees()
    existing = BranchAssignment.objects.all()
    reserved = DeviceEnrollment.all_objects.all()
    if employee_id is not None:
        people = people.filter(pk=employee_id)
        existing = existing.filter(employee_id=employee_id)
        reserved = reserved.filter(employee_id=employee_id)
    elif employee_ids is not None:
        people = people.filter(pk__in=employee_ids)
        existing = existing.filter(employee_id__in=employee_ids)
        reserved = reserved.filter(employee_id__in=employee_ids)

    devices = defaultdict(set)
    for branch, device in eligible_devices().order_by().values_list("branch_id", "pk"):
        devices[branch].add(device)
    wanted = {(employee, device) for employee, branch in people.order_by().values_list("pk", "branch_id")
              for device in devices[branch]}
    wanted.difference_update(reserved.order_by().values_list("employee_id", "device_id"))
    enable, retire = [], []
    for pk, employee, device, active, excluded in existing.values_list(
        "pk", "employee_id", "device_id", "active", "excluded"
    ):
        pair = employee, device
        should_assign = pair in wanted and not excluded
        wanted.discard(pair)
        if should_assign != active:
            (enable if should_assign else retire).append(pk)

    for ids, value in ((enable, True), (retire, False)):
        for offset in range(0, len(ids), 500):
            BranchAssignment.objects.filter(pk__in=ids[offset:offset + 500]).update(active=value)
    BranchAssignment.objects.bulk_create([
        BranchAssignment(employee_id=employee, device_id=device) for employee, device in sorted(wanted)
    ])
    return {"created": len(wanted), "reactivated": len(enable), "retired": len(retire)}


def exclude_pair(employee_id, device_id):
    BranchAssignment.objects.update_or_create(
        employee_id=employee_id, device_id=device_id, defaults={"active": False, "excluded": True},
    )


_changed_employees = ContextVar("changed_employees", default=None)


@contextmanager
def batch_memberships():
    """Reconcile the employees saved by this worker before its transaction commits."""
    changed = set()
    token = _changed_employees.set(changed)
    try:
        yield
        if changed:
            reconcile(employee_ids=changed)
    finally:
        _changed_employees.reset(token)


@receiver(post_save, sender=Employee)
def employee_saved(sender, instance, raw, update_fields, **kwargs):
    if not raw and (not update_fields or {"branch", "branch_id", "department", "department_id",
                                         "employment_status"} & update_fields):
        batch = _changed_employees.get()
        if batch is None:
            reconcile(instance.pk)
        else:
            batch.add(instance.pk)


@receiver(post_save, sender=Device)
@receiver(post_save, sender=Department)
@receiver(post_save, sender=Branch)
def organization_saved(sender, raw, update_fields, **kwargs):
    if not raw and (not update_fields or {"branch", "branch_id", "ip", "status"} & update_fields):
        reconcile()


@receiver(post_save, sender=DeviceEnrollment)
def enrollment_saved(sender, instance, raw, **kwargs):
    if not raw:
        BranchAssignment.objects.filter(employee_id=instance.employee_id, device_id=instance.device_id,
                                        active=True).update(active=False)
