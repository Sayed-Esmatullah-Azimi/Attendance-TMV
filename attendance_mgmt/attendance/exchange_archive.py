"""Terminal identities, authorized fingerprint reads and authenticated local archives."""
import json
import os
import unicodedata
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field

from django.db import connection, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from zk.user import User
from zk.exception import ZKNetworkError

from . import fingerprint_evidence as evidence, roles
from .branch_assignments import INACTIVE
from .fingerprint_config import template_context
from .fingerprint_service import check_saved_slot, pin_key
from .models import (CMSImportBaseline, Branch, BranchAssignment, Department, DeviceEnrollment, Employee, FingerprintTemplate,
                     TerminalArchive, TerminalProfile)
from .transfer_devices import Conflict, Unsupported, digest, profile, terminal_identity


def destination(options):
    branch = Branch.objects.exclude(status="Inactive").filter(pk=options.get("branch")).first()
    dept = Department.objects.filter(pk=options.get("department")).first()
    if not branch or not dept or dept.branch_id not in (None, branch.pk):
        raise Conflict("Choose a department under an active branch.")
    return branch, dept


def name_key(name):
    return " ".join(name.casefold().split())


def terminal_name(name):
    # A K50 may omit spaces and punctuation. Never use this key without
    # a corroborating PIN and a unique local name.
    return "".join(c for c in unicodedata.normalize("NFKC", name).casefold() if c.isalnum())


class NeedsReview(Conflict):
    def __init__(self, message, candidates):
        super().__init__(message)
        self.candidates = candidates


class OutsideHierarchy(Conflict):
    pass


def descendant_departments(root_id):
    """Resolve an arbitrary-depth tree with one department query."""
    children = defaultdict(list)
    for pk, parent_id in Department.objects.values_list("pk", "parent_department_id"):
        children[parent_id].append(pk)
    found, pending = set(), [root_id]
    while pending:
        pk = pending.pop()
        if pk in found:
            continue
        found.add(pk)
        pending.extend(children[pk])
    return found


