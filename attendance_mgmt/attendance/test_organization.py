import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.urls import reverse

from .models import Branch, Department, Device, DeviceEnrollment, Employee
from .organization import backup_database
from .test_transfer import TerminalCase


class OrganizationTests(TerminalCase):
    def setUp(self):
        super().setUp()
        Branch.objects.update(status="Active")
        self.url = reverse("admin:attendance_device_branch_preview")
        self.data = {"name": "Ayla", "user_id": "009", "role": "user", "verification_mode": "fingerprint"}

    def unassigned(self, name, number):
        return Device.objects.create(name=name, ip=f"192.0.2.{number}", password="0")

    def test_preview_correct_skip_and_confirm_once(self):
        first = self.unassigned(" WEST ", 12)
        second = self.unassigned("West", 13)
        third = self.unassigned("Other", 14)
        fourth = self.unassigned("West", 15)
        page = self.client.get(self.url)
        self.assertContains(page, second.ip)
        self.assertContains(page, "Exact name match", count=3)
        self.assertContains(page, "No exact name match")
        self.assertEqual(Device.objects.filter(branch=None).count(), 4)
        data = {"preview": page.context["preview"], f"branch_{first.pk}": self.branch.pk,
                f"branch_{second.pk}": self.target.branch_id, f"branch_{third.pk}": self.branch.pk,
                f"branch_{fourth.pk}": ""}
        with patch("attendance.organization.backup_database", return_value="test.sqlite3") as backup:
            self.assertEqual(self.client.post(self.url, data).status_code, 302)
            self.client.post(self.url, data)
            backup.assert_called_once()
        self.assertEqual(list(Device.objects.order_by("pk").values_list("branch_id", flat=True)),
                         [self.branch.pk, self.target.branch_id, self.branch.pk, self.target.branch_id,
                          self.branch.pk, None])

    def test_ambiguous_inactive_duplicate_ip_and_conflict(self):
        Branch.objects.create(branch_name_dr="West", type="school", status="Active")
        Branch.objects.create(branch_name="Closed", type="school", status="Inactive")
        self.unassigned("West", 14)
        self.unassigned("Closed", 15)
        self.unassigned("East", 10)
        DeviceEnrollment.objects.create(employee=Employee.objects.get(), device=self.unassigned("East", 16))
        page = self.client.get(self.url)
        for warning in ("Multiple branches match", "Branch is not active", "Duplicate device address",
                        "Employee branch differs"):
            self.assertContains(page, warning)
        self.assertNotContains(page, " selected>")

    def test_backup_failure_and_stale_preview_are_safe(self):
        device = self.unassigned("West", 12)
        data = {"preview": self.client.get(self.url).context["preview"], f"branch_{device.pk}": self.branch.pk}
        with patch("attendance.organization.backup_database", side_effect=OSError) as backup:
            self.client.post(self.url, data)
            self.assertTrue(Device.objects.filter(pk=device.pk, branch=None).exists())
            Device.objects.filter(pk=device.pk).update(branch=self.target.branch)
            self.client.post(self.url, data)
            backup.assert_called_once()
        device.refresh_from_db()
        self.assertEqual(device.branch_id, self.target.branch_id)

    def test_backup_contents_on_isolated_file(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.sqlite3"
            db = sqlite3.connect(source)
            db.execute("create table sample as select 42 as number")
            db.close()
            with patch.dict("os.environ", LOCALAPPDATA=directory), patch("attendance.organization.connection") as conn:
                conn.settings_dict = {"NAME": source}
                filename = backup_database()
            copy = sqlite3.connect(Path(directory) / "AttendFlow" / "Backups" / filename)
            try:
                self.assertEqual(copy.execute("select * from sample").fetchone(), (42,))
            finally:
                copy.close()

    def test_same_name_devices_are_distinguishable(self):
        second = Device.objects.create(name=self.source.name, ip="192.0.2.91", branch=self.branch, password="0")
        unit = Department.objects.create(branch=self.branch, department_name="Teaching")
        page = self.client.get(reverse("add_department_employee", args=[unit.pk]))
        labels = [item["label"] for item in page.context["capture_picker"]["devices"]]
        self.assertEqual(len(set(labels)), 2)
        for device in (self.source, second):
            self.assertContains(page, f"West (West) · #{device.pk}")

    def test_registration_from_department_only(self):
        unit = Department.objects.create(branch=self.branch, department_name="Teaching")
        result = self.client.post(reverse("add_employee"), {**self.data, "department": unit.pk})
        self.assertEqual(result.status_code, 302)
        employee = Employee.objects.get(first_name="Ayla")
        self.assertEqual(employee.branch_id, self.branch.pk)
        self.assertEqual(employee.enrollments.get().device_id, self.source.pk)

    def test_shared_tree_uses_employee_home_and_keeps_shared_definition(self):
        parent = Department.objects.create(department_name="West only", branch=self.branch)
        shared = Department.objects.create(department_name="Support", parent_department=parent)
        url = reverse("add_department_employee", args=[shared.pk])
        self.assertFormError(self.client.post(url, self.data).context["form"], "branch", "This field is required.")
        scoped = url + f"?branch={self.target.branch_id}"
        self.assertEqual(self.client.post(scoped, {**self.data, "branch": self.branch.pk}).status_code, 200)
        self.assertEqual(self.client.post(scoped, self.data).status_code, 302)
        employee = Employee.objects.get(first_name="Ayla")
        self.assertEqual(employee.enrollments.get().device_id, self.target.pk)
        page = self.client.get(reverse("departments"), {"branch": self.target.branch_id, "department": shared.pk})
        self.assertContains(page, scoped)
        self.assertContains(page, "Ayla", count=1)
        self.assertEqual(page.context["selected_path"], "Support")
        child = reverse("add_child_department", args=[shared.pk]) + f"?branch={self.target.branch_id}"
        self.assertEqual(self.client.post(child, {"department_name": "East only"}).status_code, 302)
        self.assertEqual(Department.objects.get(department_name="East only").branch_id, self.target.branch_id)
        shared.refresh_from_db()
        self.assertIsNone(shared.branch_id)

    def test_tree_and_preview_permissions(self):
        self.operator.is_superuser = False
        self.operator.save()
        self.operator.user_permissions.add(Permission.objects.get(codename="view_department"))
        self.assertNotContains(self.client.get(reverse("departments")), "Test 81")
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_move_preserves_employee_home(self):
        self.assertEqual(self.preview("move")["counts"]["ready"], 1)
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(Employee.objects.get().branch_id, self.branch.pk)

    def test_copy_preserves_employee_home_and_directory_counts(self):
        self.preview()
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(Employee.objects.get().branch_id, self.branch.pk)
        self.assertEqual([d.employee_count for d in self.client.get("/").context["device_list"]], [1, 1])
