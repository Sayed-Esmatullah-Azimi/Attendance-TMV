"""Background download and copy. Only the copy path has terminal write operations."""
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from threading import Thread
from time import monotonic

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from zk.user import User

from . import department_copy, download_credentials, download_picker, fingerprint_evidence as evidence, fingerprint_recovery, roles, transfer_service
from .branch_assignments import INACTIVE, batch_memberships
from .exchange_archive import (Directory, DownloadBatch, NeedsReview, OutsideHierarchy, algorithm, collect, decrypt, download,
                               identity_stamp, source_stamp, unpack, describe_samples, destination)
from .download_people import commit_people
from .fingerprint_device import DeviceBusy, exclusive_device
from .fingerprint_service import EnrollmentProblem, template_key, pin_key
from .models import Device, DeviceEnrollment, EmployeeExchange, ExchangeEntry, FingerprintSync, TerminalArchive
from .organization import backup_database
from .transfer_devices import (Conflict, Disconnected, Incomplete, Unsupported, connected, digest, locked,
                               profile, terminal_identity)

BUSY = ("Counting", "Scanning", "Checking", "Running", "Downloading")
RETRY = ("Failed", "Partial", "Offline", "Busy")
BLOCKED = ("Conflict", "Unsupported", "Needs Review", "Genuine Conflict", "Outside Hierarchy")


def allowed(user):
    return user.is_active and user.is_superuser and user.is_staff


def problem(error):
    if isinstance(error, IntegrityError):
        return "Failed", "Database constraint rejected this registration. Check duplicate identifiers."
    if isinstance(error, DatabaseError):
        return "Failed", "Database operation failed. Check database access and locks."
    if isinstance(error, EnrollmentProblem):
        return "Failed", "Fingerprint encryption configuration could not be verified."
    if isinstance(error, PermissionDenied):
        return "Failed", "Download permission is no longer available."
    if isinstance(error, TimeoutError):
        return "Failed", "Device read timed out."
    if isinstance(error, DeviceBusy):
        return "Busy", "Device is in use. Retry after the current operation."
    if isinstance(error, Disconnected):
        return "Offline", "Cannot connect. Check terminal power and network."
    if isinstance(error, (Unsupported, Conflict, Incomplete)):
        return ("Unsupported" if isinstance(error, Unsupported) else
                "Conflict" if isinstance(error, Conflict) else "Failed"), str(error)
    return "Failed", "Read, encryption or verification failed. Check connectivity and the configured key."


def guard(job):
    current = EmployeeExchange.objects.select_related("operator").only("cancelled", "operator").get(pk=job.pk)
    job.cancelled, job.operator = current.cancelled, current.operator
    if not allowed(job.operator):
        raise PermissionDenied
    return not job.cancelled


def check_device(t):
    known = roles.terminal_binding(t.device.pk)
    if known and known != t.identity:
        raise Conflict("Serial differs from the verified terminal.")
    serial = t.connection.get_serialnumber().strip()
    if digest(serial.upper()) != t.identity:
        raise Conflict("Device identity changed.")
    if FingerprintSync.objects.filter(device=t.device, enabled=True).exclude(serial__iexact=serial).exists():
        raise Conflict("Serial differs from the approved backup device.")
    if TerminalArchive.objects.filter(enrollment__device=t.device).exclude(serial__iexact=serial).exists():
        raise Conflict("Device serial differs from the local archive.")
    return serial


