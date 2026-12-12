from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from attendance.fingerprint_slots import devices_with_slot_conflicts, external_slot_data, validate_slots
from attendance.models import Device


class Command(BaseCommand):
    help = "Preview or save verified legacy finger-slot maps as device-specific configuration."

    def add_arguments(self, parser):
        parser.add_argument("--file", help="Path to a UTF-8 JSON file keyed by Django device ID.")
        parser.add_argument("--apply", action="store_true", help="Save mappings that pass validation.")
        parser.add_argument("--allow-conflicts", action="store_true", help="Acknowledge conflicts with saved fingerprint slots.")

    @transaction.atomic
    def handle(self, *args, **options):
        try:
            entries = external_slot_data(options["file"])
        except ValueError as error:
            raise CommandError(str(error)) from error

        devices = {str(device.pk): device for device in Device.objects.all()}
        count = 0
        for key, value in entries.items():
            device = devices.get(key)
            if device is None:
                self.stderr.write(f"Skipped device key {key!r}: no matching Django device.")
                continue
            label = f"{device.name} (Django Device.pk {device.pk})"
            if device.finger_slot_map or not device.use_global_finger_slots:
                self.stdout.write(f"Skipped {label}: a custom configuration already exists.")
                continue
            mapping = validate_slots(value, "legacy import")
            if mapping.error or not mapping.slots:
                self.stderr.write(f"Skipped {label}: {mapping.error or 'no verified slots'}.")
                continue
            if devices_with_slot_conflicts([device], mapping.slots) and not options["allow_conflicts"]:
                self.stderr.write(f"Skipped {label}: mapping conflicts with saved fingerprint slots. Review before using --allow-conflicts.")
                continue
            if options["apply"]:
                updated = Device.objects.filter(pk=device.pk, use_global_finger_slots=True, finger_slot_map={}).update(
                    finger_slot_map=mapping.slots, use_global_finger_slots=False,
                )
                if not updated:
                    self.stderr.write(f"Skipped {label}: configuration changed during import.")
                    continue
            count += 1
            self.stdout.write(f"{label}: {len(mapping.slots)} verified slot(s).")
        self.stdout.write(f"{'Imported' if options['apply'] else 'Ready to import'} {count} device mapping(s).")
