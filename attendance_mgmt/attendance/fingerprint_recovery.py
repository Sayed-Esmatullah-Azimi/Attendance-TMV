"""Read-only terminal recovery. Proofs are short-lived and never contain biometric data."""
from collections import defaultdict
from dataclasses import dataclass, field
from time import sleep

from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import fingerprint_evidence as evidence, roles
from .branch_assignments import INACTIVE
from .exchange_archive import Samples, collect, decrypt
from .fingerprint_device import DeviceBusy, exclusive_device
from .fingerprint_service import template_key
from .fingerprint_slots import slot_mapping
from .models import Device, FingerprintTemplate
from .transfer_devices import (Conflict, Disconnected, Incomplete, Unsupported, connected, digest,
                               locked, terminal_identity)


@dataclass
class Preview:
    reasons: dict = field(default_factory=dict)
    proofs: dict = field(default_factory=dict, repr=False)
    devices: dict = field(default_factory=dict)
    authenticated: int = 0

    def accepts(self, fp):
        proof = self.proofs.get(fp.pk)
        return proof and proof[0] == stamp(fp)


def stamp(fp):
    link = fp.enrollment
    return digest(fp.pk, fp.enrollment_id, fp.slot, fp.finger, fp.valid, fp.ciphertext,
                  fp.source_serial, fp.source_pin, fp.source_uid, fp.algorithm,
                  link.device_id, link.employee_id, link.active, link.uid, link.user_id,
                  link.verified_uid, link.verified_pin, link.verified_name)


def records():
    return FingerprintTemplate.objects.select_related(
        "enrollment__device", "enrollment__employee__terminal_profile").order_by("enrollment__device_id", "pk")


def eligible(fp):
    link = fp.enrollment
    if not link.active or link.employee.employment_status in INACTIVE or roles.role_for(link.employee) == roles.Role.INVALID:
        return "Inactive employee or assignment."
    if link.registration_status != "Verified" or not link.verified_name:
        return "Unverified enrollment."
    if (fp.source_uid is not None and fp.source_uid != link.uid) or (fp.source_pin and fp.source_pin != link.user_id):
        return "Original PIN or UID differs from the enrollment."
    return ""


@sensitive_variables()
def inspect_device(device, group, cipher, progress, allowed):
    from .exchange_service import check_device
    if Device.objects.filter(ip=device.ip).exclude(pk=device.pk).exists():
        raise Conflict("Duplicate source address.")
    with exclusive_device(f"attendance-{device.pk}"), locked(device), connected(device, roster_only=True) as (t,):
        serial = check_device(t)
        version = t.algorithm()
        binding = roles.terminal_binding(device.pk)
        reasons, candidates, proofs = {}, {}, {}
        for fp in group:
            link = fp.enrollment
            try:
                if not fp.source_serial and binding != t.identity:
                    raise Conflict("No trusted source serial binding.")
                if fp.source_serial and fp.source_serial.upper() != serial.upper():
                    raise Conflict("Source serial changed.")
                if version not in evidence.SUPPORTED or fp.algorithm not in (None, version):
                    raise Conflict("Unsupported or changed fingerprint algorithm.")
                if t.mapping.slots.get(fp.finger) != fp.slot:
                    raise Conflict("Source finger mapping changed.")
                t.owner(link)
                candidates[fp.pk] = fp
            except Conflict as error:
                reasons[fp.pk] = str(error)
        if not candidates:
            return reasons, proofs
        slots = defaultdict(dict)
        for fp in candidates.values():
            slots[fp.enrollment.uid][fp.slot] = None
        # Never read other users' templates. On mixed rosters query only requested slots.
        full = len(t.users) == len(slots) and set(t.by_uid) == set(slots)
        requested = None if full else {uid: Samples(items) for uid, items in slots.items()}
        done = 0

        def proceed():
            nonlocal done
            if not allowed():
                raise Conflict("Revalidation cancelled or permission revoked.")
            done += 1
            progress(device.pk, done, 2 * len(slots))
            return True

        first = collect(t, set(slots), proceed, verify=requested)
        if full:
            done = len(slots)
            progress(device.pk, done, 2 * len(slots))
        t.refresh(roster_only=True)
        if (terminal_identity(t.connection) != t.identity or not allowed()
                or (full and (set(slots) != set(t.by_uid) or len(t.users) != len(slots)))):
            raise Conflict("Roster, authorization or device changed.")
        for link in {fp.enrollment_id: fp.enrollment for fp in candidates.values()}.values():
            t.owner(link)
        second = collect(t, set(slots), proceed, verify=None if full else first)
        if terminal_identity(t.connection) != t.identity or not allowed():
            raise Conflict("Device changed or revalidation cancelled.")
        for pk, fp in candidates.items():
            uid, slot = fp.enrollment.uid, fp.slot
            a, b = first[uid], second[uid]
            raw = a.slots.get(slot)
            if slot in a.rejected or slot in b.rejected:
                reasons[pk] = a.rejected.get(slot) or b.rejected[slot]
            elif not raw:
                reasons[pk] = a.problem if a.problem and a.problem != evidence.SELECTIVE else "Slot absent or unreadable."
            elif raw != b.slots.get(slot):
                reasons[pk] = "Source readback differed."
            elif raw != decrypt(fp, cipher):
                reasons[pk] = "Device data differs from encrypted original. Original retained."
            elif slot not in a.attested or slot not in b.attested:
                reasons[pk] = "Matching selective reads, but no device validity flag."
            else:
                proofs[pk] = (stamp(fp), serial, version, device.ip)
                reasons[pk] = "Verified match"
        if done != 2 * len(slots):
            progress(device.pk, 2 * len(slots), 2 * len(slots))
        return reasons, proofs


