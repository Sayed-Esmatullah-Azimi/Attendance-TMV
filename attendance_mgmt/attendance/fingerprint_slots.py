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
            return f"No verified slot for {FINGERS[finger]}. Configure this finger before starting."
        return ""


def validate_slots(value, source):
    if not isinstance(value, dict):
        return SlotMapping(source, "The device entry must be an object keyed by finger.")
    if not value:
        return SlotMapping(source, "Record at least one verified finger slot.")
    if value.keys() - FINGERS.keys():
        return SlotMapping(source, "The device entry has unexpected finger keys.")
    seen = set()
    for finger, slot in value.items():
        if type(slot) is not int or not 0 <= slot <= 9:
            return SlotMapping(source, f"{FINGERS[finger]} must use an integer slot from 0 through 9.")
        if slot in seen:
            return SlotMapping(source, f"Duplicate slot {slot}. Each finger must use a unique slot.")
        seen.add(slot)
    return SlotMapping(source, slots=value)


def external_slot_mapping(device_id):
    path = os.environ.get("ATTENDANCE_K50_FINGER_SLOTS_FILE", "").strip()
    if path:
        source = "ATTENDANCE_K50_FINGER_SLOTS_FILE"
        try:
            raw = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError, ValueError):
            return SlotMapping(source, f"Could not read the UTF-8 file in {source}.")
    else:
        source = "ATTENDANCE_K50_FINGER_SLOTS"
        raw = os.environ.get(source, "").strip()
        if not raw:
            return SlotMapping("none", "No finger-slot configuration is set.")
    try:
        config = json.loads(raw)
    except (ValueError, RecursionError):
        return SlotMapping(source, f"Invalid JSON in {source}.")
    if not isinstance(config, dict):
        return SlotMapping(source, f"{source} must contain a JSON object keyed by Django Device.pk.")
    key = str(device_id)
    if key not in config:
        return SlotMapping(source, f"No entry for Django Device.pk {key} in {source}.")
    return validate_slots(config[key], source)


def slot_mapping(device):
    if device.finger_slot_map:
        return validate_slots(device.finger_slot_map, "the locally saved device map")
    return external_slot_mapping(device.pk)