def entry_for(job, t, directory, user, choice=None):
    detail = dict(uid=user.uid, source_stamp=source_stamp(t, user))
    if not job or not job.options.get("essential"):
        detail.update(card=bool(user.card), password=bool(user.password), privilege=user.privilege,
                      count=None, finger_state="Identity verification required")
    entry = ExchangeEntry(job=job, device_id=t.device.pk, key=user.uid, name=user.name, pin=user.user_id,
                          detail=detail)
    try:
        if user.card and directory.card_counts[user.card] > 1:
            raise Conflict("Duplicate terminal card.")
        person, link = directory.match(user, choice)
        entry.employee_id = person.pk if person else None
        entry.stamp = identity_stamp(t, user, person, link)
        entry.status = "Existing Employee" if link else "Automatically Matched" if person else "New Employee"
        if person:
            entry.detail.update(finger_state="Not yet checked", assigned=person.pk in directory.members,
                                automatic=not link or link.registration_status != "Verified")
            if entry.detail["automatic"]:
                entry.status = "Automatically Matched"
        if link and link.registration_status == "Verified":
            entry.detail["verified"] = True
            entry.detail["archive"] = link.pk
    except OutsideHierarchy as exc:
        entry.status, entry.message = "Outside Hierarchy", str(exc)
    except NeedsReview as exc:
        entry.status, entry.message = "Needs Review", str(exc)
        entry.detail["candidates"] = {str(pk): reasons for pk, reasons in exc.candidates.items()}
    except (Conflict, Unsupported) as exc:
        entry.status, entry.message = "Genuine Conflict", str(exc)
    return entry


def roster(job, t, directory=None):
    directory = directory or Directory(t, job.options.get("department") if job and job.options.get("exact_hierarchy") else None)
    rows = [entry_for(job, t, directory, u) for u in t.by_uid.values()]
    names = Counter(" ".join(r.name.casefold().split()) for r in rows)
    seen = Counter(r.employee_id for r in rows if r.employee_id)
    for row in rows:
        if ((row.status == "New Employee" and names[" ".join(row.name.casefold().split())] > 1)
                or (row.employee_id and seen[row.employee_id] > 1)):
            row.status, row.message = "Genuine Conflict", "Multiple possible identities. Review PIN ownership."
    return rows


def stage(job, label, done=0, total=0):
    if job.state == "Downloading":
        if job.options.get("stage") != label:
            job.options["stage_started"] = timezone.now().timestamp()
        job.options.update(stage=label, stage_done=done, stage_total=total)
        job.save(update_fields=["options", "updated"])


@contextmanager
def timed(job, name):
    started = monotonic()
    try:
        yield
    finally:
        metrics = job.options.setdefault("timings_ms", {})
        metrics[name] = metrics.get(name, 0) + round((monotonic() - started) * 1000)


def read_fingers(job, t, authorized, verify=None, *, index=None, expected=None, allow_mixed_bulk=False):
    label = "Verifying fingerprints" if verify is not None else "Retrieving fingerprints"
    stage(job, label, 0, len(authorized) if verify is not None or authorized != set(t.by_uid) else 0)
    last = monotonic()
    done = 0
    essential = job.options.get("essential")

    def advance(checked, total):
        nonlocal last
        now = monotonic()
        if checked == 0 or checked == total or now - last >= .5:
            stage(job, label, checked, total)
            last = now
            return guard(job)
        return True

    def proceed():
        nonlocal last, done
        now = monotonic()
        if essential:
            return advance(0, 0) if now - last >= .5 else True
        if now - last >= 1:
            stage(job, label, done, len(authorized))
            last = now
        done += 1
        return guard(job)

    if not guard(job):
        return {}
    # Only use a bulk second read if both passes authorize the entire directory.
    with timed(job, "verification" if verify is not None else "retrieval"):
        return collect(t, authorized, proceed, verify=verify, index=index, expected=expected,
                       advance=advance if essential else None, allow_mixed_bulk=allow_mixed_bulk)


def inspect_source(device):
    if Device.objects.filter(ip=device.ip).exclude(pk=device.pk).exists():
        raise Conflict("Duplicate terminal address.")
    with exclusive_device(f"attendance-{device.pk}"), locked(device), connected(
            device, roster_only=True) as (terminal,):
        check_device(terminal)
        return len(terminal.users), terminal.identity


