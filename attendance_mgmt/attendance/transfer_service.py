from collections import Counter

from django.db import transaction

from . import fingerprint_evidence as evidence, roles
from .branch_assignments import reconcile
from .exchange_archive import Directory
from .fingerprint_config import template_context
from .fingerprint_service import EnrollmentProblem, pin_key, template_key
from .models import DeviceEnrollment, Employee, EmployeeTransfer, TransferItem
from .registration_sync import rebind_verified
from .transfer_devices import Conflict, Incomplete, Unsupported, connected, digest, profile


SYNC = "Already synchronized"
REMOVAL = "Source removal pending"
SUCCESS = ("Copied successfully", "Moved successfully")
FAILED = ("Failed", REMOVAL)
SKIPPED = ("Conflict", "Unsupported", "Cancelled")
FINAL = (*SUCCESS, *FAILED, *SKIPPED, SYNC)


def record(item, status, message="", **fields):
    fields.update(status=status, message=message)
    for name, value in fields.items():
        setattr(item, name, value)
    item.save(update_fields=list(fields))


def summary(items):
    counts = Counter(item.status for item in items)
    return dict(total=len(items), fingerprints=sum(item.fingerprint_count for item in items),
                ready=counts["Ready"], synchronized=counts[SYNC], conflicts=counts["Conflict"],
                unsupported=counts["Unsupported"], successful=sum(counts[key] for key in SUCCESS),
                skipped=sum(counts[key] for key in SKIPPED) + counts[SYNC],
                failed=sum(counts[key] for key in FAILED), done=sum(counts[key] for key in FINAL))


def check_access(user, operation):
    return operation in ("move", "copy") and user.has_perm(f"attendance.{operation}_employees")


def check_privilege(operator, job, user, source, role):
    if user.privilege and not operator.has_perms(("attendance.transfer_privileged", "attendance.assign_supervisor")):
        raise Conflict("Privileged account transfer requires separate authorization.")
    if roles.PRIVILEGE.get(role) is None:
        raise Unsupported(roles.DISABLED)
    if user.privilege not in roles.PRIVILEGE.values():
        raise Unsupported("Unsupported terminal privilege. No conversion will be performed.")
    if user.privilege != roles.PRIVILEGE[role]:
        raise Conflict("Privilege Mismatch. Verify the application role and synchronize the source first.")
    if job.operation == "move":
        if user.uid > 32767:
            raise Unsupported("pyzk cannot safely remove this UID.")
        if roles.last_admin(source, user):
            raise Conflict("Cannot remove the last terminal administrator.")


def local_templates(assignment, slots, mapping, cipher, require_all=False, *, terminal=None):
    saved = {}
    for row in assignment.fingerprints.all():
        if row.source_serial and (
            not terminal or digest(row.source_serial.upper()) != terminal.identity
            or (row.source_pin, row.source_uid) != (assignment.user_id, assignment.uid)
            or row.valid is False or not row.verified_at
            or (row.algorithm and row.algorithm != terminal.algorithm())
        ):
            raise Conflict("Backup identity, validity or algorithm differs. Review enrollment.")
        if mapping.slots.get(row.finger) != row.slot or row.slot not in slots or cipher is None:
            raise Conflict("Stored fingerprints and live slots disagree. Review enrollment.")
        context = template_context(assignment.pk, assignment.device_id, row.slot)
        data = cipher.decrypt(row.ciphertext[:12], row.ciphertext[12:], context)
        if data != slots[row.slot]:
            raise Conflict("A saved template differs from the device. Review enrollment.")
        # Pending local copies may corroborate an exact live read but cannot supply it.
        if evidence.status(row) == evidence.READY:
            saved[row.slot] = data
    if require_all and saved != slots:
        raise Conflict("The verified destination template archive changed.")
    return saved