class Directory:
    def __init__(self, terminal, department_id=None):
        self.terminal = terminal
        self.department_id = department_id
        self.department_ids = descendant_departments(department_id) if department_id is not None else None
        self.card_counts = Counter(user.card for user in terminal.users if user.card)
        self.revision = self.version()
        self.excluded = set(BranchAssignment.objects.filter(device=terminal.device, excluded=True)
                            .values_list("employee_id", flat=True))
        self.members = set(BranchAssignment.objects.filter(device=terminal.device, active=True)
                           .values_list("employee_id", flat=True))
        self.cms = set(CMSImportBaseline.objects.filter(table="employees").values_list("record_id", flat=True))
        self.verified = defaultdict(set)
        self.by_pin = defaultdict(list)
        self.by_uid = {}
        self.names = defaultdict(list)
        self.compact = defaultdict(list)
        self.cards = defaultdict(list)
        self.profiles = defaultdict(list)
        self.other = defaultdict(set)
        self.retired = set()
        self.registrations = defaultdict(list)
        self.people = {}
        self.scoped_ids = set()
        self.links = defaultdict(list)
        for link in terminal.assignments:
            if link.user_id:
                self.by_pin[pin_key(link.user_id)].append(link)
            if link.uid:
                self.by_uid[link.uid] = link
            self.links[link.employee_id].append(link)
        for employee in Employee.objects.select_related("terminal_profile").only(
                "first_name", "last_name", "employment_status", "branch_id", "department_id",
                "terminal_profile__user_id", "terminal_profile__role", "terminal_profile__card_number"):
            self.people[employee.pk] = employee
            if self.department_ids is not None and employee.department_id in self.department_ids:
                self.scoped_ids.add(employee.pk)
            self.names[name_key(str(employee))].append(employee.pk)
            if terminal.projection:
                self.compact[terminal_name(str(employee))].append(employee.pk)
            local = getattr(employee, "terminal_profile", None)
            if local:
                self.profiles[pin_key(local.user_id)].append(employee.pk)
                if local.card_number:
                    self.cards[local.card_number.lstrip("0")].append(employee.pk)
        for device, pin, pk, active, uid, vp, vu in DeviceEnrollment.all_objects.values_list(
                "device_id", "user_id", "employee_id", "active", "uid", "verified_pin", "verified_uid"):
            self.registrations[pk].append((device, pin, active))
            if not pin:
                continue
            if device != terminal.device.pk:
                self.other[pin_key(pin)].add(pk)
                if active and uid and vu == uid and vp == pin:
                    self.verified[pin].add(pk)
            elif not active:
                self.retired.add(pin_key(pin))

    def legacy_rebind(self, user, link, person):
        """Accept a stale pre-CMS owner only with independent ID and name evidence."""
        old = link.employee
        old_tokens = {token for token in name_key(user.name).split() if len(token) >= 5
                      and token not in {"sayed", "mohammad", "abdul"}}
        cms_tokens = {token for token in name_key(str(person)).split() if len(token) >= 5}
        return (person.pk in self.cms and old.pk not in self.cms
                and old.department_id is None and getattr(old, "terminal_profile", None) is None
                and terminal_name(str(old)) == terminal_name(user.name)
                and bool(old_tokens & cms_tokens)
                and self.registrations[old.pk] == [(self.terminal.device.pk, user.user_id, True)]
                and not any(device == self.terminal.device.pk for device, _, _ in self.registrations[person.pk])
                and not link.role_import_binding and not link.role_import_by_id
                and set(self.other[pin_key(user.user_id)]) <= {old.pk, person.pk}
                and set(self.profiles[pin_key(user.user_id)]) <= {old.pk, person.pk})

    @staticmethod
    def version():
        # SQLite increments this value for commits made by other connections.
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA data_version")
            return cursor.fetchone()[0]

    def current(self):
        if self.version() != self.revision:
            self.terminal.assignments = list(DeviceEnrollment.objects.filter(device=self.terminal.device)
                .select_related("employee__terminal_profile"))
            self.__init__(self.terminal, self.department_id)
        return self

    def scoped_match(self, user, link, key):
        pin = user.user_id
        if pin.isascii() and pin.isdecimal() and len(pin) <= 19:
            pk = int(pin)
            person = self.people.get(pk)
            if person and pin != str(pk):
                raise Conflict("Leading-zero User ID differs from the local Employee ID. No automatic match was made.")
            if person:
                if pk not in self.scoped_ids:
                    raise OutsideHierarchy("Employee ID exists outside the selected department hierarchy.")
                if link and link.employee_id != pk:
                    raise Conflict("Device PIN is assigned to another local employee.")
                if set(self.other[key]) - {pk} or set(self.profiles[key]) - {pk}:
                    raise Conflict("This User ID belongs to another employee registration.")
                local = getattr(person, "terminal_profile", None)
                if local and local.user_id and local.user_id != pin:
                    raise Conflict("Saved profile User ID differs from the device User ID.")
                if not link:
                    prior = self.links[pk]
                    if prior:
                        if len(prior) != 1 or prior[0].uid or prior[0].user_id:
                            raise Conflict("Another registration exists for this employee.")
                        link = prior[0]
                return person, link
        if link or self.other[key] or self.profiles[key]:
            raise Conflict("This User ID already has a local registration requiring review.")
        if user.card and self.cards[str(user.card)]:
            raise Conflict("Card is linked to another employee.")
        if not user.name.strip() or user.name == "NN-" + pin:
            raise Unsupported("A new employee needs a readable terminal name.")
        return None, None

    def evidence(self, user):
        pin = user.user_id
        key = pin_key(pin)
        ids = defaultdict(list)
        for pk in self.profiles[key]:
            ids[pk].append("Profile PIN")
        for pk in self.other[key]:
            ids[pk].append("Verified PIN on another device" if pk in self.verified[pin] else "Other terminal PIN")
        if pin.isascii() and pin.isdecimal() and len(pin) <= 19 and int(pin) in self.people:
            pk = int(pin)
            ids[pk].append("CMS ID equals PIN" if pk in self.cms and pin == str(pk) else "Similar employee ID")
        if user.card:
            for pk in self.cards[str(user.card)]:
                ids[pk].append("RFID matches")
        for pk in self.names[name_key(user.name)]:
            ids[pk].append("Name matches")
        if self.terminal.projection:
            compact = terminal_name(user.name)
            for pk in self.compact.get(compact, ()) if compact else ():
                if pk not in ids:
                    ids[pk].append("Similar name")
        for pk in ids:
            if pk in self.members:
                ids[pk].append("Assigned to device")
        return ids

    def match(self, user, choice=None):
        pin = user.user_id
        key = pin_key(pin)
        self.terminal.find(pin)
        if (len(user.name) > 100 or len(pin) > 64 or
                (self.department_ids is None and (not user.name.strip() or user.name == "NN-" + pin))):
            raise Unsupported("Missing or unsupported terminal name or PIN.")
        links = self.by_pin[key]
        if len(links) > 1 or (links and links[0].user_id != pin):
            raise Conflict("Ambiguous or normalized PIN.")
        link = links[0] if links else None
        if user.uid in self.by_uid and self.by_uid[user.uid] != link:
            raise Conflict("Internal UID belongs to another PIN.")
        if link and link.uid not in (None, user.uid):
            raise Conflict("Saved UID differs.")
        if link and (link.verified_pin or link.verified_uid is not None):
            # by_pin already checked uniqueness across all local assignments.
            self.terminal.verify_owner(link, user)
            employee = link.employee
            if self.department_ids is not None:
                if pin.isascii() and pin.isdecimal() and len(pin) <= 19:
                    pk = int(pin)
                    if pk in self.people and pin != str(pk):
                        raise Conflict("Leading-zero User ID differs from the local Employee ID. No automatic match was made.")
                    if pk in self.people and pk not in self.scoped_ids:
                        raise OutsideHierarchy("Employee ID exists outside the selected department hierarchy.")
                    if pk in self.people and pk != employee.pk:
                        candidate = self.people[pk]
                        if not self.legacy_rebind(user, link, candidate):
                            raise Conflict("Verified device registration belongs to a different employee ID.")
                        employee = candidate
                if employee.department_id not in self.department_ids:
                    raise OutsideHierarchy("Employee ID exists outside the selected department hierarchy.")
        else:
            if key in self.retired:
                raise Conflict("Archived registration requires review.")
            if self.department_ids is not None:
                employee, link = self.scoped_match(user, link, key)
                if employee is None:
                    return None, None
            else:
                evidence = self.evidence(user)
                if link:
                    evidence[link.employee_id].append("Assigned PIN")
                if not evidence:
                    if choice:
                        raise Conflict("Identity evidence changed.")
                    return None, None
                candidates = set(self.profiles[key]) | self.verified[pin]
                if link:
                    candidates.add(link.employee_id)
                if user.card:
                    candidates.update(self.cards[str(user.card)])
                # CMS has no terminal PIN column. A numeric coincidence alone is insufficient.
                exact_names = self.names[name_key(user.name)]
                if not exact_names and self.terminal.projection:
                    compact = terminal_name(user.name)
                    if compact and len(self.compact[compact]) == 1:
                        exact_names = self.compact[compact]
                if len(exact_names) == 1:
                    pk = exact_names[0]
                    if pk in self.cms and pin == str(pk):
                        candidates.add(pk)
                if choice is not None:
                    if choice not in evidence or (link and choice != link.employee_id):
                        raise Conflict("Selection is inconsistent with the saved device PIN.")
                    employee = self.people[choice]
                elif len(candidates) == 1 and next(iter(candidates)) in exact_names:
                    employee = self.people[next(iter(candidates))]
                    if not link and set(self.other[key]) - {employee.pk}:
                        raise NeedsReview("Other devices use this PIN for different employees.", evidence)
                else:
                    raise NeedsReview("Confirm identity. The available identifiers do not uniquely corroborate the name.",
                                      evidence)
                local = getattr(employee, "terminal_profile", None)
                if local and local.user_id and local.user_id != pin and not choice:
                    raise NeedsReview("Profile PIN differs from this terminal PIN.", evidence)
                if not link:
                    prior = self.links[employee.pk]
                    if prior:
                        if len(prior) != 1 or prior[0].uid or prior[0].user_id:
                            raise Conflict("Another registration exists for this employee.")
                        link = prior[0]
        if not link and employee.pk in self.excluded:
            raise Conflict("Employee explicitly excluded from this terminal.")
        if employee.employment_status in INACTIVE:
            raise Conflict(f"Inactive employee ({employee.employment_status}).")
        if not self.terminal.projection and roles.role_for(employee) == roles.Role.INVALID:
            raise Conflict("Employee terminal role is disabled.")
        if user.card and set(self.cards[str(user.card)]) - {employee.pk}:
            raise Conflict("Card is linked to another employee.")
        local = getattr(employee, "terminal_profile", None)
        if local and local.card_number and user.card and local.card_number.lstrip("0") != str(user.card):
            raise Conflict("Card differs from the saved profile.")
        return employee, link


