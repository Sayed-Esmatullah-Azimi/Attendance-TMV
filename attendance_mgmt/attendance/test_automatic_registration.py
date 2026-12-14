from unittest.mock import patch

from django.urls import reverse
from zk.user import User

from .models import Department, DeviceEnrollment, Employee, FingerprintCapture, TerminalProfile
from .role_sync import poll
from .test_transfer import TerminalCase


class AutomaticRegistrationTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.department = Department.objects.create(branch=self.branch, department_name="HR")
        self.url = reverse("add_employee")
        self.data = {"user_id": "905", "name": "Nadia Test", "branch": self.branch.pk,
                     "department": self.department.pk, "role": "user"}

    def create(self, **values):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, {**self.data, **values})
        self.assertEqual(response.status_code, 302, getattr(response.context, "errors", None))
        self.row = DeviceEnrollment.objects.get(user_id="905", device=self.source)
        return response

    def test_single_device_save_and_direct_enrollment(self):
        self.create()
        self.assertEqual(self.first.registrations, 1)
        self.assertEqual(self.first.people[self.row.uid].user_id, "905")
        self.assertEqual(self.row.verified_uid, self.row.uid)
        self.assertEqual(self.row.role_events.first().result, "Synchronized")
        self.assertFalse(FingerprintCapture.objects.exists())
        poll()
        self.assertEqual(self.first.registrations, 1)
        url = reverse("enroll_assigned", args=[self.row.employee_id, self.row.pk])
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(FingerprintCapture.objects.get().enrollment, self.row)
        response = self.client.get(reverse("employee_details", args=[self.row.employee_id]))
        self.assertNotContains(response, "Link Terminal")
        self.assertNotIn("Internal UID", response.content.decode().split("Advanced details")[0])

    def test_duplicate_and_foreign_identity_do_not_write(self):
        self.first.people[90] = User(90, "Different Employee", 0, user_id="905")
        self.create()
        self.assertIsNone(self.row.uid)
        self.assertEqual(self.row.role_events.first().result, "Failed")
        self.assertEqual(self.client.post(self.url, self.data).status_code, 200)
        self.assertEqual(Employee.objects.filter(first_name="Nadia").count(), 1)
        self.assertEqual(self.first.registrations, 0)

    def test_offline_retry_and_multi_device(self):
        self.target.branch = self.branch
        self.target.save()
        self.first.offline = True
        self.create(add_devices=[self.source.pk, self.target.pk], role="supervisor")
        self.assertEqual(self.row.role_events.first().result, "Offline")
        self.assertEqual(self.second.people[1].privilege, 14)
        self.first.offline = False
        poll()
        self.row.refresh_from_db()
        self.assertEqual(self.first.people[self.row.uid].privilege, 14)
        self.assertEqual(self.row.role_events.first().result, "Synchronized")

    def test_unverified_response_never_succeeds(self):
        with patch.object(self.first, "set_user"):
            self.create()
        self.assertEqual(self.row.role_events.first().result, "Failed")
        self.assertIsNone(self.row.uid)

    def test_normalized_local_pin_never_creates_another_device_account(self):
        existing = DeviceEnrollment.objects.get()
        existing.user_id = "0905"
        existing.save(update_fields=["user_id"])
        self.create()
        self.assertIsNone(self.row.uid)
        self.assertEqual(self.row.role_events.first().result, "Failed")
        self.assertEqual(self.first.registrations, 0)

    def test_save_and_enroll_without_a_second_device_choice(self):
        token = self.client.get(self.url).context["fingerprint_form_token"]
        response = self.create(action="save_enroll", fingerprint_form=token)
        capture = FingerprintCapture.objects.get()
        self.assertEqual(capture.enrollment_id, self.row.pk)
        self.assertRedirects(response, reverse("fingerprint_capture", args=[capture.pk]))
        self.assertEqual(self.first.registrations, 1)

    def test_local_role_is_retained_and_cannot_be_assigned_to_new_user(self):
        self.assertEqual(self.client.post(self.url, {**self.data, "role": "manager"}).status_code, 200)
        self.create()
        profile = TerminalProfile.objects.get(employee=self.row.employee)
        profile.role = "manager"
        profile.save()
        url = reverse("edit_employee", args=[self.row.employee_id])
        self.assertEqual(self.client.post(url, {**self.data, "role": ""}).status_code, 302)
        profile.refresh_from_db()
        self.assertEqual(profile.role, "manager")

    def test_admin_assigns_unallocated_device_without_changing_other_settings(self):
        self.target.branch = None
        self.target.save(update_fields=["branch"])
        url = reverse("admin:attendance_device_changelist") + "?branch__isnull=True"
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'name="form-0-branch"')
        original = self.target.ip, self.target.password, self.target.finger_slot_map
        response = self.client.post(url, {
            "form-TOTAL_FORMS": 1, "form-INITIAL_FORMS": 1, "form-0-id": self.target.pk,
            "form-0-branch": self.branch.pk, "_save": "Save",
        })
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.branch_id, self.branch.pk)
        self.assertEqual((self.target.ip, self.target.password, self.target.finger_slot_map), original)
