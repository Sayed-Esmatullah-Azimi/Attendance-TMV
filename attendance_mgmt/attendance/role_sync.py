from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, prefetch_related_objects
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from zk import const
from zk.exception import ZKNetworkError

from . import roles
from .fingerprint_device import DeviceBusy, exclusive_device
from .fingerprint_service import CaptureCancelled, EnrollmentProblem, Registration, verified_user
from .role_access import scoped_employees
from .models import (
    Device, DeviceEnrollment, EmployeeTransfer, RoleSyncSettings, TerminalOperator, TerminalProfile, TerminalRoleEvent,
)
from .transfer_devices import Conflict, Disconnected, Incomplete, Unsupported, connected, locked, profile


VERIFIED = ("Synchronized", "Local Only")
NETWORK = (Disconnected, TimeoutError, ConnectionError, ZKNetworkError)
REVERSE = {const.USER_ADMIN: roles.Role.SUPERVISOR, const.USER_DEFAULT: roles.Role.USER}


def can_import(operator, row):
    return bool(operator and operator.is_active and hasattr(row.employee, "terminal_profile") and operator.has_perms((
        "attendance.view_employee", "attendance.change_employee", "attendance.view_deviceenrollment",
        "attendance.manage_terminal_roles", "attendance.assign_supervisor",
    )) and roles.can_sync(operator, row.device, roles.Role.SUPERVISOR)
        and not TerminalOperator.objects.filter(profile__employee_id=row.employee_id).exists())


def can_register(operator, row, role):
    from .branch_assignments import INACTIVE
    if row.employee.employment_status in INACTIVE:
        return False
    if not operator or not operator.is_active or not operator.has_perms((
        "attendance.view_employee", "attendance.view_deviceenrollment",
        "attendance.add_deviceenrollment", "attendance.enroll_fingerprint",
    )):
        return False
    if role not in (roles.Role.USER, roles.Role.SUPERVISOR) or row.device.branch_id != row.employee.branch_id:
        return False
    link = getattr(operator, "terminaloperator", None)
    if link and link.profile.role != roles.Role.SUPERVISOR:
        if link.profile.role not in roles.LOCAL_ROLES or row.employee_id == link.profile.employee_id:
            return False
        if not scoped_employees(operator, type(row.employee).objects.filter(pk=row.employee_id)).exists():
            return False
    return role == roles.Role.USER or roles.can_sync(operator, row.device, role)


def can_write(operator, row, role):
    if not operator or not operator.is_active or not operator.has_perms((
        "attendance.view_employee", "attendance.view_deviceenrollment",
    )) or not roles.can_sync(operator, row.device, role):
        return False
    link = getattr(operator, "terminaloperator", None)
    if link and link.profile.role == roles.Role.MANAGER:
        unit = link.profile.employee
        return (unit.pk != row.employee_id and unit.branch_id == row.employee.branch_id
                and unit.department_id and unit.department_id == row.employee.department_id)
    return True


def credentials(user):
    pin, name, _, card, password, group = profile(user)
    return pin, name, card, password, group