def source_stamp(t, user):
    fields = (user.user_id, user.name) if getattr(t, "projection", None) else profile(user)
    return digest(t.device.pk, t.device.ip, t.identity, t.mapping.slots, user.uid, fields)


def selection_stamp(source, person, link):
    return digest(source, (person.pk, str(person), person.branch_id, person.department_id) if person else None,
                  link.pk if link else None)


def identity_stamp(t, user, person, link):
    return selection_stamp(source_stamp(t, user), person, link)


def algorithm(t):
    try:
        return t.algorithm()
    except Unsupported:
        return None


SELECTIVE = evidence.SELECTIVE


@dataclass(repr=False)
class Samples:
    slots: dict
    problem: str = ""
    missing: int = 0
    attested: set = field(default_factory=set)
    rejected: dict = field(default_factory=dict)

    def reconcile(self, second):
        # Even a partial directory can provide independent evidence for one slot.
        self.attested.intersection_update(second.attested)
        if self != second:
            self.problem = second.problem or self.problem or "Fingerprint reads differed. Only identical slots saved."
            for slot, raw in list(self.slots.items()):
                if second.slots.get(slot) != raw:
                    self.slots.pop(slot)
                    self.attested.discard(slot)
                    self.missing += 1


def describe_samples(group):
    count = len(group.slots)
    if group.missing:
        state = "Unsupported template"
    elif not group.problem:
        state = "Fingerprints available" if count else "No fingerprints registered"
    elif group.problem == SELECTIVE:
        state = "Readable slots only" if count else "No readable slots · registration unknown"
    else:
        state = "Read failed"
    return {"count": count if count or not group.problem else None, "finger_state": state,
            "finger_note": group.problem}