def download_all(job, terminal, serial):
    if job.options.get("expected_identity", terminal.identity) != terminal.identity:
        raise Conflict("Source device changed. Select it again.")
    # Keep the roster and both verification reads within the same locked session.
    if not job.options.get("listed"):
        stage(job, "Matching employees")
        rows = roster(job, terminal)
        if job.options.get("essential"):
            chosen = job.options["selected"]
            current = {download_picker.row_key(terminal.by_uid[row.key]): row for row in rows}
            rows = []
            for key in chosen:
                if key not in current:
                    continue
                row = current[key]
                if row.status not in BLOCKED and job.options["stamps"].get(key) != row.stamp:
                    row.status, row.message = "Conflict", "Local identity or assignment changed. Browse again."
                rows.append(row)
            invalid = {download_picker.row_key(u) for u in terminal.users if u.uid not in terminal.by_uid}
            job.options["changed"] = [
                [*person, "Missing PIN or ambiguous device UID." if key in invalid
                 else "Device registration changed. Reopen the employee list."]
                for key, person in chosen.items() if key not in current]
        for row in rows:
            if row.status not in BLOCKED:
                row.status = "Pending"
        with transaction.atomic():
            ExchangeEntry.objects.bulk_create(rows)
            job.options.update(listed=True, identity=terminal.identity)
            job.save(update_fields=["options"])
    if job.options["identity"] != terminal.identity:
        raise Conflict("Device identity changed during the download.")
    pending = list(job.entries.filter(status="Pending"))
    if pending and job.options.get("essential"):
        if terminal_identity(terminal.connection) != terminal.identity:
            raise Conflict("Source device changed before saving.")
        stage(job, "Saving employees")
        with timed(job, "save_employees"):
            commit_people(job, terminal, pending, guard, problem)
        if guard(job):
            stage(job, "Saving secure credentials")
            with timed(job, "save_credentials"):
                selected = list(job.entries.filter(pk__in=[entry.pk for entry in pending], detail__saved=True))
                download_credentials.save(job, terminal, serial, selected)
        pending = list(job.entries.filter(status="Pending"))
    if pending and guard(job):
        read_source(job, terminal, pending, serial)


def scan(job, t):
    rows = roster(job, t)
    verified = [r.key for r in rows if r.employee_id and r.status not in BLOCKED]
    # pyzk has no per-user count API. Avoid 10 slot reads per person on mixed rosters.
    samples = collect(t, verified, lambda: guard(job)) if len(verified) == len(rows) else {}
    if len(verified) < len(rows) and getattr(t.connection, "fingers", None) == 0:
        for row in rows:
            if row.key in verified:
                row.detail.update(count=0, finger_state="No fingerprints registered")
    for row in rows:
        if row.key in samples:
            group = samples[row.key]
            row.detail.update(describe_samples(group))
            archive = TerminalArchive.objects.filter(enrollment_id=row.detail.get("archive")).first()
            if archive and not group.problem and not archive.warning:
                expected = {str(k): digest(v) for k, v in group.slots.items()}
                if expected == {k: v[1] for k, v in archive.manifest["slots"].items()}:
                    try:
                        cipher = template_key()[0]
                        actual = {str(fp.slot): digest(decrypt(fp,cipher)) for fp in archive.enrollment.fingerprints.all()}
                        if actual == expected and profile(unpack(archive, cipher)) == profile(t.by_uid[row.key]):
                            row.status = "Already Downloaded"
                        else:
                            row.status = "Ready to Download"
                    except Exception:
                        row.status, row.message = "Genuine Conflict", "Local archive authentication failed."
                else:
                    row.status = "Ready to Download"
    job.options = {"total": getattr(t.connection, "fingers", None), "identity": t.identity}
    with transaction.atomic():
        job.entries.all().delete()
        ExchangeEntry.objects.bulk_create(rows)
        job.save(update_fields=["options"])


