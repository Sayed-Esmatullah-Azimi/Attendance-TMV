from dataclasses import dataclass
import hmac
import os

from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from .fingerprint_config import fingerprint_configuration, template_context
from .fingerprint_device import (
    CaptureCancelled, DeviceBusy, DeviceStateError, PyzkFingerprintAdapter, UnsupportedCapture, exclusive_device,
)
from .fingerprint_slots import FINGERS, slot_mapping
from .models import DeviceEnrollment, FingerprintCapture, FingerprintTemplate
from . import roles


State = FingerprintCapture.State
HARDWARE_STATES = (State.CONNECTING, State.WAITING, State.READING)
ACTIVE_STATES = (*HARDWARE_STATES, State.MANUAL)
DEVICE_BUSY = "This terminal already has an operation in progress."
REMOTE_ENROLLMENT_DISABLED = (
    "Remote enrollment is disabled for this device. Use the terminal sensor manually."
)
RECOVERY_REQUIRED = "The terminal did not confirm a return to normal verification. Check the terminal and retry recovery."
TEMPLATE_PRESENT = "This slot now contains a fingerprint. Use Read and save fingerprint to verify it without rescanning."
SLOT_CONFLICT = "This slot conflicts with a saved fingerprint for this employee. Ask an administrator to review the finger-slot configuration."
OWNER_CONFIRMATION = (
    "This User ID already exists on the selected terminal. Verify the employee, exact PIN, and terminal UID, "
    "then confirm ownership here. Use Review local UID if the assignment does not have the verified UID."
)


class EnrollmentProblem(Exception):
    pass


def terminal_attempts(device_id):
    return FingerprintCapture.objects.filter(
        enrollment__device_id=device_id, state__in=ACTIVE_STATES,
    ).select_related("enrollment__employee").order_by("created_at", "pk")


def terminal_activity(run):
    device_id = run.enrollment.device_id
    try:
        with exclusive_device(device_id):
            return terminal_attempts(device_id).exclude(pk=run.pk).first(), False
    except DeviceBusy:
        return terminal_attempts(device_id).exclude(pk=run.pk).first(), True


@sensitive_variables()
def template_key():
    config = fingerprint_configuration()
    if config.error:
        raise EnrollmentProblem(config.error)
    return config.material


@dataclass
class Registration:
    enrollment: DeviceEnrollment
    pin: str
    planned_uid: int | None = None
    registered: bool = False


def update(run, **values):
    if not isinstance(run, Registration):
        FingerprintCapture.objects.filter(pk=run.pk).update(**values)
    for name, value in values.items():
        setattr(run, name, value)


def cancelled(run):
    if isinstance(run, Registration):
        return not DeviceEnrollment.objects.filter(pk=run.enrollment.pk, user_id=run.pin, uid=None,
                                                    employee_id=run.enrollment.employee_id,
                                                    device_id=run.enrollment.device_id).exists()
    return FingerprintCapture.objects.filter(pk=run.pk, cancel_requested=True).exists()


def pin_key(pin):
    return (pin.lstrip("0") or "0") if pin.isascii() and pin.isdecimal() else pin


