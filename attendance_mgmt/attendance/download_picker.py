"""Short-lived, read-only employee picker for the Devices page."""
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from threading import Lock, Timer
from uuid import uuid4

from django.core import signing
from django.db.models import Count
from django.views.decorators.debug import sensitive_variables

from .fingerprint_device import exclusive_device
from .exchange_archive import Directory
from .models import Device, EmployeeExchange, FingerprintTemplate
from .transfer_devices import Conflict, connected, digest, locked, terminal_identity

# Never keep a device locked indefinitely if a tab disappears. The signed
# selection still works on another worker or after the idle connection expires.
_sessions = {}
_mutex = Lock()
SALT = "attendance.download.selection"


@dataclass(frozen=True)
class Identity:
    uid: int
    user_id: str
    name: str
    # Directory also serves full-profile workflows. Never use RFID here.
    card = 0


def row_key(user):
    return digest(user.uid, user.user_id, user.name)


def take(nonce):
    with _mutex:
        session = _sessions.pop(nonce, None)
    if session:
        stack, terminal, timer = session
        timer.cancel()
        return stack, terminal


def release(nonce):
    session = take(nonce)
    if session:
        session[0].close()


def open_roster(operator, device, check_device, roster, *, department_id=None, branch_id=None):
    if Device.objects.filter(ip=device.ip).exclude(pk=device.pk).exists():
        raise Conflict("Duplicate terminal address.")
    nonce = uuid4().hex
    with ExitStack() as stack:
        stack.enter_context(exclusive_device(f"attendance-{device.pk}"))
        stack.enter_context(locked(device))
        terminal, = stack.enter_context(connected(device, roster_only=True, projection=Identity))
        check_device(terminal)
        rows = [[u.user_id, u.name] for u in terminal.users]
        directory = Directory(terminal, department_id)
        job = EmployeeExchange(source=device, operator=operator, options={"essential": True,
            "exact_hierarchy": department_id is not None, "department": department_id})
        indexed = {entry.key: entry for entry in roster(job, terminal, directory)}
        counts = dict(FingerprintTemplate.objects.filter(enrollment__device=device, enrollment__active=True)
                      .order_by().values("enrollment_id").annotate(n=Count("pk")).values_list("enrollment_id", "n"))
        info, stamps = [], []
        for user in terminal.users:
            entry = indexed.get(user.uid)
            stamps.append(entry.stamp if entry else "")
            if not entry or entry.status in ("Needs Review", "Genuine Conflict", "Outside Hierarchy"):
                info.append(dict(group="review", reason=entry.message if entry else "Missing PIN or duplicate UID."))
            elif entry.employee_id:
                person = directory.people[entry.employee_id]
                info.append(dict(group="existing", fingers=counts.get(entry.detail.get("archive")),
                                 branch=person.branch_id, department=person.department_id))
            else:
                info.append(dict(group="new"))
        ticket = signing.dumps(dict(owner=operator.pk, device=device.pk, nonce=nonce, stamps=stamps,
                                    department=department_id, branch=branch_id,
                                    identity=terminal.identity, rows=rows,
                                    groups=[item["group"] for item in info],
                                    reasons=[item.get("reason", "") for item in info],
                                    hashes=[row_key(u) for u in terminal.users]), salt=SALT, compress=True)
        # No persistent roster or unselected biometric data.
        terminal.assignments = []
        timer = Timer(45, release, args=(nonce,))
        timer.daemon = True
        with _mutex:
            _sessions[nonce] = (stack.pop_all(), terminal, timer)
        timer.start()
        # get_users refreshes terminal-wide counts. It has no per-PIN count
        # field, but a confirmed empty directory is enough to show zero.
        return dict(ticket=ticket, employees=rows, info=info,
                    empty_fingers=getattr(terminal.connection, "fingers", None) == 0)


def validate(ticket, operator, device):
    try:
        data = signing.loads(ticket, salt=SALT, max_age=1800)
    except signing.BadSignature:
        raise Conflict("Employee list expired. Reopen Download Employees.")
    if data["owner"] != operator.pk or data["device"] != device.pk:
        raise Conflict("This employee list belongs to another device or operator.")
    return data


@contextmanager
def session(device, options, retry_uids=()):
    snapshots, card_counts = {}, Counter()
    selected = options.get("selected", {})

    @sensitive_variables()
    def capture(user):
        card = getattr(user, "card", None)
        if type(card) is int and card > 0:
            card_counts[card] += 1
        identity = Identity(user.uid, user.user_id, user.name)
        if user.uid in retry_uids or row_key(identity) in selected:
            snapshots[user.uid] = user
        return identity

    def prepare(terminal):
        terminal.credential_snapshots = snapshots
        terminal.credential_card_counts = card_counts
        terminal.project_user = None
        return terminal

    held = take(options.get("session"))
    if held:
        stack, terminal = held
        with stack:
            if terminal.device.ip != device.ip or terminal_identity(terminal.connection) != terminal.identity:
                raise Conflict("Device changed. Reopen Download Employees.")
            # An operator may have changed users while the picker was open.
            terminal.project_user = capture
            terminal.refresh(roster_only=True)
            yield prepare(terminal)
        return
    with exclusive_device(f"attendance-{device.pk}"), locked(device), connected(
            device, roster_only=True, projection=Identity, project_user=capture) as (terminal,):
        yield prepare(terminal)