def check_counts(job, t):
    directory = Directory(t)
    entries = list(job.entries.filter(key__in=job.options["count_keys"]).exclude(status__in=BLOCKED))
    valid = {}
    for entry in entries:
        user = t.by_uid.get(entry.key)
        if not user or not entry.employee_id or entry_for(
                job, t, directory, user, entry.detail.get("choice")).stamp != entry.stamp:
            entry.status, entry.message = "Genuine Conflict", "Identity changed. Refresh the roster."
            entry.save()
            continue
        valid[entry.key] = entry
    # One directory read when all identities are eligible. Otherwise checkpoint
    # small selective batches, so cancellation doesn't wait for the entire roster.
    keys = list(valid)
    batch = len(keys) if keys and set(keys) == set(t.by_uid) else 5
    for start in range(0, len(keys), batch):
        if not guard(job):
            return
        groups = collect(t, keys[start:start + batch], lambda: guard(job))
        if terminal_identity(t.connection) != t.identity:
            raise Conflict("Terminal changed during fingerprint check.")
        if not guard(job):
            return
        for uid, group in groups.items():
            valid[uid].detail.update(describe_samples(group))
        job.options["checked"] = start + len(groups)
        with transaction.atomic():
            ExchangeEntry.objects.bulk_update([valid[k] for k in groups], ["detail"])
            job.save(update_fields=["options"])


def read_source(job, t, entries, serial):
    scope = job.options.get("department") if job.options.get("exact_hierarchy") else None
    directory = Directory(t, scope)
    selected = {}
    for entry in entries:
        user = t.by_uid.get(entry.key)
        current = entry_for(job, t, directory, user, entry.detail.get("choice")) if user else None
        if not current or not current.stamp or current.stamp != entry.stamp:
            entry.status, entry.message = "Conflict", "Identity changed. Refresh the device list."
            entry.save()
        else:
            selected[entry.key] = entry
    if not guard(job):
        return
    version = algorithm(t)
    # A full directory can be inspected only if every additional owner is already verified.
    authorized = set(selected)
    blocked = set(job.entries.filter(status__in=BLOCKED).values_list("key", flat=True))
    # Never broaden a retry to include successful registrations.
    for user in (() if job.options.get("retry_of") or job.options.get("essential") else t.users):
        if user.uid not in selected and user.uid not in blocked:
            other = entry_for(job, t, directory, user)
            if other.employee_id:
                authorized.add(user.uid)
    if authorized != set(t.by_uid):
        authorized = set(selected)
    selective = len(authorized) != len(t.users) or authorized != set(t.by_uid)
    essential = job.options.get("essential")
    # An explicit All Users selection covering nearly the whole unambiguous
    # roster can use the terminal's fast directory read. Never retain or save
    # templates belonging to the excluded users.
    mixed_bulk = bool(essential and job.options.get("scope") == "all" and t.users
                      and len(t.by_uid) == len(t.users)
                      and len(authorized) * 100 >= len(t.users) * 85)
    positions = {} if essential and selective and not mixed_bulk and evidence.ranged_reader(t.connection) else None
    first = read_fingers(job, t, authorized, index=positions, allow_mixed_bulk=mixed_bulk)
    if not guard(job):
        return
    stage(job, "Rechecking employee identity")
    with timed(job, "roster_recheck"):
        t.refresh(roster_only=True)
    directory = Directory(t, scope)
    for uid in authorized - set(selected):
        if uid not in t.by_uid or not entry_for(job, t, directory, t.by_uid[uid]).employee_id:
            raise Conflict("Directory authorization changed.")
    for uid, entry in list(selected.items()):
        if uid not in t.by_uid or entry_for(job, t, directory, t.by_uid[uid], entry.detail.get("choice")).stamp != entry.stamp:
            entry.status, entry.message = "Conflict", "Employee changed during download. Preview again."
            entry.save()
            del selected[uid]
            authorized.discard(uid)
    if terminal_identity(t.connection) != t.identity:
        raise Conflict("Read interrupted or terminal changed.")
    if not guard(job):
        return
    if not selective and len(authorized) == len(t.users) and authorized == set(t.by_uid):
        stage(job, "Verifying fingerprints")
        with timed(job, "verification"):
            if essential:
                with evidence.bounded_socket(t.connection):
                    second = collect(t, authorized, lambda: guard(job))
            else:
                second = collect(t, authorized, lambda: guard(job))
    elif essential and not any(group.slots for group in first.values()):
        second = first
    else:
        second = read_fingers(job, t, authorized, first, expected=positions, allow_mixed_bulk=mixed_bulk)
    if not guard(job):
        return
    if terminal_identity(t.connection) != t.identity:
        raise Conflict("Device serial changed.")
    stage(job, "Saving fingerprints" if essential else "Saving employees")
    cipher = template_key()[0] if not essential or any(g.slots for g in first.values()) else None
    rows = list(selected.values())
    for entry in rows:
        uid = entry.key
        group = first[uid]
        group.reconcile(second[uid])
        entry.detail.update(verified_slots=len(group.attested),
                            pending_slots=len(group.slots) - len(group.attested))

    def persist(chunk):
        with transaction.atomic(), batch_memberships():
            directory.current()
            batch = DownloadBatch(t, job.options, chunk, cipher)
            for entry in chunk:
                try:
                    download(t, entry, job.options, first[entry.key], version, serial, directory, batch)
                except Exception as exc:
                    entry.refresh_from_db()
                    entry.status, entry.message = problem(exc)
                    entry.save()
            batch.flush(first)

    size = 32 if essential else 16
    for start in range(0, len(rows), size):
        if not guard(job):
            return
        chunk = rows[start:start + size]
        try:
            with timed(job, "save_fingerprints"):
                persist(chunk)
        except Exception:
            if not essential:
                raise
            # A batch readback failure rolls back the whole chunk. Isolate
            # the bad registration without reading the physical terminal again.
            t.assignments = list(DeviceEnrollment.objects.filter(device=t.device).select_related('employee__terminal_profile'))
            directory = Directory(t, scope)
            for entry in chunk:
                entry.refresh_from_db()
                try:
                    persist([entry])
                except Exception as exc:
                    entry.refresh_from_db()
                    entry.status, entry.message = problem(exc)
                    entry.save()


