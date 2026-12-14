from unittest.mock import patch

from django.db import transaction
from django.urls import reverse

from .branch_assignments import reconcile
from .cms_import import apply_import, preview_import
from .models import BranchAssignment, Department, Device, DeviceEnrollment, Employee, TerminalRoleEvent
from .test_management import exports, uploads
from .test_transfer import TerminalCase


class BranchAssignmentTests(TerminalCase):
    def local(self, person):
        return set(person.branch_assignments.filter(active=True).values_list("device_id", flat=True))

    def test_backfill_no_hardware_or_enrollment_and_no_duplicates(self):
        with patch("attendance.fingerprint_device._connect_to_device") as connect:
            Employee.objects.bulk_create([Employee(first_name="Test", last_name="81", branch=self.branch)])
            person = Employee.objects.order_by("-pk").first()
            self.assertEqual(reconcile()["created"], 1)
            self.assertEqual(reconcile(), dict(created=0, reactivated=0, retired=0))
            self.assertEqual(self.local(person), {self.source.pk})
            self.assertFalse(person.enrollments.exists())
            self.assertFalse(TerminalRoleEvent.objects.filter(employee_id=person.pk).exists())
            self.assertEqual(DeviceEnrollment.objects.count(), 1)
            connect.assert_not_called()

    def test_branch_and_device_changes_with_rollback(self):
        person = Employee.objects.create(first_name="Auto", branch=self.branch)
        new = Device.objects.create(name="Additional", ip="192.0.2.75", branch=self.branch)
        self.assertEqual(self.local(person), {new.pk, self.source.pk})
        new.branch = self.target.branch
        new.save(update_fields=["branch"])
        self.assertEqual(self.local(person), {self.source.pk})
        person.branch = self.target.branch
        person.save(update_fields=["branch"])
        self.assertEqual(self.local(person), {new.pk, self.target.pk})
        with transaction.atomic():
            person.branch = None
            person.save()
            self.assertFalse(self.local(person))
            transaction.set_rollback(True)
        self.assertEqual(self.local(person), {new.pk, self.target.pk})
        self.assertEqual(DeviceEnrollment.objects.get().uid, 81)

    def test_ineligible_and_ambiguous_records(self):
        person = Employee.objects.create(first_name="Test")
        self.assertFalse(self.local(person))
        person.branch = self.branch
        for status in ("Resigned", "Terminated"):
            person.employment_status = status
            person.save()
            self.assertFalse(self.local(person))
        person.employment_status = "On Leave"
        person.save()
        self.assertEqual(self.local(person), {self.source.pk})
        person.department = Department.objects.create(department_name="Elsewhere", branch=self.target.branch)
        person.save()
        self.assertFalse(self.local(person))
        person.department = None
        person.save()
        Device.objects.create(name="Duplicate", ip=self.source.ip, branch=self.branch)
        self.assertFalse(self.local(person))

    def test_explicit_exclusion_survives_reconciliation(self):
        person = Employee.objects.create(first_name="Except", branch=self.branch)
        item = person.branch_assignments.get()
        url = reverse("admin:attendance_branchassignment_change", args=[item.pk])
        self.assertEqual(self.client.post(url, {"excluded": "on", "_save": "Save"}).status_code, 302)
        reconcile()
        self.assertFalse(self.local(person))
        self.assertEqual(self.client.post(url, {"_save": "Save"}).status_code, 302)
        self.assertEqual(self.local(person), {self.source.pk})
        self.operator.is_superuser = False
        self.operator.save()
        self.assertEqual(self.client.post(url, {"excluded": "on"}).status_code, 403)

    def test_archived_move_and_manual_unlink_do_not_reappear(self):
        row = DeviceEnrollment.objects.get()
        self.preview("move")
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        reconcile()
        self.assertNotIn(self.source.pk, self.local(row.employee))
        self.assertTrue(DeviceEnrollment.all_objects.filter(pk=row.pk, active=False).exists())
        person = Employee.objects.create(first_name="Unlink", branch=self.branch)
        link = DeviceEnrollment.objects.create(employee=person, device=self.source, user_id="029")
        self.assertEqual(self.client.post(reverse("remove_enrollment", args=[person.pk, link.pk])).status_code, 302)
        reconcile()
        self.assertFalse(self.local(person))
        self.assertTrue(person.branch_assignments.get().excluded)

    def test_cms_bulk_import_and_reimport(self):
        files = exports(employees=[{"branch_id": 71}])
        # Import the complete fixture, then add the terminal before the next CMS employee batch.
        preview = preview_import(uploads(files))
        self.assertTrue(apply_import(uploads(files), preview.signature).applied)
        device = Device.objects.create(name="CMS", ip="192.0.2.77", branch_id=71)
        self.assertEqual(self.local(Employee.objects.get(pk=91)), {device.pk})
        for branch in (71, 71, 72):
            files = exports(employees=[{"branch_id": 71}, {"branch_id": branch}])
            preview = preview_import(uploads(files))
            self.assertTrue(apply_import(uploads(files), preview.signature).applied)
            person = Employee.objects.get(pk=92)
            self.assertEqual(self.local(person), {device.pk} if branch == 71 else set())
            self.assertFalse(person.enrollments.exists())

    def test_registration_states_and_counts(self):
        person = Employee.objects.create(first_name="Local", branch=self.branch)
        url = reverse("device_employees", args=[self.source.pk])
        self.assertContains(self.client.get(url), "<td>Assigned</td>", html=True)
        row = DeviceEnrollment.objects.create(employee=person, device=self.source, user_id="025", uid=25)
        self.assertFalse(self.local(person))
        self.assertEqual(row.registration_status, "Pending Registration")
        row.verified_uid, row.verified_pin = 25, "025"
        row.save()
        self.assertContains(self.client.get(url), "<td>Verified</td>", html=True)
        self.assertEqual(self.client.get("/").context["device_list"].get(pk=self.source.pk).employee_count, 2)

    def test_registration_defaults_to_all_eligible_devices(self):
        self.target.branch = self.branch
        self.target.save()
        unit = Department.objects.create(branch=self.branch, department_name="Office")
        data = {"name": "New", "department": unit.pk, "user_id": "078", "role": "user"}
        response = self.client.post(reverse("add_employee"), data)
        self.assertEqual(response.status_code, 302)
        person = Employee.objects.get(first_name="New")
        self.assertCountEqual(person.enrollments.values_list("device_id", flat=True), [self.source.pk, self.target.pk])
        self.assertFalse(BranchAssignment.objects.filter(employee=person, active=True).exists())

    def test_inactive_registration_creates_no_terminal_records(self):
        unit = Department.objects.create(branch=self.branch, department_name="Office")
        data = {"name": "Former", "department": unit.pk, "user_id": "089", "role": "user",
                "employment_status": "Resigned", "add_devices": [self.source.pk]}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("add_employee"), data)
        self.assertEqual(response.status_code, 302)
        person = Employee.objects.get(first_name="Former")
        self.assertFalse(person.enrollments.exists())
        self.assertFalse(self.local(person))
        self.assertEqual(self.first.registrations, 0)