@sensitive_variables()
def collect(t, uids, proceed=lambda: True, *, verify=None, index=None, expected=None, advance=None,
            allow_mixed_bulk=False):
    """Validate selected templates; mixed bulk requires an explicit caller decision."""
    output = {uid: Samples({}) for uid in uids}
    if not output:
        return output
    conn = t.connection
    full = len(output) == len(t.users) and set(output) == set(t.by_uid)
    invalid = set()
    names = set(t.mapping.slots.values())

    def add(record, uid, slot, attested=True):
        group = output[uid]
        if record.uid != uid or record.fid != slot:
            raise Conflict("Fingerprint owner or slot changed.")
        if (uid, slot) in invalid:
            return
        reason = ("Duplicate fingerprint slot." if slot in group.slots else
                  "Device marked slot invalid." if record.valid != 1 else
                  "Unmapped fingerprint slot." if t.mapping.error or slot not in names else
                  "Truncated fingerprint record." if record.size != len(record.template) else
                  evidence.problem(record.template, algorithm(t), native=isinstance(conn, evidence.ZK)))
        if reason:
            group.slots.pop(slot, None)
            group.attested.discard(slot)
            group.rejected[slot] = reason
            invalid.add((uid, slot))
            group.problem = f"Slot {slot}: {reason}"
            group.missing += 1
        else:
            group.slots[slot] = bytes(record.template)
            if attested:
                group.attested.add(slot)

    if (full and verify is None) or allow_mixed_bulk:
        try:
            if not proceed():
                raise InterruptedError
            with evidence.bounded_socket(conn) if advance is not None else nullcontext():
                data = conn.get_templates()
            if len(data) != conn.fingers or any(r.uid not in t.by_uid for r in data):
                raise ValueError
            for record in data:
                if record.uid in output and (verify is None or record.fid in verify[record.uid].slots):
                    add(record, record.uid, record.fid)
            if not proceed():
                raise InterruptedError
        except Exception:
            return {uid: Samples({}, "Fingerprint directory incomplete. Retry download.") for uid in output}
    elif getattr(conn, "fingers", None) == 0:
        # get_users() refreshes the terminal-wide directory size.
        return output
    elif evidence.ranged_reader(conn):
        requested = {uid: names if verify is None else names.intersection(verify[uid].slots)
                     for uid in output}
        try:
            with evidence.bounded_socket(conn) if advance is not None else nullcontext():
                for record in evidence.selected_records(conn, requested, proceed, index=index,
                                                        expected=expected, advance=advance):
                    add(record, record.uid, record.fid)
        except evidence.RangeError as error:
            return {uid: Samples({}, str(error)) for uid in output}
        except (ZKNetworkError, OSError) as error:
            message = ("Terminal timed out reading fingerprint data."
                       if isinstance(error, TimeoutError) or isinstance(error.__context__, TimeoutError)
                       else "Connection interrupted reading fingerprints.")
            return {uid: Samples({}, message) for uid in output}
        except Exception:
            return {uid: Samples({}, "Bounded fingerprint read failed.") for uid in output}
        for group in output.values():
            if not group.problem and len(names) != 10:
                group.problem = SELECTIVE
    else:
        for uid, group in output.items():
            if not proceed():
                break
            group.problem = SELECTIVE
            if uid > 32767 or not any(callable(getattr(conn, method, None)) for method in (
                    "get_user_template", "get_user_template_record")):
                group.problem = "Selective fingerprint retrieval unavailable."
                continue
            # Mixed directories never become complete backups. Re-read every
            # candidate byte-for-byte, without re-probing absent slots.
            slots = (sorted(names) if advance is not None else range(10)) if verify is None else verify[uid].slots
            for slot in slots:
                if advance is not None and not proceed():
                    return output
                try:
                    with evidence.bounded_socket(conn) if advance is not None else nullcontext():
                        record, attested = (evidence.read_slot(conn, uid, slot, attempts=1)
                                            if advance is not None else evidence.read_slot(conn, uid, slot))
                    if record:
                        add(record, uid, slot, attested)
                except evidence.RangeError as error:
                    group.problem = str(error)
                    group.missing += 1
                except (ValueError, IndexError):
                    group.rejected[slot] = "Malformed, truncated or unsupported selective response."
                    group.problem = group.rejected[slot]
                    group.missing += 1
                except (ZKNetworkError, OSError) as error:
                    group.problem = ("Terminal timed out reading fingerprint slot."
                                     if isinstance(error, TimeoutError) or isinstance(error.__context__, TimeoutError)
                                     else "Connection interrupted reading fingerprint slot.")
                    break
                except Exception:
                    group.problem = "Fingerprint read interrupted. Retry download."
                    break
    return output