@sensitive_variables()
def verified_user(run, adapter, allow_create, confirm_owner=False, operator=None):
    enrollment = run.enrollment
    operator = operator or run.operator
    role = roles.role_for(enrollment.employee)
    privilege = roles.PRIVILEGE.get(role)
    if privilege is None:
        raise EnrollmentProblem(roles.DISABLED)
    if role == roles.Role.SUPERVISOR and not roles.can_sync(operator, enrollment.device, role):
        raise EnrollmentProblem("Supervisor registration requires explicit administrator and role sync permissions.")
    if enrollment.user_id != run.pin:
        raise EnrollmentProblem("The assigned User ID changed. Reopen enrollment from the employee page.")
    pin = run.pin
    peer_pins = DeviceEnrollment.objects.filter(device_id=enrollment.device_id).exclude(
        pk=enrollment.pk,
    ).values_list("user_id", flat=True)
    if any(other and pin_key(other) == pin_key(pin) for other in peer_pins):
        raise EnrollmentProblem("Another assignment uses the same device user ID. Review the employee records.")
    serial = ""
    if hasattr(adapter, "connection") and hasattr(adapter.connection, "get_serialnumber"):
        from .transfer_devices import terminal_identity

        try:
            serial = terminal_identity(adapter.connection)
        except Exception as error:
            raise EnrollmentProblem("Cannot verify terminal identity. Check the device and retry.") from error
        known = roles.terminal_binding(enrollment.device_id)
        if known and serial != known:
            raise EnrollmentProblem("Terminal serial changed. Check the device before registering.")
    roster = adapter.roster()
    matching = [user for user in roster if pin_key(user.pin) == pin_key(pin)]
    if len(matching) > 1 or (matching and matching[0].pin != pin):
        raise EnrollmentProblem("The terminal returned an ambiguous or normalized User ID. Resolve it at the device.")
    if matching:
        user = matching[0]
        if sum(other.uid == user.uid for other in roster) != 1 or (enrollment.uid is not None and enrollment.uid != user.uid):
            raise EnrollmentProblem("The terminal UID conflicts with the local assignment.")
        trusted = enrollment.verified_pin == pin and enrollment.verified_uid == user.uid
        if trusted and enrollment.verified_name != user.name:
            raise EnrollmentProblem("The verified terminal user’s name changed. Review terminal ownership before continuing.")
        planned = run.planned_uid == user.uid
        if not trusted:
            if user.name != str(enrollment.employee).strip():
                raise EnrollmentProblem("This User ID belongs to a different terminal name. Resolve ownership before retrying.")
            if not planned and not (confirm_owner and enrollment.uid == user.uid):
                raise EnrollmentProblem(OWNER_CONFIRMATION)
    else:
        if not allow_create or enrollment.verified_pin == pin:
            raise EnrollmentProblem("The previously verified user is missing from the terminal. Review the assignment.")
        if enrollment.uid is not None:
            raise EnrollmentProblem("The assigned UID could not be verified on the terminal. Review the assignment.")
        name = str(enrollment.employee).strip()
        if not adapter.can_create(pin, name):
            raise EnrollmentProblem("This terminal cannot store the User ID or name exactly as entered.")
        used = {user.uid for user in roster}
        used.update(DeviceEnrollment.objects.filter(device_id=enrollment.device_id, uid__isnull=False)
                    .exclude(pk=enrollment.pk).values_list("uid", flat=True))
        uid = run.planned_uid or max(used, default=0) + 1
        if not run.planned_uid and uid > 65535:
            uid = next((number for number in range(1, 65536) if number not in used), 0)
        if uid in used or not 0 < uid <= 65535 or DeviceEnrollment.objects.filter(
            device_id=enrollment.device_id, uid=uid,
        ).exclude(pk=enrollment.pk).exists():
            raise EnrollmentProblem("An unambiguous free terminal UID could not be reserved.")
        update(run, planned_uid=uid)
        if cancelled(run):
            raise CaptureCancelled
        local = getattr(enrollment.employee, "terminal_profile", None)
        card = 0
        if local and local.verification_mode == "card":
            value = local.card_number
            if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**32:
                raise EnrollmentProblem("Card verification requires a supported numeric card number.")
            card = int(value)
            if any(person.card == card for person in roster):
                raise EnrollmentProblem("This card is already registered to a terminal user.")
        if card:
            adapter.register(uid, pin, name, privilege=privilege, card=card)
        elif privilege:
            adapter.register(uid, pin, name, privilege=privilege)
        else:
            adapter.register(uid, pin, name)
        roster = adapter.roster()
        exact = [item for item in roster if pin_key(item.pin) == pin_key(pin)]
        if len(exact) != 1 or exact[0].pin != pin or exact[0].uid != uid or exact[0].name != name:
            raise EnrollmentProblem("The terminal did not confirm the exact new User ID. Review its roster before retrying.")
        if sum(other.uid == uid for other in roster) != 1:
            raise EnrollmentProblem("The terminal returned a duplicate internal UID. Review its roster.")
        user = exact[0]

    local = getattr(enrollment.employee, "terminal_profile", None)
    if local and local.verification_mode == "card" and run.planned_uid == user.uid:
        if not local.card_number.isdecimal() or not user.card or user.card != int(local.card_number):
            raise EnrollmentProblem("The terminal did not confirm card registration. Review the terminal.")
    result = roles.verified_status(role, user.privilege)
    if result == "Privilege Mismatch":
        message = f"Privilege Mismatch: expected {privilege}, received {user.privilege}. Review employee details."
        roles.audit(operator, enrollment.employee_id, enrollment, role, result,
                    actual=user.privilege, message=message)
        raise EnrollmentProblem(message)
    with transaction.atomic():
        rows = DeviceEnrollment.objects.filter(pk=enrollment.pk, user_id=pin, uid=enrollment.uid).update(
            uid=user.uid, verified_uid=user.uid, verified_pin=pin, verified_name=user.name,
        )
        if rows != 1:
            raise EnrollmentProblem("The local assignment changed. Reopen enrollment from the employee page.")
        enrollment.uid = user.uid
        roles.audit(operator, enrollment.employee_id, enrollment, role, result,
                    before=user.privilege if matching else None, actual=user.privilege,
                    terminal=serial, message="Terminal enrollment readback.")
        update(run, registered=True)
    return user.uid


