from django.db import transaction
from django.utils.crypto import salted_hmac
from zk import const

from .models import TerminalProfile, TerminalRoleEvent


Role = TerminalProfile.Role
PRIVILEGE = {
    Role.INVALID: None,
    Role.USER: const.USER_DEFAULT,
    Role.ENROLLER: const.USER_DEFAULT,
    Role.MANAGER: const.USER_DEFAULT,
    Role.SUPERVISOR: const.USER_ADMIN,
}
LOCAL_ROLES = (Role.ENROLLER, Role.MANAGER)
DISABLED = "Disabled in AttendFlow. This adapter cannot disable physical attendance. Verify access on the terminal."
DESCRIPTIONS = {
    Role.INVALID: DISABLED,
    Role.USER: "Personal attendance using assigned fingerprints, card or password. No terminal administration.",
    Role.ENROLLER: "Register normal employees and manage fingerprints and cards in your assigned unit. Local only. Terminal: User (0).",
    Role.MANAGER: "Manage employees and enrollment in your assigned unit and view authorized attendance logs. Local only. Terminal: User (0).",
    Role.SUPERVISOR: "Device administrator (14). Authorized management, configuration, transfers and enrollment still require Django permissions.",
}


def role_for(employee):
    profile = getattr(employee, "terminal_profile", None)
    return profile.role if profile else Role.USER


def device_access(operator, device):
    return operator.has_perm("attendance.change_device") or operator.has_perm("attendance.change_device", device)


def can_change(operator, previous, role):
    if previous == role:
        return True
    if not operator.has_perm("attendance.manage_terminal_roles"):
        return False
    if Role.SUPERVISOR in (previous, role) and not operator.has_perm("attendance.assign_supervisor"):
        return False
    link = getattr(operator, "terminaloperator", None)
    return not link or link.profile.role == Role.SUPERVISOR or (
        link.profile.role == Role.MANAGER and Role.SUPERVISOR not in (previous, role)
        and Role.MANAGER not in (previous, role)
    )


def can_sync(operator, device, role):
    link = getattr(operator, "terminaloperator", None)
    if link and link.profile.role != Role.SUPERVISOR:
        if (link.profile.role != Role.MANAGER or role in (Role.MANAGER, Role.SUPERVISOR)
                or device.branch_id != link.profile.employee.branch_id):
            return False
    return (operator.has_perm("attendance.sync_terminal_roles") and device_access(operator, device)
            and (role != Role.SUPERVISOR or operator.has_perm("attendance.assign_supervisor")))


def last_admin(terminal, user):
    disabled = {row.user_id for row in terminal.assignments if role_for(row.employee) == Role.INVALID}
    return user.privilege == const.USER_ADMIN and not any(
        other.uid != user.uid and other.privilege == const.USER_ADMIN and other.user_id not in disabled
        for other in terminal.users
    )


def initial_status(role):
    if PRIVILEGE.get(role) is None:
        return "Unsupported"
    return "Pending"


def verified_status(role, actual):
    if PRIVILEGE.get(role) is None:
        return "Unsupported"
    if PRIVILEGE[role] != actual:
        return "Privilege Mismatch"
    return "Local Only" if role in LOCAL_ROLES else "Synchronized"


def terminal_binding(device_id):
    return TerminalRoleEvent.objects.filter(device_id=device_id).exclude(terminal="").order_by(
        "pk",
    ).values_list("terminal", flat=True).first()


def binding(row):
    return salted_hmac("attendance.role", str((row.device_id, row.employee_id, row.user_id, row.uid)),
                       algorithm="sha256").hexdigest()


def audit(operator, employee_id, row, role, result, *, previous=None, before=None, actual=None, message="",
          source="Django", terminal="", queued=False, approved_by=None):
    return TerminalRoleEvent.objects.create(
        employee_id=employee_id, enrollment=row, device_id=row.device_id if row else None,
        operator=operator, role=role, previous_role=previous if previous is not None else role,
        previous_privilege=before, privilege=actual, result=result, message=message,
        identity=binding(row) if row else "",
        source=source, terminal=terminal, queued=queued, approved_by=approved_by,
    )


def record_change(operator, employee, previous, role, *, added=()):
    from .role_sync import can_register, dispatch

    rows = list(employee.enrollments.select_related("device")) if previous != role else added
    pending = []
    for row in rows or [None]:
        queued = bool(row and row.uid and row.user_id and PRIVILEGE.get(role) is not None
                      and can_sync(operator, row.device, role) and operator.has_perms(
                          ("attendance.view_employee", "attendance.view_deviceenrollment")))
        if row and not row.uid and row.user_id and role in (Role.USER, Role.SUPERVISOR):
            prior = row.role_events.first() if row not in added else None
            queued = bool((row in added or (prior and prior.queued and prior.identity == binding(row)))
                          and can_register(operator, row, role))
        event = audit(operator, employee.pk, row, role, initial_status(role) if row else "Local Only",
                      previous=previous, message=DISABLED if role == Role.INVALID else "Application role saved.",
                      queued=queued)
        if queued:
            pending.append(event.pk)
    if pending:
        transaction.on_commit(lambda: dispatch(pending), robust=True)


def describe_assignment(row, role):
    identity = binding(row)
    history = [event for event in row.role_events.all() if event.identity == identity]
    latest = history[0] if history and history[0].role == role else None
    row.role_status = latest.result if latest else initial_status(role)
    row.last_source = latest.source if latest else "Django"
    row.role_event = latest
    row.role_message = latest.message if latest else ""
    row.actual_privilege = next((event.privilege for event in history if event.privilege is not None), None)
    baseline = next((event for event in history
                     if event.result in ("Synchronized", "Local Only") and event.privilege is not None), None)
    row.last_sync = baseline.created if baseline else None
    row.last_role = baseline.role if baseline else ""
    row.role_label = Role(role).label
    row.sync_status = {"Privilege Mismatch": "Conflict"}.get(
        row.role_status, row.role_status,
    )