def context(link, serial, algorithm, manifest):
    return json.dumps(["attendflow-profile-v1", link.pk, link.employee_id, link.device_id, link.uid,
                       link.user_id, serial, algorithm, manifest], sort_keys=True).encode()


@sensitive_variables()
def unpack(archive, cipher):
    link = archive.enrollment
    blob = archive.sealed
    aad = context(link, archive.serial, archive.algorithm, archive.manifest)
    data = json.loads(cipher.decrypt(blob[:12], blob[12:], aad))
    return User(
        link.uid, data[0], data[1], data[2], data[3], link.user_id, data[4])


@sensitive_variables()
def decrypt(fp, cipher):
    aad = template_context(fp.enrollment_id, fp.enrollment.device_id, fp.slot)
    return cipher.decrypt(fp.ciphertext[:12], fp.ciphertext[12:], aad)


@sensitive_variables()
def save_sample(link, slot, finger, raw, cipher, allow_change, serial, version, full, *, stored=None):
    if stored is None:
        with transaction.atomic():
            return _store_sample(link, slot, finger, raw, cipher, allow_change, serial, version, full, stored)
    # The preloaded set is already in the download batch transaction.
    return _store_sample(link, slot, finger, raw, cipher, allow_change, serial, version, full, stored)


@sensitive_variables()
def _store_sample(link, slot, finger, raw, cipher, allow_change, serial, version, full, stored):
    if stored is None:
        check_saved_slot(link.pk, finger, slot)
        fp = link.fingerprints.filter(slot=slot).first()
    else:
        if any((item.slot == slot) != (item.finger == finger) for item in stored.values()):
            raise Conflict("Stored slot mapping differs.")
        fp = stored.get(slot)
    if fp and (fp.source_serial and fp.source_serial != serial or fp.source_uid and fp.source_uid != link.uid
               or fp.source_pin and fp.source_pin != link.user_id or fp.algorithm and fp.algorithm != version):
        raise Conflict("Stored biometric identity differs.")
    if not fp or decrypt(fp, cipher) != raw:
        if fp and (not allow_change or not full or version not in evidence.SUPPORTED):
            raise Conflict("Different saved template retained.")
        nonce = os.urandom(12)
        aad = template_context(link.pk, link.device_id, slot)
        fp = fp or FingerprintTemplate(enrollment=link, slot=slot, finger=finger)
        fp.captured_at, fp.registered_at = timezone.now(), None
        fp.ciphertext = nonce + cipher.encrypt(nonce, raw, aad)
    elif (stored is not None and fp.source_serial == serial and fp.source_pin == link.user_id
          and fp.source_uid == link.uid and fp.algorithm == version and fp.verified_at
          and (fp.valid is True or (not full and fp.backup_status == evidence.PENDING))):
        # Already authenticated directly from this transaction's database snapshot.
        return False
    fp.source_serial, fp.source_pin, fp.source_uid = serial, link.user_id, link.uid
    fp.algorithm, fp.synced_at, fp.verified_at = version, timezone.now(), timezone.now()
    fp.backup_status = "Synchronized"
    if full and version in evidence.SUPPORTED and serial and link.registration_status == "Verified":
        fp.valid = True
    elif fp.valid is None:
        fp.backup_status = evidence.PENDING
    elif fp.valid is False:
        fp.backup_status = evidence.INVALID
    with transaction.atomic():
        fp.save()
        fp.refresh_from_db()
        fp.enrollment = link
        if decrypt(fp, cipher) != raw:
            raise Conflict("Encrypted template verification failed.")
    return True