class Comparison:
    def __init__(self, row, operator=None, config=None):
        self.config = config or RoleSyncSettings.current()
        self.row = row
        self.role = roles.role_for(row.employee)
        self.expected = roles.PRIVILEGE.get(self.role)
        self.identity = roles.binding(row)
        history = [event for event in row.role_events.all() if event.identity == self.identity]
        self.last = history[0] if history else None
        self.review = next((event.result == "Conflict" for event in history
                            if event.result not in ("Offline", "Failed", "Pending")), False)
        self.base = next((event for event in history if event.result in VERIFIED and event.privilege is not None), None)
        self.observed = next((event.privilege for event in history if event.privilege is not None), None)
        self.serial = next((event.terminal for event in history if event.terminal), "")
        self.queued = bool(self.last and self.last.queued and self.last.role == self.role)
        self.manual = operator is not None
        self.operator = operator or (self.last.operator if self.queued else None)
        self.previous = self.base.role if self.base else (self.last.previous_role if self.last else self.role)
        self.actual = None
        self.source = self.last.source if self.last else ("Django" if self.manual else "Device")
        self.approver = None

    def finish(self, result, message="", *, retry=False):
        queued = bool(retry and self.operator and self.source == "Django" and not self.review)
        if (self.last and result in VERIFIED and self.last.result == result and self.last.role == self.role
                and self.last.privilege == self.actual and not self.last.terminal and self.serial):
            self.last.terminal = self.serial
            self.last.save(update_fields=["terminal"])
            return self.last
        if self.last and (self.last.role, self.last.result, self.last.privilege, self.last.queued,
                          self.last.terminal) == (self.role, result, self.actual, queued, self.serial):
            if result in VERIFIED or self.last.message == message:
                return self.last
        latest_id = TerminalRoleEvent.objects.filter(enrollment=self.row, identity=self.identity).values_list(
            "pk", flat=True,
        ).first()
        if latest_id != (self.last.pk if self.last else None):
            return TerminalRoleEvent(result="Pending", message="Newer assignment event. Reload to review.")
        return roles.audit(
            self.operator if self.source == "Django" else None, self.row.employee_id, self.row, self.role, result,
            previous=self.previous, before=self.observed, actual=self.actual, message=message, source=self.source,
            terminal=self.serial, queued=queued, approved_by=self.approver,
        )

    def failure(self, error):
        if self.manual and not self.last:
            self.source = "Django"
        if isinstance(error, DeviceBusy) or (isinstance(error, Conflict) and "enrollment is in progress" in str(error)):
            return TerminalRoleEvent(result="Pending", message="Terminal busy. Retry after the current operation.")
        if isinstance(error, NETWORK) or isinstance(error.__cause__, NETWORK):
            return self.finish("Offline", "Device unreachable.", retry=self.queued or self.manual)
        if isinstance(error, Unsupported):
            return self.finish("Unsupported", str(error))
        if isinstance(error, (Conflict, Incomplete)):
            return self.finish("Failed", str(error))
        return self.finish("Failed", "Privilege could not be verified. Check the terminal and retry.")

    @transaction.atomic
    def adopt(self, approver):
        self.row.refresh_from_db()
        if not self.row.active or roles.binding(self.row) != self.identity:
            raise Conflict("The assignment changed during synchronization.")
        if not self.last or self.row.role_events.values_list("pk", flat=True).first() != self.last.pk:
            raise Conflict("Synchronization history changed. Review the latest state.")
        policy = RoleSyncSettings.current()
        if not policy.inbound or (not self.manual and (not policy.enabled or self.row.role_import_disabled)):
            raise Conflict("Automatic import is disabled.")
        if approver is None:
            if (self.role != roles.Role.SUPERVISOR or self.actual != const.USER_DEFAULT
                    or not self.base or self.base.privilege != const.USER_ADMIN
                    or TerminalOperator.objects.filter(profile__employee_id=self.row.employee_id).exists()):
                return self.finish("Conflict", "Role change requires administrative review.")
        else:
            if not self.manual and (self.row.role_import_binding != self.identity + self.serial
                                    or self.row.role_import_by_id != approver.pk):
                raise Conflict("Import policy changed. Review this terminal.")
            if not can_import(approver, self.row):
                if self.manual:
                    raise PermissionDenied
                return self.finish("Conflict", "Import authorization no longer valid.")
        new_role = REVERSE[self.actual]
        if not TerminalProfile.objects.filter(employee_id=self.row.employee_id, role=self.role).update(role=new_role):
            raise Conflict("Employee profile missing or changed. Reload before resolving.")
        self.previous, self.role = self.role, new_role
        self.source = "Device"
        self.approver = approver
        self.queued = False
        event = self.finish("Synchronized", "Verified device role accepted. Physical operator unknown.")
        peers = DeviceEnrollment.objects.filter(employee_id=self.row.employee_id).exclude(pk=self.row.pk)
        for peer in peers:
            roles.audit(None, peer.employee_id, peer, new_role, "Pending", previous=self.previous,
                        source="Device", approved_by=approver, message="New application role. Check this terminal before propagation.")
        return event

    def check(self, terminal, decision="", event_id=None):
        if self.serial and self.serial != terminal.identity:
            raise Conflict("Terminal serial changed. Review the device identity before syncing.")
        self.serial = terminal.identity
        if self.row.uid is None:
            return self.register(terminal)
        user = terminal.owner(self.row)
        self.actual = user.privilege
        if decision and (not self.last or self.last.pk != event_id or self.last.result != "Conflict"
                         or self.last.privilege != self.actual or self.last.role != self.role):
            raise PermissionDenied
        if self.expected is None:
            raise Unsupported(roles.DISABLED)
        if self.actual not in REVERSE:
            self.source = "Device"
            raise Unsupported(f"Unsupported device privilege {self.actual}. No conversion performed.")
        local_changed = bool(self.base and self.base.role != self.role)
        device_changed = bool(self.base and self.base.privilege != self.actual)
        if self.actual == self.expected:
            if not self.base or device_changed:
                self.source = "Device"
            if self.queued or local_changed and not device_changed:
                self.source = "Django"
            return self.finish(roles.verified_status(self.role, self.actual), "Verified by terminal readback.")
        if decision == "device":
            return self.adopt(self.operator)
        if decision == "django":
            self.source = "Django"
            return self.push(terminal)
        if (self.last and self.last.result == "Conflict" and self.last.role == self.role
                and self.last.privilege == self.actual and self.last.terminal == self.serial):
            return self.last
        if (self.role in (roles.Role.USER, roles.Role.SUPERVISOR)
                and device_changed and not local_changed and not self.queued and not self.review
                and self.config.inbound and self.config.enabled and not self.row.role_import_disabled):
            self.source = "Device"
            if self.actual == const.USER_DEFAULT:
                return self.adopt(None)
            if (self.row.role_import_binding == self.identity + self.serial
                    and can_import(self.row.role_import_by, self.row)):
                return self.adopt(self.row.role_import_by)
        if device_changed or self.review:
            self.source = "Device"
            return self.finish("Conflict", "Both sides changed independently." if local_changed else
                               "Terminal privilege differs from the verified role. Review before applying.")
        if not self.manual and not self.queued:
            return self.finish("Conflict", "Different roles. Explicit approval required before changing either side.")
        if not self.base and self.queued and roles.PRIVILEGE.get(self.previous or roles.Role.USER) != self.actual:
            return self.finish("Conflict", "No matching baseline. Review terminal ownership and privileges.")
        if not self.base and self.actual == const.USER_ADMIN and not self.queued:
            self.source = "Device"
            return self.finish("Conflict", "Cannot downgrade the last terminal administrator."
                               if roles.last_admin(terminal, user) else "Confirm administrator removal before syncing.")
        if self.role in roles.LOCAL_ROLES and not self.queued:
            return self.finish("Conflict", "Local roles cannot silently replace a terminal administrator.")
        self.source = "Django"
        return self.push(terminal)

    def register(self, terminal):
        if not self.queued or not self.config.enabled or not self.config.outbound:
            return TerminalRoleEvent(result="Pending", message="Registration pending.")
        if not can_register(self.operator, self.row, self.role):
            return self.finish("Pending", "Registration requires an authorized enrollment operator.")
        if self.row.role_events.values_list("pk", flat=True).first() != self.last.pk:
            raise Conflict("Employee changed. Check the latest registration.")
        if terminal.find(self.row.user_id):
            return self.finish("Failed", "This user ID already exists on the device. Verify ownership before linking.")
        local = getattr(self.row.employee, "terminal_profile", None)
        if not local or local.user_id != self.row.user_id:
            return self.finish("Failed", "The saved user ID changed. Review the assignment.")
        policy = RoleSyncSettings.current()
        if not policy.enabled or not policy.outbound:
            return self.last
        try:
            verified_user(Registration(self.row, self.row.user_id), terminal.adapter, True, operator=self.operator)
        except (EnrollmentProblem, CaptureCancelled) as error:
            return self.finish("Failed", str(error) or "Assignment changed during registration.")
        return TerminalRoleEvent.objects.filter(enrollment=self.row, identity=roles.binding(self.row)).first()

    @sensitive_variables()
    def push(self, terminal):
        policy = RoleSyncSettings.current()
        if not policy.outbound or (not policy.enabled and not self.manual):
            return self.finish("Pending", "Outbound synchronization paused.", retry=self.queued)
        if not can_write(self.operator, self.row, self.role) or (
            self.queued and not self.manual and not roles.can_change(self.operator, self.previous, self.role)
        ):
            return self.finish("Pending", "Authorization unavailable. Ask an authorized operator to sync.")
        if const.USER_ADMIN in (self.actual, self.expected) and not self.operator.has_perm("attendance.assign_supervisor"):
            return self.finish("Conflict", "Device administrator changes require separate authorization.")
        terminal.refresh()
        current = next((row for row in terminal.assignments if row.pk == self.row.pk), None)
        if not current or roles.binding(current) != self.identity or roles.role_for(current.employee) != self.role:
            raise Conflict("Assignment or role changed. Reload employee details.")
        if current.role_events.filter(identity=self.identity).values_list("pk", flat=True).first() != (
            self.last.pk if self.last else None
        ):
            raise Conflict("Synchronization history changed. Review the latest state.")
        user = terminal.owner(current)
        if user.privilege != self.actual:
            self.actual = user.privilege
            self.source = "Device"
            return self.finish("Conflict", "Privilege changed during review. No write performed.")
        if roles.last_admin(terminal, user):
            return self.finish("Conflict", "Cannot downgrade the last terminal administrator.")
        terminal.validate_format(user)
        local = getattr(current.employee, "terminal_profile", None)
        if local and ((local.password_hash and not user.password) or (local.card_number and not user.card)):
            raise Unsupported("A saved credential is not readable on this terminal. No changes made.")
        original = credentials(user)
        templates = terminal.slots_for(user.uid).copy()
        self.observed, self.actual = user.privilege, None
        terminal.connection.set_user(
            uid=user.uid, user_id=user.user_id, name=user.name, privilege=self.expected,
            password=user.password, card=user.card, group_id=user.group_id,
        )
        terminal.refresh()
        verified = terminal.owner(current)
        self.actual = verified.privilege
        if credentials(verified) != original or terminal.slots_for(user.uid) != templates:
            raise Incomplete("Credential readback differs. Review the terminal before retrying.")
        if self.actual != self.expected:
            return self.finish("Failed", f"Privilege mismatch. Expected {self.expected}, read back {self.actual}.")
        return self.finish(roles.verified_status(self.role, self.actual), f"Verified device privilege {self.actual}.")