def mapped_templates(source, target, assignment, user):
    live = source.slots_for(user.uid)
    local = getattr(assignment.employee, "terminal_profile", None)
    if local and ((local.verification_mode == "fingerprint" and not live)
                  or (local.verification_mode == "card" and not user.card)
                  or (local.verification_mode == "password" and not user.password)):
        raise Unsupported("Required local verification credential is missing on the source.")
    if not live:
        local_templates(assignment, {}, source.mapping, None)
        return {}, None
    if source.algorithm() not in evidence.SUPPORTED or source.algorithm() != target.algorithm():
        raise Unsupported("Different fingerprint algorithms. Source registration retained.")
    if not callable(getattr(target.connection, "save_user_template", None)):
        raise Unsupported("Destination template upload unavailable.")
    if user.name.encode(source.connection.encoding) != user.name.encode(target.connection.encoding):
        raise Unsupported("Incompatible terminal name encodings.")
    cipher, _ = template_key()
    saved = local_templates(assignment, live, source.mapping, cipher, terminal=source)
    names = {slot: name for name, slot in source.mapping.slots.items()}
    result = {}
    for slot, template in live.items():
        issue = evidence.problem(template, source.algorithm(), native=isinstance(source.connection, evidence.ZK))
        if issue:
            raise Unsupported(issue)
        finger = names.get(slot)
        if not finger or target.mapping.problem_for(finger):
            raise Unsupported(f"No verified source/destination mapping for slot {slot}.")
        result[target.mapping.slots[finger]] = saved.get(slot, template)
    return result, cipher


def destination_assignment(target, item):
    matches = []
    for row in target.assignments:
        if row.employee_id == item.employee_id:
            matches.append(row)
        elif row.user_id and pin_key(row.user_id) == pin_key(item.pin):
            raise Conflict("Destination PIN assigned to another employee.")
    if len(matches) > 1 or (matches and matches[0].user_id not in (None, "", item.pin)):
        raise Conflict("Another destination assignment exists for this employee.")
    return matches[0] if matches else None


def check_target(target, item, user, slots, cipher):
    target.validate_format(user)
    row = destination_assignment(target, item)
    existing = target.find(item.pin)
    if existing:
        if not item.writing and (not row or target.owner(row).uid != existing.uid):
            raise Conflict("Destination PIN has no matching verified employee.")
        if existing.privilege != user.privilege:
            raise Conflict("Privilege Mismatch on destination. Review Sync Role before transferring.")
        if profile(existing) != profile(user):
            raise Conflict("Destination PIN has different profile or credentials.")
        uid = existing.uid
    else:
        if item.removing or (row and (row.verified_pin or row.uid is not None)):
            raise Conflict("Previously assigned destination user is missing.")
        occupied = set(target.by_uid) | set(target.templates) | {entry.uid for entry in target.assignments}
        uid = item.target_uid or next((value for value in range(1, 65536) if value not in occupied), None)
        if not uid or uid in occupied:
            raise Conflict("Destination UID unavailable.")
        if target.capacity("users") == 0:
            raise Unsupported("Destination user capacity exhausted.")
    if item.target_uid and uid != item.target_uid:
        raise Conflict("Destination UID changed after preview.")
    if any(entry.uid == uid and entry != row for entry in target.assignments):
        raise Conflict("Destination UID belongs to another assignment.")
    if row and row.uid not in (None, uid):
        raise Conflict("Destination assignment UID mismatch.")
    if user.card and any(other.card == user.card and other.uid != uid for other in target.users):
        raise Conflict("Card already registered to another user.")
    present = target.slots_for(uid)
    if any(slots.get(slot) != data for slot, data in present.items()):
        raise Conflict("Destination fingerprint slot conflict.")
    if row:
        local_templates(row, slots, target.mapping, cipher, terminal=target)
    free = target.capacity("fingers")
    if free is not None and free < len(slots) - len(present):
        raise Unsupported("Destination fingerprint capacity exhausted.")
    return existing, uid, row, present


def signature(item, user, slots, source, target):
    return digest(item.employee_id, item.uid, profile(user), sorted(slots.items()),
                  source.mapping.slots, target.mapping.slots,
                  (source.algorithm(), target.algorithm()) if slots else None)


def plan(operator, job, item, source, target):
    assignment = next((row for row in source.assignments if row.pk == item.enrollment_id), None)
    if not assignment or (assignment.employee_id, assignment.user_id, assignment.uid) != (
        item.employee_id, item.pin, item.uid,
    ):
        raise Conflict("Source assignment changed.")
    user = source.owner(assignment)
    if user.card and any(other.card == user.card and other.uid != user.uid for other in source.users):
        raise Conflict("Duplicate source card. Resolve ownership before transferring.")
    if job.operation == "move" and getattr(source.connection, "faces", 0) > 0:
        raise Unsupported("Cannot verify face credential ownership on this terminal. Use Copy.")
    check_privilege(operator, job, user, source, roles.role_for(assignment.employee))
    slots, cipher = mapped_templates(source, target, assignment, user)
    stamp = signature(item, user, slots, source, target)
    if item.signature and stamp != item.signature:
        raise Conflict("Profile, fingerprints or slot configuration changed after preview.")
    existing, uid, row, present = check_target(target, item, user, slots, cipher)
    return user, slots, cipher, stamp, existing, uid, row, present


