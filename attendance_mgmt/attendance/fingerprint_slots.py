import json
import os
from dataclasses import dataclass, field
from pathlib import Path


FINGERS = {
    f"{hand}_{finger}": f"{hand.title()} {finger}"
    for hand in ("left", "right") for finger in ("thumb", "index", "middle", "ring", "little")
}


@dataclass(frozen=True)
class SlotMapping:
    source: str
    error: str = ""
    slots: dict = field(default_factory=dict)

    def diagnostic(self, device):
        status = self.error or f"{len(self.slots)} of 10 finger slots configured from {self.source}."
        return f"{device.name} (Django Device.pk {device.pk}). {status}"

    def problem_for(self, finger):
        if self.error:
            return self.error
        if finger not in FINGERS:
            return "Choose a finger before starting enrollment."
        if finger not in self.slots:
            return f"No verified slot for {FINGERS[finger]}. Ask an administrator to configure it or choose another finger."
        return ""


def validate_slots(value, source):
    if not isinstance(value, dict):
        return SlotMapping(source, "The mapping must be an object keyed by finger.")
    if value.keys() - FINGERS.keys():
        return SlotMapping(source, "The mapping has unexpected finger keys.")
    seen = set()
    for finger, slot in value.items():
        if type(slot) is not int or not 0 <= slot <= 9:
            return SlotMapping(source, f"{FINGERS[finger]} must use an integer slot from 0 through 9.")
        if slot in seen:
            return SlotMapping(source, f"Duplicate slot {slot}. Each finger must use a unique slot.")
        seen.add(slot)
    return SlotMapping(source, slots=value)


def external_slot_data(path=None):
    path = path or os.environ.get("ATTENDANCE_K50_FINGER_SLOTS_FILE", "").strip()
    if path:
        source = "ATTENDANCE_K50_FINGER_SLOTS_FILE"
        try:
            raw = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError, ValueError):
            raise ValueError("Could not read the legacy mapping file as UTF-8.") from None
    else:
        source = "ATTENDANCE_K50_FINGER_SLOTS"
        raw = os.environ.get(source, "").strip()
        if not raw:
            raise ValueError("No legacy mapping is configured. Supply --file or set a legacy environment variable.")
    try:
        config = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid JSON in {source}.") from None
    if not isinstance(config, dict):
        raise ValueError(f"{source} must contain a JSON object keyed by Django Device.pk.")
    return config


def global_slot_mapping():
    from .models import GlobalFingerSlotConfiguration

    slots = GlobalFingerSlotConfiguration.objects.filter(pk=1).values_list("slots", flat=True).first()
    return validate_slots({} if slots is None else slots, "Global")


def slot_mapping(device):
    if device.use_global_finger_slots:
        return global_slot_mapping()
    return validate_slots(device.finger_slot_map, "Custom")


def devices_with_slot_conflicts(devices, proposed_slots):
    from .models import FingerprintCapture, FingerprintTemplate

    fields = ("enrollment__device_id", "finger", "slot")
    templates = FingerprintTemplate.objects.filter(enrollment__device__in=devices).order_by().values_list(*fields)
    verified = FingerprintCapture.objects.filter(
        enrollment__device__in=devices, verified=True, slot__isnull=False,
    ).order_by().values_list(*fields)
    existing = templates.union(verified)
    return {device_id for device_id, finger, slot in existing if proposed_slots.get(finger) != slot}