class DownloadBatch:
    """Read local state once per short SQLite transaction, never across commits."""
    def __init__(self, t, options, entries, cipher):
        from .fingerprint_slots import slot_mapping
        self.destination = destination(options)
        current = type(t.device).objects.get(pk=t.device.pk)
        if current.ip != t.device.ip or current.branch_id != t.device.branch_id or slot_mapping(current) != t.mapping:
            raise Conflict("Device or mapping changed during import.")
        self.cipher = cipher
        people = [entry.employee_id for entry in entries if entry.employee_id]
        self.archives = {}
        self.templates = defaultdict(dict)
        self.fresh = []
        if people:
            criteria = dict(enrollment__employee_id__in=people, enrollment__device=t.device)
            archives = TerminalArchive.objects.filter(**criteria).select_related("enrollment")
            if options.get("essential"):
                archives = archives.select_related(None).only("serial", "enrollment_id")
            for archive in archives:
                self.archives[archive.enrollment_id] = archive
            for fp in FingerprintTemplate.objects.filter(**criteria).select_related("enrollment"):
                self.templates[fp.enrollment_id][fp.slot] = fp


    @sensitive_variables()
    def flush(self, samples):
        if not self.fresh:
            return
        FingerprintTemplate.objects.bulk_create(self.fresh)
        expected = {(fp.enrollment_id, fp.slot): fp.enrollment for fp in self.fresh}
        for fp in FingerprintTemplate.objects.filter(pk__in=[item.pk for item in self.fresh]):
            fp.enrollment = expected.pop((fp.enrollment_id, fp.slot))
            if decrypt(fp, self.cipher) != samples[fp.enrollment.uid].slots[fp.slot]:
                raise Conflict("Encrypted fingerprint verification failed.")
        if expected:
            raise Conflict("Fingerprint storage verification failed.")