def failure(item, error):
    if isinstance(error, (Conflict, Unsupported, Incomplete)):
        reason = str(error)
    elif isinstance(error, EnrollmentProblem):
        reason = "Check fingerprint encryption configuration."
    else:
        reason = f"{item.status}: terminal or storage error ({type(error).__name__}). Reconnect and retry."
    if item.removing:
        status = REMOVAL
    elif not item.writing and isinstance(error, (Conflict, Unsupported, EnrollmentProblem)):
        status = "Conflict" if isinstance(error, Conflict) else "Unsupported"
    else:
        status = "Failed"
    record(item, status, reason)


def synchronize_source_owners(source, keys):
    """Correct corroborated pre-CMS links before a device transfer preview."""
    possible = {}
    for link in source.assignments:
        pin = link.user_id or ""
        if (link.pk in keys and pin.isascii() and pin.isdecimal() and len(pin) <= 19
                and str(int(pin)) == pin and int(pin) != link.employee_id):
            possible[link.pk] = int(pin)
    if not possible:
        return set()
    candidates = Employee.objects.in_bulk(set(possible.values()))
    if not candidates:
        return set()
    directory = Directory(source)
    blocked, changed = set(), set()
    for link in source.assignments:
        pk = possible.get(link.pk)
        if pk not in candidates:
            continue
        person = candidates[pk]
        user = source.by_uid.get(link.uid)
        try:
            if not user or source.owner(link) != user or not directory.legacy_rebind(user, link, person):
                raise Conflict("Verified device registration belongs to a different employee ID.")
            old = rebind_verified(source, [(link, person)])
            changed.update(old)
            changed.add(person.pk)
        except Conflict:
            blocked.add(link.pk)
            link.refresh_from_db()
    if changed:
        reconcile(employee_ids=changed)
        source.assignments = list(DeviceEnrollment.objects.filter(device=source.device).select_related(
            "employee__branch", "employee__department", "employee__terminal_profile"))
    return blocked


def preview(operator, source, target, operation, keys, identities):
    if identities != [source.identity, target.identity]:
        raise Conflict("Terminal identity changed. Reconnect both devices.")
    blocked = synchronize_source_owners(source, keys)
    job = EmployeeTransfer(operator=operator, operation=operation, source=source.device,
                           destination=target.device, identities=digest(*identities))
    items = []
    available_users = target.capacity("users")
    available_fingers = target.capacity("fingers")
    selected = Counter(row.employee_id for row in source.assignments if row.pk in keys)
    for assignment in source.assignments:
        if assignment.pk not in keys:
            continue
        item = TransferItem(transfer=job, employee_id=assignment.employee_id, enrollment_id=assignment.pk,
                            pin=assignment.user_id or "", name=str(assignment.employee), uid=assignment.uid,
                            fingerprint_count=len(source.templates.get(assignment.uid, {})))
        try:
            if assignment.pk in blocked:
                raise Conflict("Verified device registration belongs to a different employee ID.")
            if selected[assignment.employee_id] > 1:
                raise Conflict("Choose one source registration per employee.")
            user, slots, cipher, stamp, existing, uid, row, present = plan(operator, job, item, source, target)
            missing = len(slots) - len(present)
            if not existing and available_users == 0:
                raise Unsupported("Selection exceeds destination user capacity.")
            if available_fingers is not None and missing > available_fingers:
                raise Unsupported("Selection exceeds destination fingerprint capacity.")
            if not existing and available_users is not None:
                available_users -= 1
            if available_fingers is not None:
                available_fingers -= missing
            item.signature = stamp
            item.target_uid = uid if existing else None
            item.status = SYNC if existing and slots == present else "Ready"
        except (Conflict, Unsupported, EnrollmentProblem) as error:
            item.status = "Conflict" if isinstance(error, Conflict) else "Unsupported"
            item.message = str(error) if not isinstance(error, EnrollmentProblem) else "Check fingerprint encryption."
        items.append(item)
    if not items or len(items) != len(keys):
        raise Conflict("Selection changed. Reload the source roster.")
    with transaction.atomic():
        job.save()
        TransferItem.objects.bulk_create(items)
    return job


