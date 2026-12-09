from django.core.management.base import BaseCommand, CommandError

from attendance.fingerprint_slots import slot_mapping
from attendance.models import Device


class Command(BaseCommand):
    help = "Diagnose the selected Django device’s finger-slot configuration without contacting the terminal."

    def add_arguments(self, parser):
        parser.add_argument("--device-id", type=int, required=True)

    def handle(self, *args, **options):
        try:
            device = Device.objects.get(pk=options["device_id"])
        except Device.DoesNotExist:
            raise CommandError(f"No device with Django Device.pk {options['device_id']}.")
        mapping = slot_mapping(device)
        if mapping.error:
            raise CommandError(mapping.diagnostic(device))
        self.stdout.write(self.style.SUCCESS(mapping.diagnostic(device)))