def available(link):
    try:
        archive = link.archive
    except TerminalArchive.DoesNotExist:
        return "Download a verified device profile first."
    if link.employee.employment_status in INACTIVE or not link.active:
        return "Inactive registration."
    if link.registration_status != "Verified":
        return "Registration needs verification."
    if archive.manifest.get("role") not in (0, 14):
        return "Read-only terminal privilege. This SDK cannot restore it safely."
    if archive.warning or not archive.manifest.get("complete"):
        return archive.warning or "Incomplete backup."
    if hasattr(link, "saved_count") and link.saved_count != len(archive.manifest.get("slots", {})):
        return "Local fingerprints changed. Download again."
    if roles.PRIVILEGE.get(roles.role_for(link.employee)) != archive.manifest.get("role"):
        return "Terminal role changed. Download again."
    return ""


@sensitive_variables()
def restore(job, entry, t, checking):
    link = DeviceEnrollment.objects.select_related("employee__terminal_profile", "archive").get(pk=entry.key)
    if job.options.get("department") and (
            link.employee.department_id != job.options["department"]
            or link.employee.branch_id != job.options["branch"]):
        raise Conflict("Employee department changed. Select the department again.")
    issue = available(link)
    if issue:
        raise Unsupported(issue)
    archive = link.archive
    if digest(archive.serial.upper()) == t.identity or link.device_id == t.device.pk:
        raise Conflict("Choose a different destination.")
    cipher = template_key()[0]
    user = unpack(archive, cipher)
    if (link.employee_id != entry.employee_id or user.user_id != entry.pin or user.name != link.verified_name
            or digest(archive.sealed, link.pk, link.employee_id) != entry.stamp):
        raise Conflict("Local archive changed. Preview again.")
    if user.privilege and not job.operator.has_perms(("attendance.transfer_privileged","attendance.assign_supervisor")):
        raise Conflict("Supervisor transfer permission required.")
    slots = {}
    manifest = archive.manifest["slots"]
    local = getattr(link.employee, "terminal_profile", None)
    if local and ((local.verification_mode == "fingerprint" and not manifest)
                  or (local.verification_mode == "card" and not user.card)
                  or (local.verification_mode == "password" and not user.password)
                  or (local.card_number and str(user.card) != local.card_number.lstrip("0"))):
        raise Conflict("Required credential missing or changed.")
    if manifest and (not callable(getattr(t.connection,"save_user_template",None))
                     or user.name.encode(User.encoding) != user.name.encode(t.connection.encoding)):
        raise Unsupported("Destination cannot safely upload these templates.")
    if manifest and (not archive.algorithm or archive.algorithm != t.algorithm()):
        raise Unsupported("Fingerprint algorithms differ.")
    for fp in link.fingerprints.all():
        data = decrypt(fp, cipher)
        if (evidence.status(fp) != evidence.READY or fp.source_serial != archive.serial
                or fp.source_uid != link.uid or fp.source_pin != link.user_id or fp.algorithm != archive.algorithm):
            raise Conflict("Fingerprint origin or verification has changed.")
        if manifest.get(str(fp.slot)) != [fp.finger, digest(data)]:
            raise Conflict("Local fingerprint changed. Download again.")
        if t.mapping.problem_for(fp.finger):
            raise Unsupported("Destination has no verified mapping for " + fp.finger_label)
        slots[t.mapping.slots[fp.finger]] = data
    if len(slots) != len(manifest):
        raise Conflict("Missing local fingerprint slots.")
    if t.capacity("users") is None or (slots and t.capacity("fingers") is None):
        raise Unsupported("Unable to verify available capacity.")
    stamp = digest(t.identity, t.device.ip, t.mapping.slots, t.version if slots else None)
    if entry.detail.get("terminal") not in (None, stamp):
        raise Conflict("Destination changed after preview.")
    entry.detail["terminal"] = stamp
    entry.removing = False
    existing, uid, row, present = transfer_service.check_target(t, entry, user, slots, cipher)
    if checking:
        if pin_key(entry.pin) in t.planned_pins or (user.card and user.card in t.planned_cards):
            raise Conflict("Another selected profile uses the same PIN or card.")
        additional = len(slots) - len(present)
        if not existing and t.reserved_users >= t.capacity("users"):
            raise Unsupported("Not enough user capacity for this batch.")
        if additional and t.reserved_slots + additional > t.capacity("fingers"):
            raise Unsupported("Not enough fingerprint capacity for this batch.")
        t.planned_pins.add(pin_key(entry.pin))
        t.planned_cards.add(user.card)
        t.reserved_users += int(not existing)
        t.reserved_slots += additional
        entry.status = "Ready"
        entry.message = "Already synchronized" if existing and slots == present else "Compatible"
        entry.fingerprints = len(slots)
        return
    if not entry.detail.get("reviewed") or terminal_identity(t.connection) != t.identity:
        raise Conflict("Destination review required.")
    unchanged = existing and slots == present and not entry.writing
    entry.target_uid = uid
    entry.writing = True
    entry.save(update_fields=["target_uid", "writing"])
    if not existing:
        t.register(uid, user)
        t.refresh()
        existing = t.find(entry.pin)
        if not existing or existing.uid != uid or profile(existing) != profile(user) or t.slots_for(uid):
            raise Incomplete("Destination registration readback failed.")
    if slots != present:
        t.upload(existing, slots)
    transfer_service.verify_target(entry, t, user, slots)
    if terminal_identity(t.connection) != t.identity:
        raise Conflict("Destination serial changed.")
    with transaction.atomic():
        transfer_service.persist(t, entry, row, user, slots, cipher, job.operator)
        saved = DeviceEnrollment.objects.get(device=t.device, employee_id=link.employee_id, uid=uid)
        transfer_service.local_templates(saved, slots, t.mapping, cipher, require_all=True, terminal=t)
        entry.status = "Already Exists" if unchanged else "Transferred"
        entry.message = "Destination verified."
        entry.save()


