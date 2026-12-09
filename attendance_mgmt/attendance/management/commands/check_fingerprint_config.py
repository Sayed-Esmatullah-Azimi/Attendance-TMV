import sys

from django.core.management.base import BaseCommand, CommandError

from attendance.fingerprint_config import fingerprint_configuration


class Command(BaseCommand):
    help = "Check fingerprint encryption configuration in this Django interpreter without displaying secrets."

    def handle(self, *args, **options):
        config = fingerprint_configuration()
        self.stdout.write(f"Python: {sys.executable}")
        dependency = "Available" if config.dependency_available else "Unavailable"
        self.stdout.write(f"cryptography / AESGCM: {dependency}")
        self.stdout.write(f"Key source: {config.source}")
        self.stdout.write(f"Key validation: {config.key_status}")
        self.stdout.write(f"Saved templates: {config.saved_status}")
        if config.error:
            raise CommandError(config.error)
        self.stdout.write(self.style.SUCCESS("Fingerprint encryption configuration is ready."))
