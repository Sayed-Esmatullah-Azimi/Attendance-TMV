"""Read-only terminal inventory. Only physical observations can seed a profile."""
from threading import Lock
from types import SimpleNamespace

from django.core import signing
from django.utils import timezone
from zk.exception import ZKError, ZKNetworkError

from .exchange_service import check_device
from .fingerprint_device import PyzkFingerprintAdapter, exclusive_device
from .fingerprint_evidence import SUPPORTED
from .fingerprint_slots import FINGERS
from .models import DeviceCompatibility
from .transfer_devices import Conflict, Unsupported, locked, terminal_identity

REQUIRED = "Verification Required"
_report_lock = Lock()
SALT = "attendance.hardware-observation"
PROFILE_FIELDS = ("model", "platform", "firmware", "algorithm", "capacity")
MESSAGES = {
    "offline": ("Offline", "Connection failed. Retry when reachable."),
    "identity": (REQUIRED, "Serial number mismatch. Review device identity."),
    "rejected": (REQUIRED, "Session rejected. Check device access."),
    "unsupported": ("Unsupported", "Fingerprint metadata could not be read with this SDK."),
    "missing": (REQUIRED, "Serial number could not be validated."),
}


def option(connection, method):
    try:
        value = getattr(connection, method)()
    except (AttributeError, NotImplementedError, ValueError, ZKError) as error:
        if isinstance(error, ZKNetworkError):
            raise
        return None
    if isinstance(value, str):
        value = value.strip()
        if value.lower() in ("", "none", "unknown", "0", "n/a") or not value.isprintable():
            return None
    return value


def inspect_terminal(device, connection, previous):
    serial = ""
    try:
        identity = terminal_identity(connection)
        with exclusive_device(identity):
            serial = check_device(SimpleNamespace(device=device, connection=connection, identity=identity)).upper()
            if previous and previous != serial:
                return {"state": "identity"}
    except Conflict:
        return {"state": "identity"}
    except ZKNetworkError:
        raise
    except (Unsupported, AttributeError, ValueError, ZKError):
        pass

    data = {key: option(connection, method) for key, method in (
        ("model", "get_device_name"), ("firmware", "get_firmware_version"),
        ("platform", "get_platform"), ("algorithm", "get_fp_version"))}
    if option(connection, "read_sizes") and getattr(connection, "fingers_cap", 0) > 0:
        data["capacity"] = connection.fingers_cap
        free = getattr(connection, "fingers_av", None)
        if isinstance(free, int) and 0 <= free <= data["capacity"]:
            data["free"] = free
    state = "read" if serial else "missing"
    if not data["algorithm"] and not data.get("capacity"):
        state = "unsupported"
    return dict(state=state, metadata=data, serial=serial or previous)


def scan(device):
    with exclusive_device(f"attendance-{device.pk}"), locked(device):
        previous = DeviceCompatibility.objects.filter(device=device).values_list("serial", flat=True).first()
        try:
            adapter = PyzkFingerprintAdapter(device)
            try:
                result = inspect_terminal(device, adapter.connection, previous or "")
            finally:
                adapter.close()
        except (OSError, ZKNetworkError):
            result = {"state": "offline"}
        except ZKError:
            result = {"state": "rejected"}
        # A single upsert avoids simultaneous SQLite read-to-write upgrades.
        # Failed checks update reachability only, retaining previous hardware and proof.
        result.update(address=device.ip, checked_at=timezone.now())
        with _report_lock:
            DeviceCompatibility.objects.bulk_create(
                [DeviceCompatibility(device=device, **result)], update_conflicts=True,
                unique_fields=["device"], update_fields=list(result))
            return DeviceCompatibility.objects.get(device=device)


def profile(report):
    return {key: report.metadata.get(key) for key in PROFILE_FIELDS}


def snapshot(report, slots):
    return dict(device=report.device_id, serial=report.serial, hardware=profile(report), slots=slots)


def evaluate(device, mapping, reports):
    report = reports.get(device.pk)
    def status(label, reason, confirm=False):
        token = ""
        if confirm:
            token = signing.dumps([snapshot(report, mapping.slots), report.checked_at.isoformat(),
                                   str(report.observed_at)], salt=SALT, compress=True)
        return dict(status=label, reason=reason, report=report, token=token,
                    fingers=[(FINGERS[key], value) for key, value in mapping.slots.items()])

    if not report or report.address != device.ip:
        return status(REQUIRED, "Check this device first.")
    if report.state in MESSAGES:
        return status(*MESSAGES[report.state])
    if report.state != "read" or not report.serial:
        return status(REQUIRED, "Check device identity.")
    if sum(r.serial == report.serial for r in reports.values()) != 1:
        return status(REQUIRED, "Duplicate serial. Review device identity.")
    hardware = profile(report)
    if not hardware["algorithm"]:
        return status(REQUIRED, "Algorithm version unavailable.")
    if hardware["algorithm"] not in SUPPORTED:
        return status("Unsupported", "Fingerprint algorithm outside supported versions.")
    if mapping.error or len(mapping.slots) != len(FINGERS):
        return status(REQUIRED, "A complete saved mapping is required.")
    if report.observation.get("hardware") == hardware and report.observation.get("serial") == report.serial:
        same = report.observation["slots"] == mapping.slots
        if report.observation["matches"] and same:
            return status("Verified", "Physical mapping confirmed by an operator.", True)
        if same or report.observation["matches"]:
            return status("Incompatible", "Physical observation contradicts the saved mapping.", True)
        return status(REQUIRED, "Recheck the revised mapping.", True)

    if all(hardware.values()):
        source = None
        for other in reports.values():
            proof = other.observation
            if proof.get("hardware") != hardware:
                continue
            if not proof["matches"] or proof["slots"] != mapping.slots:
                return status(REQUIRED, "Conflicting observations for this hardware profile.", True)
            if sum(r.serial == proof["serial"] for r in reports.values()) == 1:
                source = other.device_id
        if source:
            return status("Compatible by Profile", f"Based on physical confirmation on device #{source}.", True)
    return status(REQUIRED, "Compare the saved mapping with a known physical reference.", True)