@transaction.atomic
def persist(target, item, row, user, slots, cipher, operator):
    previous = user.privilege if row and row.verified_uid is not None else None
    if row:
        row = DeviceEnrollment.objects.get(pk=row.pk, device=target.device, employee_id=item.employee_id,
                                           uid=row.uid, user_id=row.user_id)
        local_templates(row, slots, target.mapping, cipher, terminal=target)
    else:
        if DeviceEnrollment.objects.filter(device=target.device, employee_id=item.employee_id).exists():
            raise Conflict("Destination assignment changed during transfer.")
        row = DeviceEnrollment(device=target.device, employee_id=item.employee_id)
    row.uid = row.verified_uid = item.target_uid
    row.user_id = row.verified_pin = item.pin
    row.verified_name = user.name
    row.save()
    role = roles.role_for(row.employee)
    if roles.PRIVILEGE.get(role) != user.privilege:
        raise Conflict("The employee role changed. Verify the destination before continuing.")
    roles.audit(operator, item.employee_id, row, role, roles.verified_status(role, user.privilege),
                before=previous, actual=user.privilege, terminal=target.identity, message="Verified transfer destination.")
    names = {slot: name for name, slot in target.mapping.slots.items()}
    if slots:
        from .exchange_archive import save_sample
        serial = target.connection.get_serialnumber().strip()
        if digest(serial.upper()) != target.identity or target.slots_for(row.uid) != slots:
            raise Incomplete("Destination identity or fingerprint readback changed.")
        for slot, data in slots.items():
            save_sample(row, slot, names[slot], data, cipher, False, serial, target.algorithm(), True)


def verify_target(item, target, user, slots):
    target.refresh()
    actual = target.find(item.pin)
    if actual and actual.privilege != user.privilege:
        raise Incomplete("Privilege Mismatch on destination. Source retained.")
    if (not actual or actual.uid != item.target_uid or profile(actual) != profile(user)
            or target.slots_for(actual.uid) != slots):
        raise Incomplete("Destination profile or fingerprint readback incomplete. Source retained.")


def remove(operator, job, item, source, target):
    source.refresh()
    target.refresh()
    row = destination_assignment(target, item)
    if not row or row.uid != item.target_uid or row.verified_uid != item.target_uid:
        raise Conflict("Verified destination assignment unavailable.")
    user = target.owner(row)
    slots = target.slots_for(user.uid)
    if signature(item, user, slots, source, target) != item.signature:
        raise Conflict("Destination no longer matches the verified transfer.")
    local_templates(row, slots, target.mapping, template_key()[0] if slots else None, require_all=True, terminal=target)
    if source.find(item.pin):
        plan(operator, job, item, source, target)
        if source.connection.delete_user(uid=item.uid) is False:
            raise Incomplete("Terminal declined source removal.")
        source.refresh()
    if source.find(item.pin) or item.uid in source.by_uid or source.slots_for(item.uid):
        raise Incomplete("Cannot confirm source user and fingerprint removal.")
    with transaction.atomic():
        changed = DeviceEnrollment.objects.filter(pk=item.enrollment_id, employee_id=item.employee_id,
                                                  device=job.source, uid=item.uid, user_id=item.pin).update(active=False)
        if changed != 1:
            raise Conflict("Source assignment changed. Review removal.")
        record(item, "Moved successfully", removing=False)


def execute(operator, job, item):
    try:
        record(item, "Reading source data")
        with connected(job.source, job.destination) as (source, target):
            if digest(source.identity, target.identity) != job.identities:
                raise Conflict("Device identity changed. Verify terminal serial numbers.")
            if item.removing:
                remove(operator, job, item, source, target)
                return
            user, slots, cipher, stamp, existing, uid, row, present = plan(operator, job, item, source, target)
            synchronized = existing and slots == present and not item.writing
            record(item, "Registering user", target_uid=uid, writing=True)
            if not existing:
                target.register(uid, user)
                target.refresh()
                existing = target.find(item.pin)
                if existing and existing.privilege != user.privilege:
                    raise Incomplete("Privilege Mismatch on destination registration. Source retained.")
                if not existing or existing.uid != uid or profile(existing) != profile(user) or target.slots_for(uid):
                    raise Incomplete("Destination user registration could not be verified.")
            if present != slots:
                record(item, "Transferring fingerprints")
                target.upload(existing, slots)
            record(item, "Verifying destination")
            verify_target(item, target, user, slots)
            persist(target, item, row, user, slots, cipher, operator)
            if job.operation == "move":
                record(item, "Removing source", removing=True)
                remove(operator, job, item, source, target)
            else:
                record(item, SYNC if synchronized else "Copied successfully")
    except Exception as error:
        failure(item, error)