@sensitive_variables()
def preview(queryset, *, retries=1, progress=lambda *args: None, allowed=lambda: True):
    report = Preview()
    groups = defaultdict(list)
    cipher = template_key()[0]
    for fp in queryset.filter(valid__isnull=True):
        device_id = fp.enrollment.device_id
        report.devices[fp.pk] = device_id
        try:
            decrypt(fp, cipher)
        except Exception:
            report.reasons[fp.pk] = "AES-GCM authentication failed."
            continue
        report.authenticated += 1
        reason = eligible(fp)
        if reason:
            report.reasons[fp.pk] = reason
        else:
            groups[device_id].append(fp)
    for device_id, group in groups.items():
        if not allowed():
            raise Conflict("Permission revoked or cancelled.")
        device = group[0].enrollment.device
        for attempt in range(retries + 1):
            try:
                progress(device_id, 0, 0)
                reasons, proofs = inspect_device(device, group, cipher, progress, allowed)
                report.reasons.update(reasons)
                report.proofs.update(proofs)
                break
            except (Disconnected, TimeoutError, DeviceBusy, OSError) as error:
                if attempt < retries:
                    sleep(min(2 ** attempt, 8))
                    continue
                reason = "Device busy." if isinstance(error, DeviceBusy) else "Source offline or connection timed out."
            except (Conflict, Unsupported, Incomplete) as error:
                reason = str(error)
            except Exception:
                reason = "Source read or identity verification failed."
            report.reasons.update({fp.pk: reason for fp in group})
    return report


@transaction.atomic
@sensitive_variables()
def apply_verified(report):
    """Update metadata only. Any concurrent identity or payload change rolls back the batch."""
    cipher = template_key()[0]
    changes, mappings = [], {}
    now = timezone.now()
    for fp in records().filter(pk__in=report.proofs):
        link = fp.enrollment
        _, serial, version, ip = report.proofs[fp.pk]
        if link.device_id not in mappings:
            mappings[link.device_id] = slot_mapping(link.device)
        if (not report.accepts(fp) or fp.valid is not None or eligible(fp) or link.device.ip != ip
                or mappings[link.device_id].slots.get(fp.finger) != fp.slot):
            raise Conflict("Local record changed. Repeat the preview.")
        decrypt(fp, cipher)
        fp.valid, fp.algorithm = True, version
        fp.source_uid, fp.source_pin, fp.source_serial = link.uid, link.user_id, serial
        fp.synced_at = fp.verified_at = now
        fp.backup_status = "Synchronized"
        changes.append(fp)
    if len(changes) != len(report.proofs):
        raise Conflict("Registration disappeared. Repeat the preview.")
    fields = ["valid", "algorithm", "source_uid", "source_pin", "source_serial",
              "synced_at", "verified_at", "backup_status"]
    updated = FingerprintTemplate.objects.filter(valid__isnull=True).bulk_update(changes, fields, batch_size=64)
    if updated != len(changes):
        raise Conflict("Records changed during recovery.")
    after = {fp.pk: fp for fp in records().filter(pk__in=report.proofs)}
    for expected in changes:
        saved = after.get(expected.pk)
        if (not saved or evidence.status(saved) != evidence.READY
                or stamp(saved) != stamp(expected) or saved.ciphertext != expected.ciphertext):
            raise Conflict("Recovery readback failed. No records changed.")
        decrypt(saved, cipher)
    return updated
