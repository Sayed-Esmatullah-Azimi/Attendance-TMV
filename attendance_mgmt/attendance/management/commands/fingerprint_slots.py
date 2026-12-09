from django.core.management.base import BaseCommand, CommandError
from django.views.decorators.debug import sensitive_variables

from attendance.fingerprint_device import DeviceBusy, PyzkFingerprintAdapter, exclusive_device
from attendance.models import Device, FingerprintCapture
from attendance.fingerprint_service import ACTIVE_STATES, pin_key


class Command(BaseCommand):
    help = "Read the occupied fingerprint slot numbers for one exact terminal user. No template is written."

    def add_arguments(self, parser):
        parser.add_argument("--device-id", required=True, type=int)
        parser.add_argument("--uid", type=int)
        parser.add_argument("--user-id", required=True)

    @sensitive_variables()
    def handle(self, *args, **options):
        try:
            device = Device.objects.get(pk=options["device_id"])
        except Device.DoesNotExist:
            raise CommandError("Device ID not found.")
        adapter = None
        try:
            with exclusive_device(device.pk):
                if FingerprintCapture.objects.filter(enrollment__device=device, state__in=ACTIVE_STATES).exists():
                    raise CommandError("Finish or cancel the current enrollment on this device before checking slots.")
                adapter = PyzkFingerprintAdapter(device)
                try:
                    roster = adapter.roster()
                    expected_uid, pin = options["uid"], options["user_id"]
                    matches = [user for user in roster if pin_key(user.pin) == pin_key(pin)]
                    if len(matches) != 1 or matches[0].pin != pin:
                        raise CommandError("The exact terminal User ID and UID could not be verified.")
                    uid = matches[0].uid
                    if (expected_uid is not None and expected_uid != uid) or sum(
                        user.uid == uid for user in roster
                    ) != 1:
                        raise CommandError("The exact terminal User ID and UID could not be verified.")
                    slots = sorted(adapter.slot_templates(uid))
                    self.stdout.write(f"Internal UID: {uid}")
                    self.stdout.write("Occupied slots: " + (", ".join(map(str, slots)) if slots else "none"))
                finally:
                    adapter.close()
        except DeviceBusy:
            raise CommandError("The terminal is busy with another operation.")
        except CommandError:
            raise
        except Exception:
            raise CommandError("Could not read verified slot numbers from the selected terminal.") from None
