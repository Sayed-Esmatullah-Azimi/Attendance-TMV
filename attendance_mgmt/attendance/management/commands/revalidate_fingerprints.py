from collections import Counter
from time import monotonic

from django.core.management.base import BaseCommand, CommandError

from attendance import fingerprint_evidence as evidence, fingerprint_recovery as recovery
from attendance.department_copy import eligible, local_pin, people_in_scope, valid_pin
from attendance.fingerprint_device import DeviceBusy, exclusive_device
from attendance.fingerprint_service import EnrollmentProblem
from attendance.organization import backup_database
from attendance.transfer_devices import Conflict


class Command(BaseCommand):
    help = "Compare pending fingerprints with verified source terminals. Default: read-only preview."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true")
        mode.add_argument("--apply", action="store_true")
        parser.add_argument("--retries", type=int, default=1, choices=range(6))
        parser.add_argument("--device", type=int, action="append")

    def handle(self, *args, **opts):
        try:
            with exclusive_device("fingerprint-revalidation"):
                self.run(opts)
        except DeviceBusy:
            raise CommandError("Another revalidation is running.") from None
        except (Conflict, EnrollmentProblem) as error:
            raise CommandError(str(error)) from None
        except Exception:
            raise CommandError("Revalidation stopped. Check device access, SQLite and backup permissions.") from None

    def run(self, opts):
        query = recovery.records()
        if opts["device"]:
            query = query.filter(enrollment__device_id__in=opts["device"])
        self.stdout.write("PREVIEW (no writes)")
        self.stdout.write(str(evidence.counts(query)))
        employees = people_in_scope().filter(branch__isnull=False, department__isnull=False).exclude(
            branch__status="Inactive").select_related("department")
        self.stdout.write("Local employees eligible with a mapped PIN (before destination checks): %d" %
                          sum(eligible(p) and p.department is not None and p.department.branch_id in (None, p.branch_id)
                              and valid_pin(local_pin(p)) for p in employees))
        last = 0

        def progress(pk, done, total):
            nonlocal last
            if done == total or monotonic() - last >= 1:
                self.stdout.write(f"Device {pk}: " + (f"{done}/{total} user reads" if total else "connecting"))
                self.stdout.flush()
                last = monotonic()

        report = recovery.preview(query, retries=opts["retries"], progress=progress)
        self.stdout.write(f"Authenticated pending records: {report.authenticated}/{len(report.devices)}")
        for pk in sorted(set(report.devices.values())):
            reasons = Counter(reason for key, reason in report.reasons.items() if report.devices[key] == pk)
            for reason, count in sorted(reasons.items()):
                self.stdout.write(f"Device {pk}: {count} - {reason}")
        self.stdout.write(f"Eligible corrections: {len(report.proofs)}. Pending after proposed corrections: "
                          f"{len(report.devices)-len(report.proofs)}")
        if not opts["apply"] or not report.proofs:
            self.stdout.write("No changes made.")
            return
        filename = backup_database("before-fingerprint-revalidation")
        self.stdout.write(f"Verified SQLite backup: {filename}")
        self.stdout.write(f"Revalidated: {recovery.apply_verified(report)}")
        self.stdout.write(str(evidence.counts(query.all())))