@sensitive_variables()
def save_essential(t, entry, samples, link, stored, batch, serial, version, new, modified):
    """Save verified biometric data only. Never replace a credential archive."""
    cipher = batch.cipher
    names = {slot: finger for finger, slot in t.mapping.slots.items()}
    problems = []
    if samples.problem and samples.problem != SELECTIVE:
        problems.append(samples.problem)
    if set(stored) - set(samples.slots):
        problems.append("Previously saved fingerprints were not returned. Local copies retained.")
    fresh = []
    writes = 0
    for slot, raw in samples.slots.items():
        finger = names[slot]
        if slot in stored or any(item.finger == finger for item in stored.values()):
            try:
                # This workflow cannot authorize replacing a different biometric.
                writes += int(save_sample(link, slot, finger, raw, cipher, False, serial, version,
                                          slot in samples.attested, stored=stored))
            except Conflict as exc:
                problems.append(f"Slot {slot}: {exc}")
            except Exception as exc:
                problems.append(f"Slot {slot} verification failed ({type(exc).__name__}). Local copy retained.")
            continue
        nonce = os.urandom(12)
        aad = template_context(link.pk, link.device_id, slot)
        now = timezone.now()
        fresh.append(FingerprintTemplate(enrollment=link, slot=slot, finger=finger,
            ciphertext=nonce + cipher.encrypt(nonce, raw, aad), captured_at=now,
            source_serial=serial, source_uid=link.uid, source_pin=link.user_id,
            algorithm=version, synced_at=now, verified_at=now,
            backup_status="Synchronized" if slot in samples.attested else evidence.PENDING,
            valid=True if slot in samples.attested else None))
    writes += len(fresh)
    entry.employee_id = link.employee_id
    entry.detail.update(created=new, unchanged=not modified and not writes)
    entry.status = "Partial" if problems else "Downloaded" if new else "Updated" if modified or writes else "Already Saved"
    entry.message = " ".join(problems)[:255]
    entry.fingerprints = writes
    entry.stamp = identity_stamp(t, t.by_uid[entry.key], link.employee, link)
    entry.save(update_fields=["employee_id", "detail", "status", "message", "fingerprints", "stamp"])
    batch.fresh.extend(fresh)


