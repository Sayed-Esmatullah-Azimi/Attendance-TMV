"""Safely attach an old verified device registration to its CMS employee."""
import json
import os

from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from .download_credentials import bound, identity
from .exchange_archive import context, unpack
from .fingerprint_service import template_key
from .models import DeviceEnrollment, FingerprintCapture, TerminalArchive
from .transfer_devices import Conflict, digest


@transaction.atomic
@sensitive_variables()
def rebind_verified(terminal, pairs):
    """Rebind only matches already approved by Directory.legacy_rebind()."""
    if not pairs:
        return set()
    ids = {link.pk for link, _ in pairs}
    pending = FingerprintCapture.objects.filter(enrollment_id__in=ids).exclude(
        state__in=(FingerprintCapture.State.SAVED, FingerprintCapture.State.CANCELLED),
    )
    if pending.exists():
        raise Conflict("A fingerprint capture is still active for this registration.")
    saved = {archive.enrollment_id: archive for archive in TerminalArchive.objects.filter(
        enrollment_id__in=ids).select_related("enrollment")}
    cipher = template_key()[0] if saved else None
    archives, previous_owners = [], set()
    for link, person in pairs:
        previous_owners.add(link.employee_id)
        archive = saved.get(link.pk)
        previous = None
        if archive:
            if digest(archive.serial.upper()) != terminal.identity or not bound(archive, archive.enrollment):
                raise Conflict("Stored credential identity differs from this device registration.")
            try:
                previous = unpack(archive, cipher)
            except Exception as exc:
                raise Conflict("Stored credentials could not be authenticated; registration was retained.") from exc
        link.employee = person
        if archive:
            manifest = dict(archive.manifest)
            if manifest.get("credential_version"):
                manifest["identity"] = identity(link)
            if "branch" in manifest:
                manifest["branch"] = person.branch_id
            if "department" in manifest:
                manifest["department"] = person.department_id
            payload = [previous.name, previous.privilege, previous.password,
                       previous.group_id, previous.card]
            nonce = os.urandom(12)
            archive.manifest = manifest
            archive.sealed = nonce + cipher.encrypt(
                nonce, json.dumps(payload).encode(),
                context(link, archive.serial, archive.algorithm, manifest),
            )
            archives.append((archive, payload))
    DeviceEnrollment.objects.bulk_update([link for link, _ in pairs], ["employee"])
    if archives:
        TerminalArchive.objects.bulk_update([archive for archive, _ in archives], ["sealed", "manifest"])
        readback = {archive.enrollment_id: archive for archive in TerminalArchive.objects.filter(
            enrollment_id__in=[archive.enrollment_id for archive, _ in archives]
        ).select_related("enrollment")}
        for archive, payload in archives:
            actual = unpack(readback[archive.enrollment_id], cipher)
            if [actual.name, actual.privilege, actual.password, actual.group_id, actual.card] != payload:
                raise Conflict("Credential rebinding did not pass authenticated readback.")
    return previous_owners