def pending_sources(job, device, entries):
    # Read only unresolved fingers for the authorized selection. The original records
    # remain untouched until the operator runs the backed-up recovery command.
    from django.db.models import Exists, OuterRef
    people = department_copy.people(*destination(job.options)).filter(pk__in=[e.employee_id for e in entries])
    selected = [p.pk for p in people if department_copy.eligible(p)]
    sources = fingerprint_recovery.records().filter(
        enrollment__employee_id__in=selected, enrollment__active=True).exclude(enrollment__device=device)
    known = sources.filter(enrollment__employee_id=OuterRef("enrollment__employee_id"),
                           finger=OuterRef("finger"), valid=True, verified_at__isnull=False)
    pending = sources.filter(valid__isnull=True).exclude(Exists(known))
    if not pending.exists():
        return None
    last = 0

    def progress(pk, done, total):
        nonlocal last
        if done == total or monotonic() - last > 1:
            job.options["revalidation"] = dict(device=pk, done=done, total=total)
            job.save(update_fields=["options"])
            last = monotonic()
    try:
        return fingerprint_recovery.preview(pending, retries=0, progress=progress, allowed=lambda: guard(job))
    except Exception:
        # Optional recovery must never prevent basic verified registration.
        return None
    finally:
        job.options.pop("revalidation", None)
        job.save(update_fields=["options"])