@transaction.atomic
@sensitive_variables()
def download(t, entry, options, samples, version, serial, directory, batch):
    user = t.by_uid[entry.key]
    person, link = directory.match(user, entry.detail.get("choice"))
    if identity_stamp(t, user, person, link) != entry.stamp:
        raise Conflict("Registration changed. Preview again.")
    if options.get("essential"):
        if not link or not person or not entry.detail.get("saved") or entry.employee_id != person.pk:
            raise Conflict("Verified employee registration not found.")
        old = batch.archives.get(link.pk)
        if old and old.serial != serial:
            raise Conflict("Archive belongs to another terminal serial.")
        save_essential(t, entry, samples, link, batch.templates[link.pk], batch, serial, version,
                       entry.detail["created"], entry.detail["modified"])
        return
    branch, dept = batch.destination
    new = person is None
    if new:
        # Preserve the full device display name. The SDK has no family-name field.
        person = Employee.objects.create(first_name=user.name, last_name="", branch=branch, department=dept)
        if user.privilege == 0:
            TerminalProfile.objects.create(employee=person, user_id=user.user_id,
                card_number=str(user.card) if user.card else "", verification_mode="")
    elif options.get("reassign"):
        person.branch, person.department = branch, dept
        person.save(update_fields=["branch", "department"])
    elif options.get("fill_missing"):
        # A shared department alone cannot establish an employee's home branch.
        changed = []
        if not person.department_id and person.branch_id in (None, branch.pk):
            person.department = dept
            changed.append("department")
        if not person.branch_id and person.department_id == dept.pk:
            person.branch = branch
            changed.append("branch")
        if changed:
            person.save(update_fields=changed)
    if not new and not str(person).strip():
        person.first_name = user.name
        person.save(update_fields=["first_name"])
    if not link:
        link = DeviceEnrollment(employee=person, device=t.device)
    if not link.pk or (link.verified_uid, link.uid, link.verified_pin, link.user_id, link.verified_name) != (
            user.uid, user.uid, user.user_id, user.user_id, user.name):
        link.verified_uid = link.uid = user.uid
        link.verified_pin = link.user_id = user.user_id
        link.verified_name = user.name
        link.save()
    old = batch.archives.get(link.pk)
    stored = batch.templates[link.pk]
    if old and old.serial != serial:
        raise Conflict("Archive belongs to another terminal serial.")
    cipher = batch.cipher
    try:
        previous = unpack(old, cipher) if old else None
    except Exception as exc:
        from .transfer_devices import Incomplete
        raise Incomplete("Stored terminal profile failed authenticated decryption. Original preserved.") from exc
    names = {v: k for k, v in t.mapping.slots.items()}
    warning = samples.problem
    saved = {}
    missing = samples.missing
    for slot, raw in samples.slots.items():
        try:
            save_sample(link, slot, names[slot], raw, cipher, not warning and bool(version)
                        and bool(old and old.algorithm == version), serial, version, slot in samples.attested, stored=stored)
            saved[str(slot)] = [names[slot], digest(raw)]
        except Exception:
            missing += 1
            warning = f"Slot {slot} could not be verified. Previous data retained."
    absent = set(stored) - set(samples.slots)
    if absent:
        warning = "Previously saved slots missing from read. Local copies retained."
        missing += len(absent)
    if saved and not version:
        warning = "Fingerprint algorithm unavailable."
    # The local sign-in policy is checked on restore. Optional credentials
    # absent from a terminal are not evidence of an incomplete download.
    password = user.password
    if password and not password.strip("*•"):
        password = ""
        warning = "Masked terminal password. Reset on the device before restoration."
    if old and old.manifest.get("complete") and warning:
        if old.warning != warning:
            old.warning = warning
            old.save(update_fields=["warning"])
    else:
        manifest = dict(slots=saved, card=bool(user.card), password=bool(password), role=user.privilege,
                        complete=not warning, branch=person.branch_id, department=person.department_id)
        data = [user.name, user.privilege, password, user.group_id, user.card]
        expected = (user.user_id, *data[:2], user.card, password, user.group_id)
        if not (old and old.algorithm == version and old.manifest == manifest
                and profile(previous) == expected and old.warning == warning):
            nonce = os.urandom(12)
            blob = nonce + cipher.encrypt(nonce, json.dumps(data).encode(), context(link, serial, version, manifest))
            archive = old or TerminalArchive(enrollment=link)
            archive.serial, archive.algorithm, archive.manifest = serial, version, manifest
            archive.sealed, archive.downloaded, archive.warning = blob, timezone.now(), warning
            archive.save()
            archive.refresh_from_db()
            archive.enrollment = link
            if profile(unpack(archive, cipher)) != expected:
                raise Conflict("Encrypted profile verification failed.")
    limited = warning == SELECTIVE and not missing
    entry.detail.update(created=new, limited=limited,
                        branch=person.branch_id, department=person.department_id, kept_assignment=(
        person.branch_id != branch.pk or person.department_id != dept.pk))
    entry.detail.update(describe_samples(samples), saved_count=len(saved),
                        password_reset=bool(user.password and not password),
                        card_saved=bool(user.card and not (old and old.manifest.get("complete") and warning)),
                        password_saved=bool(password and not (old and old.manifest.get("complete") and warning)))
    entry.employee_id = person.pk
    entry.fingerprints, entry.missing = len(saved), missing
    # The authenticated archive retains the warning and stays ineligible for
    # restore. A limited SDK read is independent of employee persistence.
    incomplete = warning and not (limited and options.get("fill_missing"))
    entry.status = "Partial" if incomplete else "Downloaded" if new else "Updated"
    entry.message = warning
    entry.stamp = identity_stamp(t, user, person, link)
    entry.save()
