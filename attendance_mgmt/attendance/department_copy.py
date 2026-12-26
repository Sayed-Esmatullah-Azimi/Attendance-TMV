"""Copy local employees. A terminal archive is only an optional credential source."""
from collections import Counter, defaultdict

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch
from django.views.decorators.debug import sensitive_variables
from zk.user import User

from . import download_credentials, fingerprint_evidence as evidence, roles, transfer_service
from .branch_assignments import INACTIVE
from .exchange_archive import decrypt, descendant_departments, destination, save_sample, unpack
from .fingerprint_service import pin_key, template_key
from .models import (BranchAssignment, CMSImportBaseline, Device, DeviceEnrollment, Employee,
                     EmployeeExchange, ExchangeEntry, FingerprintTemplate)
from .transfer_devices import Conflict, Incomplete, Unsupported, digest, profile, terminal_identity
from .terminal_provisioning import open_credentials


def people_in_scope(*, templates=False):
    links = DeviceEnrollment.objects.only("employee_id", "user_id")
    if templates:
        links = DeviceEnrollment.objects.prefetch_related("fingerprints")
    return Employee.objects.select_related(
        "terminal_profile").annotate(imported=Exists(CMSImportBaseline.objects.filter(
            table="employees", record_id=OuterRef("pk")))).prefetch_related(Prefetch("enrollments", queryset=links))


def people(branch, department, *, templates=False, department_ids=None):
    ids = department_ids if department_ids is not None else descendant_departments(department.pk)
    return people_in_scope(templates=templates).filter(branch=branch, department_id__in=ids)


def eligible(person):
    return (person.employment_status not in INACTIVE and bool(str(person).strip())
            and roles.PRIVILEGE.get(roles.role_for(person)) == 0)


def valid_pin(pin):
    return (isinstance(pin, str) and 0 < len(pin) <= 24 and pin.isascii()
            and pin.isprintable() and pin == pin.strip())


def local_pin(person):
    pin = getattr(getattr(person, "terminal_profile", None), "user_id", "")
    if pin and pin.strip():
        return pin
    pins = {link.user_id for link in person.enrollments.all() if (link.user_id or "").strip()}
    if len(pins) == 1:
        return pins.pop()
    # Only CMS records have an established employee-number convention.
    return str(person.pk) if person.imported and not pins else ""


def members(branch, department):
    # Count distinct locally stored fingers without loading biometric data into the picker.
    fingers = defaultdict(set)
    records = defaultdict(list)
    ids = descendant_departments(department.pk)
    saved = FingerprintTemplate.objects.filter(enrollment__active=True, enrollment__employee__branch=branch,
        enrollment__employee__department_id__in=ids).select_related("enrollment").defer("ciphertext")
    for fp in saved:
        records[fp.enrollment.employee_id].append(fp)
        fingers[fp.enrollment.employee_id].add(fp.finger)
    for person in people(branch, department, department_ids=ids):
        yield dict(key=person.pk, employee=person.pk, name=str(person).strip(),
                   pin=local_pin(person), count=len(fingers[person.pk]), selectable=eligible(person),
                   fingerprints=evidence.counts(records[person.pk]))


def plan(operator, data, keys, devices):
    branch, dept = destination(data)
    selected = list(people(branch, dept).filter(pk__in=keys))
    if len(devices) != 1 or len(selected) != len(keys) or not all(map(eligible, selected)):
        raise Conflict("Refresh the department and select eligible employees.")
    supplied = data.get("pins", {})
    if not isinstance(supplied, dict):
        raise Conflict("Invalid PIN selection.")
    entries = []
    for person in selected:
        mapped = local_pin(person)
        pin = mapped or supplied.get(str(person.pk))
        if not valid_pin(pin):
            raise Conflict(f"Enter a valid terminal PIN for {person}.")
        entries.append(ExchangeEntry(key=person.pk, employee_id=person.pk, name=str(person).strip(),
                                     device_id=next(iter(devices)), pin=pin, detail={"mapped": bool(mapped)}))
    counts = Counter(pin_key(entry.pin) for entry in entries)
    for entry in entries:
        if counts[pin_key(entry.pin)] > 1:
            entry.status, entry.message = "Conflict", "Selected employees share this PIN."
    job = EmployeeExchange.objects.create(operator=operator, state="Checking", options=dict(
        devices=list(devices), branch=branch.pk, department=dept.pk, department_copy=True))
    for entry in entries:
        entry.job = job
    ExchangeEntry.objects.bulk_create(entries)
    return job