def check_saved_slot(enrollment_id, finger, slot):
    conflicts = FingerprintTemplate.objects.filter(enrollment_id=enrollment_id).filter(
        (Q(slot=slot) & ~Q(finger=finger)) | (Q(finger=finger) & ~Q(slot=slot)),
    )
    if conflicts.exists():
        raise EnrollmentProblem(SLOT_CONFLICT)


@sensitive_variables()
def store_template(run, plaintext, cipher, origin=None):
    nonce = os.urandom(12)
    context = template_context(run.enrollment_id, run.enrollment.device_id, run.slot)
    ciphertext = nonce + cipher.encrypt(nonce, plaintext, context)
    with transaction.atomic():
        enrollment = DeviceEnrollment.objects.get(pk=run.enrollment_id)
        if enrollment.user_id != run.pin or enrollment.uid != run.enrollment.verified_uid or cancelled(run):
            raise CaptureCancelled
        check_saved_slot(enrollment.pk, run.finger, run.slot)
        if origin and (enrollment.registration_status != "Verified" or enrollment.uid != origin["source_uid"]):
            raise CaptureCancelled
        stored, _ = FingerprintTemplate.objects.update_or_create(
            enrollment=enrollment, slot=run.slot,
            defaults={"finger": run.finger, "ciphertext": ciphertext, "captured_at": timezone.now(),
                      "source_serial": "", "source_pin": "", "source_uid": None, "algorithm": None,
                      "registered_at": None, "valid": None, "synced_at": None, "verified_at": None,
                      "backup_status": "Pending Verification", **(origin or {})},
        )
        stored.refresh_from_db(fields=["ciphertext"])
        if cipher.decrypt(stored.ciphertext[:12], stored.ciphertext[12:], context) != plaintext:
            raise EnrollmentProblem("Encrypted fingerprint verification failed.")
        from .models import TerminalArchive
        TerminalArchive.objects.filter(enrollment=enrollment).update(warning="Enrollment changed. Refresh download.")
        update(run, state=State.SAVED, message="")


@sensitive_variables()
def verify_and_store(run, device, uid, cipher, digest_key, manual=False):
    update(run, state=State.READING, message="")
    if cancelled(run):
        raise CaptureCancelled
    raw = device.template(uid, run.slot)
    if not raw:
        update(run, state=State.MANUAL if manual else State.ERROR,
               message="The selected finger slot has no readable template yet. Retry Read and save fingerprint.")
        return
    digest = hmac.digest(digest_key, raw, "sha256").hex()
    if run.previous_digest and hmac.compare_digest(run.previous_digest, digest):
        update(run, state=State.MANUAL if manual else State.ERROR,
               message="The same template is still in this slot. Capture the replacement first.")
        return
    if run.verified_digest and not hmac.compare_digest(run.verified_digest, digest):
        raise EnrollmentProblem("The fingerprint in this slot changed after verification. Start a new enrollment.")
    if cancelled(run):
        raise CaptureCancelled
    origin = None
    if hasattr(device, "connection"):
        from . import fingerprint_evidence as evidence
        from .transfer_devices import terminal_identity, digest as identity_digest
        connection = device.connection
        serial = connection.get_serialnumber().strip()
        version = connection.get_fp_version()
        identity = roles.terminal_binding(run.enrollment.device_id)
        if not identity or identity_digest(serial.upper()) != identity:
            raise EnrollmentProblem("Device identity changed during fingerprint registration.")
        issue = evidence.problem(raw, version, native=isinstance(connection, evidence.ZK))
        if issue:
            raise EnrollmentProblem(issue)
        matches = [u for u in device.roster() if pin_key(u.pin) == pin_key(run.pin) or u.uid == uid]
        link = DeviceEnrollment.objects.get(pk=run.enrollment_id)
        if (len(matches) != 1 or (matches[0].uid, matches[0].pin, matches[0].name) != (uid, run.pin, link.verified_name)
                or raw != device.template(uid, run.slot) or terminal_identity(connection) != identity):
            raise EnrollmentProblem("Employee, device or template changed during verification.")
        now = timezone.now()
        origin = dict(source_serial=serial, source_pin=run.pin, source_uid=uid, algorithm=version,
                      valid=True, registered_at=now, verified_at=now, synced_at=now, backup_status="Synchronized")
    update(run, verified=True, verified_digest=digest, state=State.PENDING)
    run.enrollment.refresh_from_db(fields=["verified_uid"])
    try:
        store_template(run, raw, cipher, origin)
    except DatabaseError:
        update(run, state=State.PENDING,
               message="Local saving failed. Read and save the same slot again without asking for a rescan.")