@sensitive_variables()
def process(job, device, entries):
    if Device.objects.filter(ip=device.ip).exclude(pk=device.pk).exists():
        raise Conflict("Duplicate terminal address.")
    if job.options.get("essential"):
        started = monotonic()
        with download_picker.session(device, job.options, {entry.key for entry in entries}) as t:
            job.options.setdefault("timings_ms", {})["session_and_roster"] = round((monotonic() - started) * 1000)
            # Count native SDK protocol commands without logging their contents.
            send = getattr(t.connection, "_ZK__send_command", None)
            if send:
                def measured_send(*args, **kwargs):
                    job.options["sdk_commands"] = job.options.get("sdk_commands", 0) + 1
                    return send(*args, **kwargs)
                t.connection._ZK__send_command = measured_send
            try:
                serial = check_device(t)
                download_all(job, t, serial)
            finally:
                if send:
                    t.connection._ZK__send_command = send
        return
    recovery = None
    if job.options.get("department_copy") and job.state == "Running":
        recovery = pending_sources(job, device, entries)
    with exclusive_device(f"attendance-{device.pk}"), locked(device), connected(
            device, roster_only=bool(job.source_id)) as (t,):
        t.recovery = recovery
        if job.options.get("department_copy"):
            t.department_ids = department_copy.descendant_departments(job.options["department"])
        serial = check_device(t)
        if job.state == "Downloading":
            download_all(job, t, serial)
        elif job.state == "Scanning":
            scan(job, t)
        elif job.source_id:
            if t.identity != job.options["identity"]:
                raise Conflict("Device changed. Scan again.")
            if job.state == "Counting":
                check_counts(job, t)
            else:
                read_source(job, t, entries, serial)
        else:
            t.planned_pins, t.planned_cards = set(), set()
            t.reserved_users = t.reserved_slots = 0
            for entry in entries:
                if not guard(job):
                    return
                try:
                    if job.state == "Running":
                        t.refresh()
                    if job.options.get("department_copy"):
                        department_copy.copy_employee(job, entry, t, serial, job.state == "Checking")
                    else:
                        restore(job, entry, t, job.state == "Checking")
                except Exception as exc:
                    entry.status, entry.message = problem(exc)
                entry.save()


