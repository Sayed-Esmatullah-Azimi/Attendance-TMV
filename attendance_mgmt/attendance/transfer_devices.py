import hashlib
import hmac
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager

from django.conf import settings
from zk import const
from zk.finger import Finger
from zk.user import User

from .fingerprint_device import PyzkFingerprintAdapter, exclusive_device
from .fingerprint_service import pin_key, terminal_attempts
from .fingerprint_slots import slot_mapping
from .models import DeviceEnrollment
from .roles import Role, role_for


class Conflict(Exception):
    pass


class Unsupported(Exception):
    pass


class Incomplete(Exception):
    pass


class Disconnected(Incomplete):
    pass


def digest(*values):
    return hmac.new(settings.SECRET_KEY.encode(), repr(values).encode(), hashlib.sha256).hexdigest()


@contextmanager
def locked(*devices):
    with ExitStack() as stack:
        for device in sorted(devices, key=lambda value: value.pk):
            stack.enter_context(exclusive_device(device.pk))
            if terminal_attempts(device.pk).exists():
                raise Conflict("A fingerprint enrollment is in progress.")
        yield


@contextmanager
def connected(*devices, inspect_only=False, roster_only=False, projection=None, project_user=None):
    with ExitStack() as stack:
        terminals = []
        for device in devices:
            try:
                adapter = PyzkFingerprintAdapter(device)
            except Exception as error:
                raise Disconnected(f"Cannot connect to {device.name}. Check the terminal and retry.") from error
            stack.callback(adapter.close)
            try:
                terminal = Terminal(device, adapter)
            except (TimeoutError, ConnectionError) as error:
                raise Disconnected("Connection lost while reading device identity.") from error
            except (Conflict, Unsupported, Incomplete):
                raise
            except Exception as error:
                raise Incomplete(f"Failed to read device identity for {device.name}.") from error
            if any(previous.identity == terminal.identity for previous in terminals):
                raise Conflict("Choose two different physical terminals.")
            stack.enter_context(exclusive_device(terminal.identity))
            terminal.projection = projection
            terminal.project_user = project_user
            terminal.refresh(inspect_only=inspect_only, roster_only=roster_only)
            terminals.append(terminal)
        yield terminals


def profile(user):
    return (user.user_id, user.name, user.privilege, user.card, user.password, user.group_id)


def terminal_identity(connection):
    serial = connection.get_serialnumber()
    if not serial or not serial.strip().strip("0") or serial.strip().lower() in ("unknown", "none"):
        raise Unsupported("Cannot verify the device serial number.")
    return digest(serial.strip().upper())