@sensitive_variables()
def credentials(person, entry, terminal):
    local = getattr(person, "terminal_profile", None)
    card = getattr(local, "card_number", "")
    password = ""
    notes = []
    archives = DeviceEnrollment.objects.filter(employee=person, user_id=entry.pin, archive__isnull=False).select_related(
        "archive").order_by("-archive__downloaded")
    for link in archives:
        current = link.archive.manifest.get("credential_version") == download_credentials.VERSION
        if (not download_credentials.bound(link.archive, link) or link.archive.warning
                or not (current or link.archive.manifest.get("complete"))):
            continue
        try:
            saved = unpack(link.archive, template_key()[0])
        except Exception:
            notes.append("Saved credentials could not be authenticated.")
            break
        if saved.name == link.verified_name and saved.privilege == 0:
            card_observed = download_credentials.observation(link.archive, "card")
            password_observed = download_credentials.observation(link.archive, "password")
            if card_observed == "registered":
                card = card or str(saved.card)
            elif card_observed in ("conflict", "unknown"):
                notes.append("Saved card could not be confirmed.")
            if password_observed == "registered" and not getattr(local, "password_hash", ""):
                password = saved.password
            elif password_observed == "reset" or getattr(local, "password_hash", ""):
                notes.append("Set the password on the destination terminal.")
        elif saved.privilege != 0:
            notes.append("Source administrator credentials were not copied.")
        break
    pending = getattr(local, "provisioning", None)
    if pending and local.user_id == entry.pin:
        try:
            pending_card, pending_password = open_credentials(pending, local, template_key())
            card = getattr(local, "card_number", "") or pending_card or card
            if not local.password_hash:
                password = pending_password or password
        except Exception:
            notes.append("Locally saved terminal credentials could not be authenticated.")
    if card and not (card.isascii() and card.isdecimal() and int(card) < 2**32):
        notes.append("Card format unsupported.")
        card = ""
    if password and (not password.isascii() or not password.isprintable() or not password.strip("*")
                     or len(password) > (5 if terminal.adapter.numeric_pin else 8)):
        notes.append("Password format unsupported.")
        password = ""
    return User(0, entry.name, 0, password, "0" if terminal.adapter.numeric_pin else "",
                entry.pin, int(card or 0)), notes


@sensitive_variables()
def copy_fingers(person, entry, t, user, row, serial):
    samples = [(link, fp) for link in person.enrollments.all() if link.pk != row.pk
               for fp in link.fingerprints.all()]
    if not samples:
        return ""
    if entry.status == "Transferred":
        t.refresh()
        actual = t.find(entry.pin)
        if not actual or actual.uid != user.uid or profile(actual) != profile(user):
            raise Conflict("Registration changed.")
    cipher = template_key()[0]
    version = t.algorithm()
    candidates = defaultdict(set)
    pending, incompatible, invalid = set(), set(), set()
    recovery = getattr(t, "recovery", None)
    for link, fp in samples:
        state = evidence.status(fp, t.mapping, version)
        if state == evidence.PENDING and recovery and recovery.accepts(fp):
            state = (evidence.READY if recovery.proofs[fp.pk][2] == version
                     and not t.mapping.problem_for(fp.finger) else evidence.INCOMPATIBLE)
        if state != evidence.READY:
            {evidence.PENDING: pending, evidence.INCOMPATIBLE: incompatible,
             evidence.INVALID: invalid}[state].add(fp.finger)
            continue
        try:
            raw = decrypt(fp, cipher)
        except Exception:
            pending.add(fp.finger)
            continue
        if not evidence.problem(raw, version, native=isinstance(t.connection, evidence.ZK)):
            candidates[fp.finger].add(raw)
        else:
            incompatible.add(fp.finger)
    slots = {t.mapping.slots[finger]: next(iter(values)) for finger, values in candidates.items()
             if len(values) == 1}
    present = t.slots_for(user.uid)
    missing = {slot: raw for slot, raw in slots.items() if slot not in present}
    if missing:
        if (t.capacity("fingers") or 0) < len(missing):
            return "Insufficient fingerprint capacity."
        # The SDK rewrites the user along with the templates. Require an exact profile.
        t.validate_format(user)
        transfer_service.local_templates(row, present, t.mapping, cipher, terminal=t)
        if terminal_identity(t.connection) != t.identity:
            raise Conflict("Terminal changed.")
        t.upload(user, missing)
        transfer_service.verify_target(entry, t, user, {**present, **missing})
    if terminal_identity(t.connection) != t.identity:
        raise Conflict("Terminal changed.")
    verified = {slot: raw for slot, raw in slots.items() if t.slots_for(user.uid).get(slot) == raw}
    with transaction.atomic():
        for finger, slot in t.mapping.slots.items():
            if slot in verified:
                save_sample(row, slot, finger, verified[slot], cipher, False, serial, version, True)
    entry.fingerprints = len(verified)
    unresolved = {fp.finger for _, fp in samples} - {name for name, slot in t.mapping.slots.items() if slot in verified}
    entry.detail["pending_slots"] = len(pending & unresolved)
    reasons = []
    for label, names in ((evidence.PENDING, pending), (evidence.INVALID, invalid),
                         (evidence.INCOMPATIBLE, incompatible), ("Conflicting", unresolved - pending - invalid - incompatible)):
        if names & unresolved:
            reasons.append(f"{label}: {len(names & unresolved)}")
    return "Fingerprints - " + ", ".join(reasons) if reasons else ""


