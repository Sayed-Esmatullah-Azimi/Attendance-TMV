from django.core.management.base import BaseCommand, CommandError

from attendance.fingerprint_slots import slot_mapping
from attendance.models import Device


class Command(BaseCommand):
    help = "Check a device's remote enrollment setting and finger-slot configuration without contacting the terminal."

    def add_arguments(self, parser):
        parser.add_argument("--device-id", type=int, required=True)

    def handle(self, *args, **options):
        try:
            device = Device.objects.get(pk=options["device_id"])
        except Device.DoesNotExist:
            raise CommandError(f"No device with Django Device.pk {options['device_id']}.")
        status = "Enabled" if device.remote_enrollment_enabled else "Disabled"
        self.stdout.write(f"Remote fingerprint enrollment: {status}")
        mapping = slot_mapping(device)
        if mapping.error:
            raise CommandError(mapping.diagnostic(device))
        self.stdout.write(self.style.SUCCESS(mapping.diagnostic(device)))