def capture_operation(run, action, finger="", replace=False, confirm_owner=False, operator=None):
    device = run.enrollment.device
    try:
        with exclusive_device(device.pk):
            if not DeviceEnrollment.objects.filter(pk=run.enrollment_id).exists():
                return "This enrollment is no longer active."
            if terminal_attempts(device.pk).exclude(pk=run.pk).exists():
                return DEVICE_BUSY
            return _capture_operation(run, device, action, finger, replace, confirm_owner, operator or run.operator)
    except DeviceBusy:
        return DEVICE_BUSY


def cancel_operation(run):
    cancellable = FingerprintCapture.objects.filter(pk=run.pk).exclude(state__in=(State.SAVED, State.CANCELLED))
    cancellable.update(cancel_requested=True)
    try:
        with exclusive_device(run.enrollment.device_id):
            run.refresh_from_db()
            if run.state in ACTIVE_STATES:
                adapter = None
                try:
                    adapter = PyzkFingerprintAdapter(run.enrollment.device)
                    if not adapter.restore_verification():
                        update(run, message=RECOVERY_REQUIRED)
                        return RECOVERY_REQUIRED
                except Exception:
                    update(run, message=RECOVERY_REQUIRED)
                    return RECOVERY_REQUIRED
                finally:
                    if adapter is not None:
                        adapter.close()
            cancellable.update(state=State.CANCELLED, message="Enrollment cancelled.")
    except DeviceBusy:
        # The owning request finishes cancellation after restoring the terminal.
        # A different dialog may cancel its own draft without touching the terminal.
        cancellable.exclude(state__in=(*ACTIVE_STATES, State.PENDING)).update(
            state=State.CANCELLED, message="Enrollment cancelled.",
        )
    return ""