def reconcile(device, rows, operator=None, *, decision="", event_id=None, config=None, scheduled=False):
    config = config or RoleSyncSettings.current()
    prefetch_related_objects(rows, "role_events")
    checks = [Comparison(row, operator, config) for row in rows]
    if scheduled:
        checks = [check for check in checks if (
            (check.row.uid or check.queued)
            and (config.retry or not check.last or check.last.result != "Offline")
            and (config.inbound or config.outbound and check.queued)
            and (not check.queued or config.outbound)
        )]
    results = []
    if not checks:
        return results
    try:
        with exclusive_device(f"role-sync-{device.pk}"), exclusive_device(f"attendance-{device.pk}"), locked(device):
            if EmployeeTransfer.objects.filter(Q(source=device) | Q(destination=device), status="Running").exists():
                raise DeviceBusy
            with connected(device, roster_only=True) as (terminal,):
                known_serial = roles.terminal_binding(device.pk)
                if known_serial and known_serial != terminal.identity:
                    raise Conflict("Terminal serial changed. Review device identity.")
                assignments = {item.pk: item for item in terminal.assignments}
                for check in checks:
                    try:
                        with exclusive_device(f"role-employee-{check.row.employee_id}"):
                            current = assignments.get(check.row.pk)
                            if not current or roles.binding(current) != check.identity or roles.role_for(current.employee) != check.role:
                                raise Conflict("Employee assignment changed. Check the latest record.")
                            result = check.check(terminal, decision, event_id)
                    except PermissionDenied:
                        raise
                    except Exception as error:
                        result = check.failure(error)
                    results.append(result)
    except PermissionDenied:
        raise
    except Exception as error:
        for check in checks[len(results):]:
            results.append(check.failure(error))
    if not scheduled and any(event.result in VERIFIED and event.privilege is not None for event in results):
        RoleSyncSettings.objects.filter(pk=1).update(last_success=timezone.now())
    return results