class Terminal:
    def __init__(self, device, adapter):
        self.device = device
        self.adapter = adapter
        self.connection = adapter.connection
        self.identity = terminal_identity(self.connection)
        self.mapping = slot_mapping(device)
        self.version = None
        self.projection = None
        self.project_user = None

    def refresh(self, inspect_only=False, roster_only=False):
        connection = self.connection
        try:
            users = connection.get_users()
            if self.project_user:
                self.users = [self.project_user(user) for user in users]
            else:
                self.users = ([self.projection(u.uid, u.user_id, u.name) for u in users]
                              if self.projection else users)
        except Exception as error:
            raise Incomplete("Failed to read employees.") from error
        if len(self.users) != connection.users or connection.user_packet_size not in (28, 72):
            raise Incomplete("Cannot verify terminal user count or format.")
        self.by_pin = defaultdict(list)
        self.by_uid = {}
        occurrences = Counter(user.uid for user in self.users)
        for user in self.users:
            if user.user_id:
                self.by_pin[pin_key(user.user_id)].append(user)
            if occurrences[user.uid] != 1 or not 0 < user.uid <= 65535 or not user.user_id:
                if self.projection:
                    # Keep these rows visible but never address a template by an ambiguous UID.
                    continue
                raise Conflict("Invalid or duplicate internal UID on terminal.")
            self.by_uid[user.uid] = user
        self.templates = defaultdict(dict)
        self.warnings = []
        self.blocked = {}
        self.read_error = ""
        self.assignments = list(DeviceEnrollment.objects.filter(device=self.device).select_related(
            "employee__branch", "employee__department", "employee__terminal_profile",
        ))
        if roster_only:
            return
        try:
            fingers = connection.get_templates()
        except Exception:
            self.read_error = "Failed to read fingerprint information. Reconnect before transferring."
        else:
            duplicates = sum(self.index_finger(finger) for finger in fingers)
            if len(self.users) != connection.users:
                self.read_error = "Employee count changed during fingerprint read. Reconnect."
            elif connection.fingers not in (len(fingers), len(fingers) - duplicates):
                self.read_error = "Incomplete fingerprint directory. Reconnect before transferring."
        if self.read_error and not inspect_only:
            raise Incomplete(self.read_error)

    def index_finger(self, finger):
        uid, slot = finger.uid, finger.fid
        slots = self.templates[uid]
        user = self.by_uid.get(uid)
        duplicate = False
        if slot not in range(10):
            reason = "Slot outside supported range 0–9."
        elif finger.valid != 1:
            reason = f"Unsupported validity flag {finger.valid}."
        elif not finger.template:
            reason = "Empty fingerprint template."
        elif slot in slots:
            duplicate = slots[slot] == finger.template
            reason = "Identical duplicate counted once." if duplicate else "Conflicting fingerprint templates."
        else:
            slots[slot] = bytes(finger.template)
            if user:
                return False
            reason = "Fingerprint has no registered terminal user."
        owner = f"User ID {user.user_id}, " if user else ""
        message = f"{owner}UID {uid}, slot {slot}: {reason}"
        self.warnings.append(message)
        if not duplicate:
            self.blocked.setdefault(uid, message)
        return duplicate

    def slots_for(self, uid):
        if self.read_error:
            raise Incomplete(self.read_error)
        if uid in self.blocked:
            raise Conflict(self.blocked[uid])
        return self.templates.get(uid, {})

    def capacity(self, kind):
        maximum = getattr(self.connection, kind + "_cap", 0)
        return max(0, maximum - getattr(self.connection, kind)) if maximum > 0 else None

    def algorithm(self):
        if self.version is None:
            try:
                self.version = self.connection.get_fp_version()
            except Exception:
                self.version = 0
        if not self.version or self.version <= 0:
            raise Unsupported("Fingerprint algorithm unknown. Source registration retained.")
        return self.version

    def find(self, pin):
        matches = self.by_pin.get(pin_key(pin), [])
        if len(matches) > 1 or (matches and matches[0].user_id != pin):
            raise Conflict("Ambiguous or normalized terminal PIN.")
        return matches[0] if matches else None

    def owner(self, assignment):
        if not assignment.user_id:
            raise Conflict("Local assignment has no PIN.")
        user = self.find(assignment.user_id)
        if not user:
            raise Conflict("Local assignment only. No source registration.")
        if assignment.uid != user.uid or any(
            other.pk != assignment.pk and other.user_id and pin_key(other.user_id) == pin_key(user.user_id)
            for other in self.assignments
        ):
            raise Conflict("Review the source UID and PIN in employee enrollment.")
        return self.verify_owner(assignment, user)

    @staticmethod
    def verify_owner(assignment, user):
        """Caller has established a unique PIN and matching UID."""
        if assignment.uid != user.uid or assignment.user_id != user.user_id:
            raise Conflict("Review the source UID and PIN in employee enrollment.")
        if assignment.verified_pin or assignment.verified_uid is not None:
            if (assignment.verified_pin, assignment.verified_uid, assignment.verified_name) != (
                user.user_id, user.uid, user.name,
            ):
                raise Conflict("Verified terminal identity has changed.")
        elif user.name != str(assignment.employee).strip():
            raise Conflict("Confirm terminal ownership in fingerprint enrollment.")
        return user

    def validate_format(self, user):
        numeric = self.adapter.numeric_pin
        if (not self.adapter.can_create(user.user_id, user.name)
                or user.name == f"NN-{user.user_id}"
                or (user.password and not user.password.strip("*•"))
                or user.privilege not in (const.USER_DEFAULT, const.USER_ADMIN)
                or not user.user_id.isascii() or not user.password.isascii()
                or len(user.password) > (5 if numeric else 8)
                or not user.group_id.isascii() or len(user.group_id) > 7
                or (numeric and (not user.group_id.isdecimal() or int(user.group_id) > 255))
                or not 0 <= user.card < 2**32):
            raise Unsupported("The destination cannot represent this profile or privilege exactly.")

    def register(self, uid, user):
        self.connection.set_user(uid=uid, user_id=user.user_id, name=user.name, privilege=user.privilege,
                                 card=user.card, password=user.password, group_id=user.group_id)

    def upload(self, user, slots):
        if user.name.encode(User.encoding) != user.name.encode(self.connection.encoding):
            raise Unsupported("Fingerprint writer and terminal encodings differ.")
        self.connection.save_user_template(user, [
            Finger(user.uid, slot, 1, data) for slot, data in slots.items()
        ])

    def roster(self):
        rows = []
        assigned = set()
        for assignment in self.assignments:
            employee = assignment.employee
            local = getattr(employee, "terminal_profile", None)
            try:
                user = self.owner(assignment)
                status = "Registered"
                if role_for(employee) == Role.INVALID:
                    status = "Disabled in AttendFlow"
            except Conflict as error:
                user = None
                status = str(error)
            if user:
                assigned.add(user.uid)
            rows.append(self.row(user, status, assignment.pk if user and role_for(employee) != Role.INVALID else None, employee.pk,
                                 assignment.user_id, str(employee), str(employee.branch or ""),
                                 str(employee.department or ""), local.get_verification_mode_display() if local else ""))
        for user in self.users:
            if user.uid not in assigned:
                rows.append(self.row(user, "On device · no verified assignment", None, None,
                                     user.user_id, user.name, "", "", ""))
        return rows

    def row(self, user, status, key, employee, pin, name, branch, department, mode):
        issue = self.read_error or (self.blocked.get(user.uid) if user else None)
        if issue:
            key = None
            status = f"{status} · {issue}"
        return dict(key=key, employee=employee, pin=pin, name=name, branch=branch, department=department,
                    role=("User" if not user.privilege else f"Privileged ({user.privilege})") if user else "",
                    mode=mode, fingers=len(self.templates.get(user.uid, {})) if user and not issue else None,
                    card=bool(user.card) if user else None, password=bool(user.password) if user else None,
                    enrollment=status, result="Pending" if key else "Unavailable")