@sensitive_variables()
def copy_employee(job, entry, t, serial, checking):
    person = people(*destination(job.options), templates=not checking,
                    department_ids=t.department_ids).filter(pk=entry.employee_id).first()
    if (not person or not eligible(person) or str(person).strip() != entry.name
            or local_pin(person) != (entry.pin if entry.detail["mapped"] else "")):
        raise Conflict("Employee identity, eligibility or department changed. Select again.")
    if BranchAssignment.objects.filter(employee=person, device=t.device, excluded=True).exists():
        raise Conflict("Employee explicitly excluded from this terminal.")
    existing = t.find(entry.pin)
    if existing:
        row = transfer_service.destination_assignment(t, entry)
        if not row or row.registration_status != "Verified" or t.owner(row).privilege != 0:
            raise Conflict("Destination PIN has no matching verified employee.")
        desired, notes = credentials(person, entry, t)
        if desired.card and desired.card != existing.card:
            notes.append("Destination card differs. Existing credentials retained.")
        if desired.password and desired.password != existing.password:
            notes.append("Destination password differs. Existing credentials retained.")
        user, uid = existing, existing.uid
    else:
        retired = DeviceEnrollment.all_objects.filter(device=t.device, active=False)
        if any(pin and pin_key(pin) == pin_key(entry.pin) for pin in retired.values_list("user_id", flat=True)):
            raise Conflict("Archived destination PIN requires review.")
        user, notes = credentials(person, entry, t)
        if user.card and any(other.card == user.card for other in t.users):
            notes.append("Card already assigned on destination. Card skipped.")
            user.card = 0
        entry.removing = False
        _, uid, row, _ = transfer_service.check_target(t, entry, user, {}, None)
        if t.capacity("users") is None:
            raise Unsupported("Unable to verify user capacity.")
    stamp = digest(t.identity, t.device.ip, profile(user), row.pk if row else None,
                   existing.uid if existing else None, t.mapping.slots)
    if checking:
        if not existing and t.reserved_users >= t.capacity("users"):
            raise Unsupported("Not enough user capacity.")
        if user.card and user.card in t.planned_cards:
            raise Conflict("Another selected employee uses this card.")
        t.planned_cards.add(user.card)
        t.reserved_users += int(not existing)
        entry.stamp, entry.status = stamp, "Ready"
        return
    if (not entry.detail.get("reviewed") or entry.stamp != stamp or terminal_identity(t.connection) != t.identity
            or not Device.objects.filter(pk=t.device.pk, ip=t.device.ip).exists()):
        raise Conflict("Destination or credentials changed. Select again.")
    entry.target_uid = uid
    card_verified = False
    password_verified = False
    if not existing:
        t.register(uid, user)
        t.refresh(roster_only=True)
        actual = t.find(entry.pin)
        if (not actual or actual.uid != uid or actual.user_id != user.user_id
                or actual.name != user.name or actual.privilege != user.privilege
                or terminal_identity(t.connection) != t.identity):
            raise Incomplete("Registration could not be verified on the destination.")
        card_verified = bool(user.card and actual.card == user.card)
        password_verified = bool(user.password and actual.password == user.password)
        if actual.card != user.card:
            notes.append("Card did not match destination readback.")
        if actual.password != user.password:
            notes.append("Password did not match destination readback. Verify or reset it on the terminal.")
        with transaction.atomic():
            transfer_service.persist(t, entry, row, actual, {}, None, job.operator)
            row = DeviceEnrollment.objects.get(device=t.device, employee=person, uid=uid)
        user = actual
    else:
        card_verified = bool(desired.card and user.card == desired.card)
        password_verified = bool(desired.password and user.password == desired.password)
    entry.status = "Already Exists" if existing else "Transferred"
    entry.detail.update(card_verified=card_verified, password_verified=password_verified,
                        verified_role=user.privilege)
    entry.fingerprints = 0
    try:
        note = copy_fingers(person, entry, t, user, row, serial)
    except Exception:
        note = "Fingerprint restoration could not be verified."
    if note:
        notes.append(note)
    if user.card or user.password:
        try:
            if not download_credentials.save_destination(t, serial, row, user):
                notes.append("Some destination credentials could not be backed up locally.")
        except Exception:
            notes.append("Destination credential backup could not be verified.")
    entry.detail.update(finger_note=note, count=entry.fingerprints)
    entry.message = " ".join(["Registration verified.", *notes])[:255]
    entry.detail["warning"] = bool(notes)