def synchronizing(device_id):
    try:
        with exclusive_device(f"role-sync-{device_id}"):
            return False
    except DeviceBusy:
        return True


def sync_role(operator, enrollment, *, decision="", event_id=None):
    if not can_write(operator, enrollment, roles.role_for(enrollment.employee)):
        raise PermissionDenied
    if roles.role_for(enrollment.employee) == roles.Role.INVALID:
        return Comparison(enrollment, operator).finish("Unsupported", roles.DISABLED)
    return reconcile(enrollment.device, [enrollment], operator, decision=decision, event_id=event_id)[0]


def set_import_policy(operator, row, enabled, event_id):
    if not can_import(operator, row):
        raise PermissionDenied
    event = row.role_events.first()
    if not event or event.pk != event_id or event.identity != roles.binding(row):
        raise PermissionDenied
    if enabled and (event.result not in VERIFIED or not event.terminal or event.privilege != const.USER_DEFAULT):
        raise PermissionDenied
    row.role_import_by = operator if enabled else None
    row.role_import_disabled = not enabled
    row.role_import_binding = event.identity + event.terminal if enabled else ""
    row.save(update_fields=["role_import_by", "role_import_binding", "role_import_disabled"])


def propagate(operator, origin, event):
    if event.source != "Device" or event.approved_by_id != operator.pk or event.result not in VERIFIED:
        return
    peers = DeviceEnrollment.objects.filter(employee_id=origin.employee_id).exclude(pk=origin.pk)
    for row in peers.select_related("device", "employee__terminal_profile"):
        if not can_write(operator, row, event.role) or not row.uid or not row.user_id:
            continue
        last = row.role_events.first()
        if (last and last.source == "Device" and last.result == "Pending" and last.role == event.role
                and last.approved_by_id == operator.pk and last.identity == roles.binding(row)
                and roles.role_for(row.employee) == event.role):
            roles.audit(operator, row.employee_id, row, event.role, "Pending", queued=True,
                        previous=event.previous_role, message="Propagation explicitly authorized.")
            reconcile(row.device, [row])


def dispatch(event_ids):
    config = RoleSyncSettings.current()
    if not config.enabled or not config.outbound:
        return
    for event in TerminalRoleEvent.objects.filter(pk__in=event_ids, queued=True).select_related(
        "enrollment__employee__terminal_profile", "enrollment__device",
    ):
        row = event.enrollment
        if row and row.active and row.role_events.values_list("pk", flat=True).first() == event.pk:
            try:
                reconcile(row.device, [row], config=config)
            except DeviceBusy:
                continue


def poll(config=None):
    config = config or RoleSyncSettings.current()
    if not config.enabled or not (config.inbound or config.outbound):
        return False
    verified = False
    with exclusive_device("role-sweep"):
        devices = Device.objects.filter(enrollments__active=True, enrollments__user_id__isnull=False).distinct()
        for device in devices:
            rows = list(device.enrollments.exclude(user_id=None).exclude(user_id="").select_related(
                "employee__terminal_profile", "role_import_by", "device",
            ))
            events = reconcile(device, rows, config=config, scheduled=True)
            if any(event.result in VERIFIED and event.privilege is not None for event in events):
                verified = True
    return verified