@sensitive_variables()
def _capture_operation(run, device, action, finger, replace, confirm_owner, operator):
    run.refresh_from_db()
    if roles.role_for(run.enrollment.employee) == roles.Role.INVALID:
        return roles.DISABLED
    if run.state in (State.SAVED, State.CANCELLED):
        return "This attempt has already finished. Open enrollment from the employee page to start another."
    if action not in ("start", "manual", "read"):
        return "Choose a supported enrollment action."
    if action == "read" and not run.slot_approved:
        return "Prepare the selected slot before reading from the terminal."
    if action == "manual" and run.state == State.MANUAL:
        return "Manual enrollment is already prepared. Follow the instructions or retry with Start."
    if action != "read" and run.verified_digest:
        return "Use Read and save fingerprint to retry this verified slot."
    if run.cancel_requested:
        return "Cancellation is pending. Use Cancel to finish recovering this attempt."
    if action in ("start", "manual"):
        device.refresh_from_db(fields=["remote_enrollment_enabled", "use_global_finger_slots", "finger_slot_map"])
    if action == "start" and not device.remote_enrollment_enabled:
        return REMOTE_ENROLLMENT_DISABLED
    adapter = None
    needs_recovery = run.state in ACTIVE_STATES
    manual_read = run.state == State.MANUAL
    try:
        cipher, digest_key = template_key()
        if run.slot is None:
            mapping = slot_mapping(device)
            problem = mapping.problem_for(finger)
            if problem:
                raise EnrollmentProblem(problem)
            slot = mapping.slots[finger]
            check_saved_slot(run.enrollment_id, finger, slot)
            update(run, finger=finger, slot=slot)
        elif finger and finger != run.finger:
            raise EnrollmentProblem("This enrollment is tied to another finger. Open a new enrollment to change it.")
        else:
            check_saved_slot(run.enrollment_id, run.finger, run.slot)
        if not FingerprintCapture.objects.filter(pk=run.pk, cancel_requested=False).update(
            state=State.CONNECTING, message="",
        ):
            raise CaptureCancelled
        run.state = State.CONNECTING
        run.message = ""
        adapter = PyzkFingerprintAdapter(device)
        if needs_recovery:
            if not adapter.restore_verification():
                raise EnrollmentProblem(RECOVERY_REQUIRED)
            needs_recovery = False
        uid = verified_user(run, adapter, allow_create=action != "read", confirm_owner=confirm_owner, operator=operator)
        if cancelled(run):
            raise CaptureCancelled
        if action == "read":
            verify_and_store(run, adapter, uid, cipher, digest_key, manual=manual_read)
            return ""
        if not run.slot_approved:
            existing = adapter.template(uid, run.slot)
            occupied = existing or FingerprintTemplate.objects.filter(enrollment=run.enrollment, slot=run.slot).exists()
            if occupied and not replace:
                update(run, state=State.OCCUPIED, message="Confirm replacement to continue with this occupied slot.")
                return ""
            digest = hmac.digest(digest_key, existing, "sha256").hex() if existing else ""
            update(run, slot_approved=True, previous_digest=digest)
        else:
            existing = adapter.template(uid, run.slot)
            if existing and not hmac.compare_digest(
                run.previous_digest, hmac.digest(digest_key, existing, "sha256").hex(),
            ):
                update(run, state=State.ERROR, message=TEMPLATE_PRESENT,
                       verified_digest=hmac.digest(digest_key, existing, "sha256").hex())
                return ""
        if action == "manual":
            update(run, state=State.MANUAL, message="Enroll the selected finger on this terminal, then read and save it here.")
            return ""
        if not adapter.capture(uid, run.pin, run.slot, lambda: cancelled(run),
                               on_started=lambda: update(run, state=State.WAITING)):
            raise EnrollmentProblem("The terminal did not report a successful scan. Check the reserved slot before retrying.")
        if getattr(adapter, "requires_terminal_check", False):
            raise EnrollmentProblem(RECOVERY_REQUIRED)
        verify_and_store(run, adapter, uid, cipher, digest_key)
    except CaptureCancelled:
        update(run, state=State.CANCELLED, message="Enrollment cancelled. Check the slot before attempting another capture.")
    except TimeoutError:
        update(run, state=State.PENDING if run.verified else State.TIMEOUT,
               message="Terminal operation timed out. Check the selected slot or use manual enrollment.")
    except UnsupportedCapture as exc:
        update(run, state=State.ERROR, message=str(exc))
    except DeviceStateError as exc:
        update(run, state=State.ERROR, message=str(exc) or "The terminal returned an inconsistent roster or template list.")
    except EnrollmentProblem as exc:
        update(run, state=State.ERROR, message=str(exc))
    except DatabaseError:
        update(run, state=State.PENDING if run.verified else State.ERROR,
               message="The operation could not be completed. Check the same terminal and slot before retrying.")
    except Exception:
        if cancelled(run):
            update(run, state=State.CANCELLED, message="Enrollment cancelled. Check the slot before retrying.")
        else:
            update(run, state=State.PENDING if run.verified else State.ERROR,
                   message="The terminal operation failed. Check its connection or use manual enrollment.")
    finally:
        if adapter is not None:
            adapter.close()
        if run.state != State.SAVED and (needs_recovery or getattr(adapter, "requires_terminal_check", False)):
            update(run, state=State.READING, message=RECOVERY_REQUIRED)
        elif run.state != State.SAVED and cancelled(run):
            update(run, state=State.CANCELLED, message="Enrollment cancelled.")
    return ""