def run(pk):
    with exclusive_device("exchange-" + str(pk)):
        job = EmployeeExchange.objects.get(pk=pk)
        if job.state not in BUSY:
            return
        try:
            if not guard(job):
                job.entries.filter(status="Pending").update(status="Cancelled")
                job.state = "Cancelled"
                job.save(update_fields=["state", "updated"])
                return
            essential = job.options.get("essential")
            if (job.source_id and job.state in ("Running", "Downloading") and not job.backup
                    and (not essential or job.options.get("reassign"))):
                stage(job, "Backing up database")
                job.backup = backup_database("before-employee-download")
                job.save(update_fields=["backup"])
            devices = [job.source_id] if job.source_id else job.options["devices"]
            for key in devices:
                if not guard(job):
                    break
                pending = job.entries.filter(device_id=key, status="Pending")
                if job.state not in ("Scanning", "Counting", "Downloading") and not pending.exists():
                    continue
                try:
                    stage(job, "Connecting and reading employees")
                    queries = 0
                    def count_query(execute, sql, params, many, context):
                        nonlocal queries
                        queries += 1
                        return execute(sql, params, many, context)
                    started = monotonic()
                    try:
                        with connection.execute_wrapper(count_query):
                            process(job, Device.objects.get(pk=key), list(pending))
                    finally:
                        if essential:
                            job.options["db_queries"] = queries
                            job.options.setdefault("timings_ms", {})["processing"] = round((monotonic()-started)*1000)
                except Exception as exc:
                    status, message = problem(exc)
                    pending.update(status=status, message=message)
                    job.message = message
                    if job.state in ("Scanning", "Downloading"):
                        job.state = status
                    elif job.state == "Counting":
                        for entry in job.entries.filter(key__in=job.options["count_keys"]):
                            entry.detail.update(count=None, finger_state="Read failed", finger_note=message)
                            entry.save(update_fields=["detail"])
            if not guard(job):
                job.entries.filter(status="Pending").update(status="Cancelled")
                job.state = "Cancelled"
            elif job.state in BUSY:
                job.state = {"Checking": "Review", "Counting": "Roster", "Scanning": "Roster",
                             "Running": "Finished", "Downloading": "Finished"}[job.state]
        except Exception:
            job.state = "Failed"
            job.message = "Operation stopped. Check administrator access and database backup availability."
            job.entries.filter(status="Pending").update(status="Failed", message=job.message)
        finally:
            if job.options.get("session"):
                download_picker.release(job.options["session"])
        job.save(update_fields=["state", "message", "updated", "options"])


def worker(pk):
    close_old_connections()
    try:
        run(pk)
    except DeviceBusy:
        pass
    finally:
        close_old_connections()


def start_download(operator, device, options, *, retry_entries=None):
    # Serialize the short check/create window across Django processes.
    with exclusive_device(f"download-start-{device.pk}"):
        active = EmployeeExchange.objects.filter(source=device, state="Downloading").first()
        # A terminated process releases its OS lock but leaves a durable checkpoint.
        # Only an explicit start can recover one, never a status request.
        if active and active.updated < timezone.now() - timedelta(minutes=2):
            try:
                with exclusive_device("exchange-" + str(active.pk)), transaction.atomic():
                    active.refresh_from_db()
                    if active.state == "Downloading":
                        active.state = "Failed"
                        active.message = "Download interrupted. Previously saved employees were retained."
                        active.entries.filter(status="Pending").update(status="Failed", message=active.message)
                        active.save(update_fields=["state", "message", "updated"])
                    active = None
            except DeviceBusy:
                pass
        if active:
            if (active.operator_id == operator.pk and active.options.get("retry_of") == options.get("retry_of")
                    and all(active.options.get(k) == v for k, v in options.items())):
                return active
            raise Conflict("A download is already running on this device.")
        if options.get("session"):
            prior = EmployeeExchange.objects.filter(operator=operator, source=device,
                                                     options__session=options["session"]).first()
            if prior:
                if all(prior.options.get(k) == v for k, v in options.items()):
                    return prior
                raise Conflict("This selection was already submitted. Reopen Download Employees.")
        with transaction.atomic():
            if retry_entries:
                options.update(listed=True, identity=options["expected_identity"])
            job = EmployeeExchange.objects.create(operator=operator, source=device, state="Downloading", options=options)
            if retry_entries:
                ExchangeEntry.objects.bulk_create([
                    ExchangeEntry(job=job, key=row.key, device_id=device.pk, name=row.name,
                                  employee_id=row.employee_id, pin=row.pin, stamp=row.stamp,
                                  detail={k: row.detail[k] for k in ("uid", "privilege", "card", "password",
                                          "source_stamp") if k in row.detail})
                    for row in retry_entries])
        launch(job)
        return job


def launch(job):
    transaction.on_commit(lambda: Thread(target=worker, args=(job.pk,), daemon=True).start())
