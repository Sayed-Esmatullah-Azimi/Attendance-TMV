import csv
import io
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from .cms_import import NULL_MARKER, TABLES, apply_import, preview_import
from .models import (
    APIUser, AutoFetchDeviceStatus, Branch, CMSImportBaseline, Department, Device,
    DeviceEnrollment, Employee, FingerprintCapture, FingerprintTemplate, TerminalProfile,
)


CMS_COLUMNS = {
    "branches": """branch_id type branch_type branch_name branch_name_tr branch_name_dr
        branch_name_ps code branch_code filename province school_region phone_number email
        established_date status school_type language school_id finance_code school_principal
        school_principal_id transaction_code serial_no refund_serial_no transaction_allow_date
        finance_pathname created_at updated_at""".split(),
    "departments": """department_id department_name department_name_tr branch_id type created_at
        updated_at department_head alternative_department_head parent_department""".split(),
    "employees": """employee_id first_name last_name father_name date_of_birth gender photo
        marital_status national_id hire_date employment_status department_id job_id position
        manager_id phone_number email address_id staff salary_staff salary_job_title job_type
        major experience corporate_email contract_type nationality ethnicity province district
        village education_level goverment_employee disability disability_status tin_number
        blood_group terminated_date cover_letter is_foreign_employee branch_id created_at updated_at""".split(),
}


def exports(**overrides):
    rows = {
        "branches": [
            {"branch_id": 71, "type": "school", "branch_type": "central", "language": "dr",
             "branch_name": "آموزش", "code": "0012"},
            {"branch_id": 72, "type": "campus", "branch_type": "provincial", "language": "tr"},
        ],
        "departments": [
            {"department_id": 81, "department_name": "پژوهش", "department_name_tr": "Araştırma",
             "branch_id": 71, "parent_department": 82,
             "department_head": 91, "alternative_department_head": 92},
            {"department_id": 82, "department_name": "Operations", "branch_id": 71},
        ],
        "employees": [
            {"employee_id": 91, "first_name": "Deniz", "last_name": "Öztürk", "branch_id": 72,
             "department_id": 81, "manager_id": 92, "job_id": 123, "address_id": 456,
             "is_foreign_employee": 1, "national_id": "0012", "phone_number": "",
             "cover_letter": 'First line, "quoted"\r\nSecond line.',
             "created_at": "2025-02-03 09:10:11", "date_of_birth": "1990-03-12",
             "email": "example91@example.invalid"},
            {"employee_id": 92, "first_name": "مریم", "last_name": "آزمایشی", "manager_id": 91,
             "is_foreign_employee": 0, "email": ""},
        ],
    }
    for table, changes in overrides.items():
        for row, update in zip(rows[table], changes):
            row.update(update)
    files = {}
    for table, names in CMS_COLUMNS.items():
        headers = list(reversed(names))
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows([row.get(name, NULL_MARKER) for name in headers] for row in rows[table])
        files[table] = stream.getvalue().encode("utf-8-sig" if table == "employees" else "utf-8")
    return files


def uploads(files):
    return {table: SimpleUploadedFile(f"{table}.csv", data, content_type="text/csv")
            for table, data in files.items()}


class CMSImportTests(TestCase):
    def test_physical_schema_columns_primary_keys_and_lookup_indexes(self):
        indexed = {
            "branches": {"school_id", "school_principal_id"},
            "departments": {"branch_id", "parent_department", "department_head", "alternative_department_head"},
            "employees": {"department_id", "job_id", "manager_id", "address_id", "branch_id"},
        }
        with connection.cursor() as cursor:
            for table, expected in CMS_COLUMNS.items():
                with self.subTest(table=table):
                    description = connection.introspection.get_table_description(cursor, table)
                    self.assertCountEqual([column.name for column in description], expected)
                    self.assertSetEqual({column.column for column in TABLES[table]._meta.concrete_fields},
                                        set(expected))
                    constraints = connection.introspection.get_constraints(cursor, table)
                    self.assertEqual([c["columns"] for c in constraints.values() if c["primary_key"]],
                                     [[expected[0]]])
                    self.assertTrue(indexed[table] <= {c["columns"][0] for c in constraints.values()
                                                      if c["index"] and len(c["columns"]) == 1})
                    self.assertFalse(any(c["foreign_key"] for c in constraints.values()))

    def import_files(self, files):
        preview = preview_import(uploads(files))
        self.assertEqual(preview.issues, [])
        result = apply_import(uploads(files), preview.signature)
        self.assertTrue(result.applied, result.issues)
        return result

    def test_preview_roundtrip_and_identical_repeat(self):
        files = exports()
        preview = preview_import(uploads(files))
        self.assertEqual(preview.issues, [])
        self.assertEqual(preview.summary["employees"]["new"], 2)
        self.assertFalse(Employee.objects.exists())
        self.assertFalse(CMSImportBaseline.objects.exists())
        self.import_files(files)
        employee = Employee.objects.get(pk=91)
        other = Employee.objects.get(pk=92)
        department = Department.objects.get(pk=81)
        self.assertEqual(employee.last_name, "Öztürk")
        self.assertEqual(other.first_name, "مریم")
        self.assertEqual(department.department_name_tr, "Araştırma")
        self.assertEqual(department.parent_department_id, 82)
        self.assertEqual((department.department_head_id, department.alternative_department_head_id), (91, 92))
        self.assertEqual((employee.department_id, employee.branch_id, employee.job_id, employee.address_id),
                         (81, 72, 123, 456))
        self.assertEqual((employee.manager_id, other.manager_id), (92, 91))
        self.assertEqual(employee.created_at, datetime(2025, 2, 3, 4, 40, 11, tzinfo=timezone.utc))
        self.assertEqual(employee.national_id, "0012")
        self.assertEqual(employee.phone_number, "")
        self.assertEqual(employee.cover_letter, 'First line, "quoted"\r\nSecond line.')
        self.assertIsNone(employee.father_name)
        self.assertEqual(other.email, "")
        self.assertFalse(DeviceEnrollment.objects.exists())
        result = self.import_files(files)
        self.assertEqual(result.summary["employees"]["unchanged"], 2)
        self.assertEqual(Employee.objects.count(), 2)
        self.assertEqual(CMSImportBaseline.objects.count(), 6)
        manual = Employee.objects.create(first_name="Local", last_name="Example")
        self.assertGreater(manual.pk, 92)

    def test_manual_collision_blocks_all_writes(self):
        Employee.objects.create(pk=91, first_name="Local", last_name="Example")
        files = exports()
        plan = preview_import(uploads(files))
        self.assertEqual(plan.summary["employees"]["conflicting"], 1)
        self.assertFalse(apply_import(uploads(files), plan.signature).applied)
        self.assertEqual(Employee.objects.get(pk=91).first_name, "Local")
        self.assertFalse(Branch.objects.exists())

    def test_local_edits_survive_repeat_and_conflicts_are_reported(self):
        files = exports()
        self.import_files(files)
        Employee.objects.filter(pk=91).update(position="Local position")
        self.import_files(files)
        self.import_files(exports(employees=[{"staff": "CMS staff"}]))
        self.assertEqual(Employee.objects.get(pk=91).staff, "CMS staff")
        files = exports(employees=[{"position": "CMS position", "staff": "New CMS staff"}])
        plan = preview_import(uploads(files))
        self.assertEqual(plan.summary["employees"]["conflicting"], 1)
        self.assertTrue(any(issue.column == "position" for issue in plan.issues))
        self.assertFalse(apply_import(uploads(files), plan.signature).applied)
        employee = Employee.objects.get(pk=91)
        self.assertEqual((employee.position, employee.staff), ("Local position", "CMS staff"))

    def test_update_preserves_changed_reference_and_timestamp(self):
        self.import_files(exports())
        result = self.import_files(exports(employees=[{"branch_id": 71,
                                                       "updated_at": "2025-02-04T08:30:00+04:30"}]))
        self.assertEqual(result.summary["employees"]["updated"], 1)
        employee = Employee.objects.get(pk=91)
        self.assertEqual(employee.branch_id, 71)
        self.assertEqual(employee.updated_at, datetime(2025, 2, 4, 4, 0, tzinfo=timezone.utc))

    def test_employee_csv_keeps_local_assignments_and_reports_a_branch_change(self):
        files = exports()
        self.import_files(files)
        first = Device.objects.create(name="Terminal A", ip="192.0.2.20", password="0", branch_id=72)
        second = Device.objects.create(name="Terminal B", ip="192.0.2.21", password="0", branch_id=72)
        DeviceEnrollment.objects.create(employee_id=91, device=first, user_id="0012", uid=6)
        DeviceEnrollment.objects.create(employee_id=91, device=second)
        before = list(DeviceEnrollment.objects.values_list("pk", "device_id", "user_id", "uid"))

        def employee_upload(cms_files):
            return uploads({"employees": cms_files["employees"]})

        repeat = preview_import(employee_upload(files), table="employees")
        self.assertEqual(repeat.summary["employees"]["unchanged"], 2)
        self.assertTrue(apply_import(employee_upload(files), repeat.signature, table="employees").applied)
        changed = exports(employees=[{"branch_id": 71}])
        preview = preview_import(employee_upload(changed), table="employees")
        self.assertFalse(preview.issues)
        self.assertIn("Employee ID 91", preview.assignment_warnings[0].message)
        self.assertEqual(Employee.objects.get(pk=91).branch_id, 72)
        applied = apply_import(employee_upload(changed), preview.signature, table="employees")
        self.assertTrue(applied.applied)
        self.assertEqual(applied.assignment_warnings, preview.assignment_warnings)
        self.assertEqual(Employee.objects.get(pk=91).branch_id, 71)
        self.assertEqual(list(DeviceEnrollment.objects.values_list("pk", "device_id", "user_id", "uid")), before)
        self.assertFalse(DeviceEnrollment.objects.filter(employee_id=92).exists())

    def test_apply_rejects_changed_preview_inputs_and_database(self):
        files = exports()
        plan = preview_import(uploads(files))
        altered = exports(employees=[{"first_name": "Changed"}])
        self.assertFalse(apply_import(uploads(altered), plan.signature).applied)
        self.import_files(files)
        plan = preview_import(uploads(files))
        Employee.objects.filter(pk=91).update(position="Local")
        self.assertFalse(apply_import(uploads(files), plan.signature).applied)

    def test_header_error_reference_and_invalid_choices_have_locations(self):
        files = exports(employees=[{"employment_status": "Secret sample value"}],
                        departments=[{"parent_department": 999}])
        files["branches"] = files["branches"].replace(b"created_at", b"code", 1).replace(
            b"school_region", b"bad_header", 1,
        )
        plan = preview_import(uploads(files))
        self.assertTrue(any(i.column == "code" and "Duplicate" in i.message for i in plan.issues))
        self.assertTrue(any(i.column == "created_at" and "Missing" in i.message for i in plan.issues))
        self.assertTrue(any("Unexpected" in i.message for i in plan.issues))
        self.assertTrue(any(i.column == "employment_status" and i.row == 2 for i in plan.issues))
        self.assertTrue(any(i.column == "parent_department" and "missing" in i.message for i in plan.issues))
        self.assertNotIn("Secret sample value", str(plan.issues))
        self.assertFalse(Employee.objects.exists())

    def test_rollback_after_a_later_table_fails(self):
        files = exports()
        preview = preview_import(uploads(files))
        with patch.object(Employee.objects, "bulk_create", side_effect=IntegrityError):
            with self.assertRaises(IntegrityError):
                apply_import(uploads(files), preview.signature)
        for model in (*TABLES.values(), CMSImportBaseline):
            self.assertFalse(model.objects.exists())

    def test_populated_unique_values_and_email_swaps(self):
        duplicate = preview_import(uploads(exports(employees=[{}, {"email": "EXAMPLE91@example.invalid"}])))
        self.assertEqual(duplicate.summary["employees"]["conflicting"], 2)
        self.import_files(exports(employees=[{}, {"email": "example92@example.invalid"}]))
        self.import_files(exports(employees=[{"email": "example92@example.invalid"},
                                             {"email": "example91@example.invalid"}]))
        self.assertEqual(Employee.objects.get(pk=91).email, "example92@example.invalid")
        self.assertEqual(Employee.objects.get(pk=92).email, "example91@example.invalid")


class ManagementPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(username="admin")
        cls.reader = get_user_model().objects.create_user(username="reader")
        cls.reader.user_permissions.add(Permission.objects.get(codename="view_employee"))
        cls.device = Device.objects.create(name="Synthetic terminal", ip="192.0.2.10", password="0")

    def test_permissions_apply_to_get_and_post(self):
        self.assertEqual(self.client.get(reverse("employees")).status_code, 302)
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(reverse("employees")).status_code, 200)
        for route in ("branches", "departments", "add_employee", "cms_import"):
            self.assertEqual(self.client.get(reverse(route)).status_code, 403)
            self.assertEqual(self.client.post(reverse(route)).status_code, 403)
        employee = Employee.objects.create(first_name="Sample", last_name="Person")
        self.assertEqual(self.client.post(reverse("add_enrollment", args=[employee.pk])).status_code, 403)
        self.assertNotContains(self.client.get(reverse("employee_details", args=[employee.pk])),
                               "Assigned devices")

    def test_task_navigation_uses_existing_routes_and_role_permissions(self):
        self.client.force_login(self.admin)
        workspace = self.client.get("/")
        self.assertContains(workspace, reverse("delete_device", args=[self.device.pk]))
        self.assertNotContains(workspace, reverse("cms_import"))
        admin = self.client.get(reverse("admin:index"))
        for route in ("auth_user", "auth_group", "attendance_apiuser", "attendance_localip",
                      "attendance_device", "attendance_autofetchschedule", "attendance_autofetchlog",
                      "attendance_autofetchdevicelog", "attendance_autofetchdevicestatus"):
            self.assertContains(admin, reverse(f"admin:{route}_changelist"))
        self.assertContains(admin, reverse("cms_import"))
        self.reader.user_permissions.add(Permission.objects.get(codename="import_cms"))
        self.client.force_login(self.reader)
        workspace = self.client.get("/")
        self.assertContains(workspace, reverse("cms_import"))
        self.assertNotContains(workspace, reverse("admin:index"))
        self.assertEqual(self.client.get(reverse("cms_import")).status_code, 200)

    def test_delete_confirmation_uses_post_permissions_and_csrf(self):
        employee = Employee.objects.create(first_name="Delete fixture")
        url = reverse("delete_employee", args=[employee.pk])
        self.client.force_login(self.reader)
        self.assertNotContains(self.client.get(reverse("employees")), "Delete employee")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url).status_code, 403)
        secure_client = Client(enforce_csrf_checks=True)
        secure_client.force_login(self.admin)
        self.assertContains(secure_client.get(url), "Delete fixture")
        self.assertTrue(Employee.objects.filter(pk=employee.pk).exists())
        self.assertEqual(secure_client.post(url).status_code, 403)
        secure_client.post(url, {"csrfmiddlewaretoken": secure_client.cookies["csrftoken"].value})
        self.assertFalse(Employee.objects.filter(pk=employee.pk).exists())

    def test_deletion_resolves_dependencies_without_confirmation_page(self):
        branch = Branch.objects.create(branch_name="Protected branch", type="school")
        department = Department.objects.create(department_name="Protected department", branch=branch)
        employee = Employee.objects.create(first_name="Protected employee", branch=branch, department=department)
        assignment = DeviceEnrollment.objects.create(employee=employee, device=self.device, user_id="345")
        self.client.force_login(self.admin)
        assignment_url = reverse("remove_enrollment", args=[employee.pk, assignment.pk])
        self.assertContains(self.client.get(assignment_url), "Protected employee")
        capture = FingerprintCapture.objects.create(enrollment=assignment, operator=self.admin, pin="345")
        self.assertRedirects(self.client.post(assignment_url), reverse("employee_details", args=[employee.pk]))
        self.assertFalse(FingerprintCapture.objects.filter(pk=capture.pk).exists())
        self.assertTrue(Employee.objects.filter(pk=employee.pk).exists())
        child = Department.objects.create(department_name="Child", branch=branch, parent_department=department)
        self.assertEqual(self.client.post(reverse("delete_department", args=[department.pk])).status_code, 302)
        child.refresh_from_db()
        employee.refresh_from_db()
        self.assertIsNone(child.parent_department_id)
        self.assertIsNone(employee.department_id)
        self.assertEqual(self.client.post(reverse("delete_branch", args=[branch.pk])).status_code, 302)
        employee.refresh_from_db()
        child.refresh_from_db()
        self.assertIsNone(employee.branch_id)
        self.assertIsNone(child.branch_id)
        self.assertEqual(self.client.get(reverse("admin:attendance_device_delete", args=[self.device.pk])).json()["label"],
                         self.device.name)

    def test_remove_assignment_keeps_employee_and_device(self):
        employee = Employee.objects.create(first_name="Kept employee")
        assignment = DeviceEnrollment.objects.create(employee=employee, device=self.device, user_id="346")
        self.client.force_login(self.admin)
        url = reverse("remove_enrollment", args=[employee.pk, assignment.pk])
        self.assertRedirects(self.client.post(url), reverse("employee_details", args=[employee.pk]))
        self.assertFalse(DeviceEnrollment.objects.filter(pk=assignment.pk).exists())
        self.assertTrue(Employee.objects.filter(pk=employee.pk).exists())
        self.assertTrue(Device.objects.filter(pk=self.device.pk).exists())

    def test_department_and_two_minimal_employees(self):
        self.client.force_login(self.admin)
        branch = self.client.post(reverse("add_branch"), {
            "branch_name": "Sample branch", "type": "school", "branch_type": "central", "language": "dr",
        })
        self.assertRedirects(branch, reverse("branches"))
        parent = self.client.post(reverse("add_department"), {
            "department_name": "Testing", "branch": Branch.objects.get().pk,
        })
        department = Department.objects.get()
        selected_url = f'{reverse("departments")}?department={department.pk}'
        self.assertRedirects(parent, selected_url)
        child = self.client.post(reverse("add_child_department", args=[department.pk]), {
            "department_name": "Testing child", "parent_department": department.pk,
            "branch": department.branch_id,
        })
        self.assertRedirects(child, selected_url)
        self.assertContains(self.client.get(reverse("departments")), "Testing child")
        incomplete = self.client.post(reverse("add_employee"), {"name": "Missing Branch"})
        self.assertFormError(incomplete.context["form"], "branch", "This field is required.")
        self.assertFormError(incomplete.context["form"], "department", "This field is required.")
        for name in ("First", "Second"):
            response = self.client.post(reverse("add_employee"), {
                "name": f"{name} Example", "user_id": f"00{name}",
                "role": "user", "verification_mode": "fingerprint",
                "branch": department.branch_id, "department": department.pk,
            })
            employee = Employee.objects.get(first_name=name)
            self.assertRedirects(response, reverse("employee_details", args=[employee.pk]))
            self.assertIsNone(employee.email)
            self.assertIsNotNone(employee.created_at)

    def test_employee_filter_pagination_and_metadata_edit(self):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school", branch_name="Test")
        department = Department.objects.create(department_name="Engineering", branch=branch)
        created = datetime(2025, 1, 1, tzinfo=timezone.utc)
        employee = Employee.objects.create(first_name="Deniz", last_name="Example", branch=branch,
                                           department=department, created_at=created, phone_number="",
                                           staff="  CMS spacing  ", cover_letter="First\nSecond")
        Employee.objects.bulk_create([
            Employee(first_name="Deniz", last_name=f"Name {i}", branch=branch, department=department)
            for i in range(26)
        ])
        Employee.objects.create(first_name="Deniz", last_name="Other branch")
        page = self.client.get(reverse("employees"), {"q": "Deniz", "branch": branch.pk,
                                                       "department": department.pk, "page": 2})
        self.assertEqual(len(page.context["page"].object_list), 2)
        self.assertContains(page, "Page 2 of 2")
        url = reverse("edit_employee", args=[employee.pk])
        self.assertContains(self.client.get(url), "Qualifications")
        response = self.client.post(url, {"name": "Deniz Edited",
                                          "user_id": "0091", "role": "user", "verification_mode": "fingerprint",
                                          "branch": branch.pk, "department": department.pk, "staff": "  CMS spacing  ",
                                          "cover_letter": "First\r\nSecond",
                                          "created_at": "2000-01-01", "employee_id": 456})
        self.assertRedirects(response, reverse("employee_details", args=[employee.pk]))
        employee.refresh_from_db()
        self.assertEqual((employee.created_at, employee.phone_number, employee.last_name), (created, "", "Edited"))
        self.assertEqual(employee.staff, "  CMS spacing  ")
        self.assertEqual(employee.cover_letter, "First\nSecond")

    def test_tree_add_subdepartment_then_create_one_word_fingerprint_employee(self):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school", branch_name="Test branch")
        parent = Department.objects.create(department_name="Teaching", branch=branch)
        Department.objects.create(department_name="Imported shared department")
        tree = reverse("departments")
        branch_page = self.client.get(tree, {"branch": branch.pk})
        self.assertContains(branch_page, reverse("add_branch_department", args=[branch.pk]))
        parent_page = self.client.get(tree, {"department": parent.pk})
        child_url = reverse("add_child_department", args=[parent.pk])
        self.assertContains(parent_page, child_url)
        self.assertContains(parent_page, "Add Subdepartment")
        self.assertContains(parent_page, "Imported shared department")
        result = self.client.post(child_url, {"department_name": "Languages"})
        self.assertRedirects(result, f"{tree}?department={parent.pk}")
        child = Department.objects.get(department_name="Languages")
        self.assertEqual((child.parent_department_id, child.branch_id), (parent.pk, branch.pk))
        selected = self.client.get(tree, {"department": child.pk})
        self.assertContains(selected, f'<a href="?department={child.pk}" aria-current="true">Languages</a>', html=True)
        self.assertTrue(selected.context["groups"][0]["nodes"][0]["open"])
        add_employee = reverse("add_department_employee", args=[child.pk])
        page = self.client.get(add_employee)
        self.assertContains(page, "Teaching / Languages")
        self.assertContains(page, "Save and enroll fingerprint")
        self.assertNotContains(page, 'name="first_name"')
        self.assertNotContains(page, 'name="last_name"')
        self.assertEqual([label for _, label in page.context["form"].fields["role"].choices],
                         ["User", "Supervisor"])
        data = {"name": "Ayla", "user_id": "0012", "role": "user", "verification_mode": "fingerprint"}
        invalid = self.client.post(add_employee, {**data, "department": parent.pk})
        self.assertContains(invalid, "must match the tree location")
        self.assertFalse(Employee.objects.exists())
        self.assertRedirects(self.client.post(add_employee, data), f"{tree}?department={child.pk}")
        employee = Employee.objects.get()
        self.assertEqual((employee.first_name, employee.last_name, employee.branch_id, employee.department_id),
                         ("Ayla", "", branch.pk, child.pk))
        self.assertNotEqual(str(employee.pk), employee.terminal_profile.user_id)
        self.assertFalse(employee.enrollments.exists())
        details = self.client.get(reverse("employee_details", args=[employee.pk]))
        for text in ("Ayla", "Test branch", "Teaching / Languages", "0012", "User", "Pending enrollment"):
            self.assertContains(details, text)
        self.client.force_login(self.reader)
        self.assertEqual(self.client.post(add_employee, data).status_code, 403)

    def test_terminal_modes_validate_and_preserve_masked_password(self):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school")
        department = Department.objects.create(department_name="Operations", branch=branch)
        url = reverse("add_department_employee", args=[department.pk])
        data = {"name": "Mode Test", "user_id": "0020", "role": "user"}
        for mode, field, error in (
            ("card", "card_number", "Enter a card number for card verification."),
            ("password", "password", "Enter a password for password verification."),
        ):
            result = self.client.post(url, {**data, "verification_mode": mode})
            self.assertFormError(result.context["form"], field, error)
        self.assertFalse(Employee.objects.exists())
        self.assertEqual(self.client.post(url, {**data, "verification_mode": "card", "card_number": "000052"}).status_code, 302)
        self.assertEqual(TerminalProfile.objects.get(user_id="0020").card_number, "000052")
        secret = "Example-terminal-pass"
        self.assertEqual(self.client.post(url, {
            **data, "user_id": "0021", "verification_mode": "password", "password": secret,
        }).status_code, 302)
        profile = TerminalProfile.objects.get(user_id="0021")
        self.assertTrue(check_password(secret, profile.password_hash))
        employee = profile.employee
        edit = reverse("edit_employee", args=[employee.pk])
        self.assertNotContains(self.client.get(edit), secret)
        self.assertContains(self.client.get(edit), 'type="password"')
        self.assertEqual(self.client.post(edit, {
            **data, "user_id": "0021", "verification_mode": "password", "password": "",
            "branch": branch.pk, "department": department.pk,
        }).status_code, 302)
        self.assertEqual(TerminalProfile.objects.get(pk=profile.pk).password_hash, profile.password_hash)
        error = self.client.post(edit, {**data, "name": "", "password": secret})
        self.assertNotContains(error, secret)
        self.assertNotContains(self.client.get(reverse("employee_details", args=[employee.pk])), secret)

    def test_ordinary_edit_preserves_imported_name_components_and_cms_columns(self):
        self.client.force_login(self.admin)
        fixture = exports(employees=[{"first_name": "Ada Nur", "last_name": "Test Yılmaz", "staff": "Legacy"}])
        preview = preview_import(uploads(fixture))
        self.assertTrue(apply_import(uploads(fixture), preview.signature).applied)
        employee = Employee.objects.get(pk=91)
        # Send the existing CMS values as the browser does when saving a collapsed section.
        edit = reverse("edit_employee", args=[employee.pk])
        form = self.client.get(edit).context["form"]
        data = {name: form[name].value() if form[name].value() is not None else ""
                for name in form.fields if name not in {"remove_devices", "add_devices", "keep_outside_devices"}}
        data["position"] = "New position"
        data["user_id"] = "0091"
        self.assertRedirects(self.client.post(edit, data), reverse("employee_details", args=[employee.pk]))
        employee.refresh_from_db()
        self.assertEqual((employee.first_name, employee.last_name, employee.staff,
                          employee.national_id, employee.position, employee.branch_id, employee.department_id),
                         ("Ada Nur", "Test Yılmaz", "Legacy", "0012", "New position", 72, 81))

    def test_manual_department_cycle_is_rejected(self):
        self.client.force_login(self.admin)
        parent = Department.objects.create(department_name="Parent")
        child = Department.objects.create(department_name="Child", parent_department=parent)
        for target in (parent, child):
            response = self.client.post(reverse("edit_department", args=[parent.pk]), {
                "department_name": "Parent", "parent_department": target.pk,
            })
            self.assertContains(response, "hierarchy cycle")
            parent.refresh_from_db()
            self.assertIsNone(parent.parent_department_id)

    def test_device_admin_assigns_existing_device_to_branch(self):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school", branch_name="Branch admin test")
        device = self.device
        self.assertContains(self.client.get("/"), "Branch not assigned")
        url = reverse("admin:attendance_device_change", args=[device.pk])
        self.assertContains(self.client.get(url), 'name="branch"')
        result = self.client.post(url, {
            "name": device.name, "ip": device.ip, "password": device.password, "branch": branch.pk, "_save": "1",
        })
        self.assertEqual(result.status_code, 302, result.context)
        device.refresh_from_db()
        self.assertEqual(device.branch_id, branch.pk)
        self.assertContains(self.client.get("/"), branch.branch_name)

    def test_employee_assignment_flow_and_filters(self):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school", branch_name="Branch One")
        other_branch = Branch.objects.create(type="school", branch_name="Branch Two")
        shared = Department.objects.create(department_name="Shared Support")
        wrong = Department.objects.create(department_name="Other department", branch=other_branch)
        first = Device.objects.create(name="First terminal", ip="192.0.2.20", password="0", branch=branch)
        second = Device.objects.create(name="Second terminal", ip="192.0.2.21", password="0", branch=branch)
        wrong_device = Device.objects.create(name="Other terminal", ip="192.0.2.22", password="0",
                                             branch=other_branch)
        url = reverse("add_employee")
        page = self.client.get(url)
        self.assertContains(page, "Shared Support (Shared)")
        self.assertContains(page, f'data-choice-branch="{branch.pk}"')
        data = {"name": "Synthetic Assignment", "branch": branch.pk, "department": shared.pk,
                "user_id": "0008", "role": "user", "verification_mode": "fingerprint"}
        mismatch = self.client.post(url, {**data, "department": wrong.pk})
        self.assertFormError(mismatch.context["form"], "department",
                             "Choose a department from the selected branch or a shared department.")
        mismatch = self.client.post(url, {**data, "add_devices": [wrong_device.pk]})
        self.assertFormError(mismatch.context["form"], "add_devices", "Choose devices from the selected branch.")
        self.assertFalse(Employee.objects.exists())
        result = self.client.post(url, {**data, "add_devices": [first.pk, second.pk]})
        employee = Employee.objects.get()
        self.assertRedirects(result, reverse("employee_details", args=[employee.pk]))
        self.assertCountEqual(employee.enrollments.values_list("device_id", "user_id"),
                              [(first.pk, "0008"), (second.pk, "0008")])
        assignment = employee.enrollments.get(device=first)
        pin_url = reverse("edit_enrollment", args=[employee.pk, assignment.pk])
        self.assertRedirects(self.client.post(pin_url, {"user_id": "0012", "uid": 5}),
                             reverse("employee_details", args=[employee.pk]))
        detail = self.client.get(reverse("employee_details", args=[employee.pk]))
        self.assertContains(detail, "0012")
        self.assertContains(detail, "Second terminal (Branch One)")
        self.assertContains(detail, "Terminal enrollment status is unverified.")
        other = Employee.objects.create(first_name="Other", last_name="Employee", branch=branch, department=shared)
        DeviceEnrollment.objects.create(employee=other, device=second)
        employees = self.client.get(reverse("employees"), {
            "branch": branch.pk, "department": shared.pk, "device": first.pk,
        })
        # The other employee has a branch-only membership on the first device.
        self.assertCountEqual(employees.context["page"].object_list, [employee, other])
        self.assertFalse(other.enrollments.filter(device=first).exists())
        self.assertContains(employees, "Second terminal (Branch One)")
        roster = self.client.get(reverse("device_employees", args=[second.pk]))
        self.assertContains(roster, "Synthetic Assignment")
        self.assertContains(roster, "Other Employee")

    def test_employee_branch_change_keeps_or_removes_assignments_explicitly(self):
        self.client.force_login(self.admin)
        old = Branch.objects.create(type="school", branch_name="Old Branch")
        new = Branch.objects.create(type="school", branch_name="New Branch")
        department = Department.objects.create(department_name="Shared")
        old_device = self.device
        old_device.branch = old
        old_device.save()
        new_device = Device.objects.create(name="New terminal", ip="192.0.2.52", password="0", branch=new)
        employee = Employee.objects.create(first_name="Synthetic", last_name="Move", branch=old,
                                           department=department)
        assignment = employee.enrollments.create(device=old_device, user_id="0012", uid=9)
        url = reverse("edit_employee", args=[employee.pk])
        data = {"name": "Synthetic Move", "department": department.pk,
                "user_id": "0012", "role": "user", "verification_mode": "fingerprint"}
        detail_url = reverse("employee_details", args=[employee.pk])
        self.assertRedirects(self.client.post(url, {**data, "branch": old.pk, "position": "New position"}), detail_url)
        assignment.refresh_from_db()
        self.assertEqual((assignment.user_id, assignment.uid), ("0012", 9))
        blocked = self.client.post(url, {**data, "branch": new.pk, "add_devices": [new_device.pk]})
        self.assertFormError(blocked.context["form"], "keep_outside_devices",
                             "Choose whether to keep or remove these assignments.")
        self.assertContains(blocked, "Branch mismatch")
        self.assertEqual(employee.enrollments.count(), 1)
        result = self.client.post(url, {
            **data, "branch": new.pk, "keep_outside_devices": "on", "add_devices": [new_device.pk],
        })
        self.assertRedirects(result, detail_url)
        self.assertContains(self.client.get(detail_url), "Branch mismatch")
        self.assertEqual(employee.enrollments.get(pk=assignment.pk).user_id, "0012")
        result = self.client.post(url, {**data, "branch": new.pk, "remove_devices": [old_device.pk],
                                        "confirm_remove_devices": "on"})
        self.assertRedirects(result, detail_url)
        self.assertEqual(list(employee.enrollments.values_list("device_id", flat=True)), [new_device.pk])

    def test_staff_without_assignment_permissions_cannot_modify_assignments(self):
        self.reader.user_permissions.add(Permission.objects.get(codename="change_employee"))
        self.client.force_login(self.reader)
        branch = Branch.objects.create(type="school")
        device = self.device
        device.branch = branch
        device.save()
        employee = Employee.objects.create(first_name="Synthetic", last_name="Restricted", branch=branch)
        assignment = employee.enrollments.create(device=device, user_id="0012")
        self.assertEqual(self.client.get(reverse("device_employees", args=[device.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("edit_enrollment", args=[employee.pk, assignment.pk]),
                                          {"user_id": "444"}).status_code, 403)
        url = reverse("edit_employee", args=[employee.pk])
        self.assertRedirects(self.client.post(url, {"name": "Modified Restricted",
                                                   "user_id": "0012", "role": "user", "verification_mode": "fingerprint",
                                                   "branch": branch.pk, "remove_devices": [device.pk]}),
                             reverse("employee_details", args=[employee.pk]))
        assignment.refresh_from_db()
        self.assertEqual(assignment.user_id, "0012")

    def test_link_terminal_stores_pin_verbatim_and_enforces_device_uniqueness(self):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school")
        self.device.branch = branch
        self.device.save(update_fields=["branch"])
        employee = Employee.objects.create(first_name="Test", last_name="One", branch=branch)
        other = Employee.objects.create(first_name="Test", last_name="Two", branch=branch)
        device2 = Device.objects.create(name="Second", ip="192.0.2.11", password="0", branch=branch)
        for device in (self.device, device2):
            response = self.client.post(reverse("add_enrollment", args=[employee.pk]), {
                "device": device.pk, "user_id": "0012", "uid": 7,
            })
            self.assertRedirects(response, reverse("employee_details", args=[employee.pk]))
        self.assertEqual(list(DeviceEnrollment.objects.values_list("user_id", flat=True)), ["0012", "0012"])
        for pin, uid in (("0012", 8), ("0013", 7)):
            response = self.client.post(reverse("add_enrollment", args=[other.pk]),
                                        {"device": self.device.pk, "user_id": pin, "uid": uid})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(other.enrollments.exists())

    @patch("attendance.views.ZK", side_effect=AssertionError("Linking must not open a terminal connection"))
    def test_link_terminal_offline_device_and_existing_assignment_edit_path(self, zk):
        self.client.force_login(self.admin)
        branch = Branch.objects.create(type="school", branch_name="Link branch")
        other_branch = Branch.objects.create(type="school", branch_name="Other branch")
        employee = Employee.objects.create(first_name="Synthetic", last_name="Employee", branch=branch)
        self.device.branch = branch
        self.device.save(update_fields=["branch"])
        other_device = Device.objects.create(name="Other branch device", ip="192.0.2.27", password="0",
                                             branch=other_branch)
        url = reverse("add_enrollment", args=[employee.pk])
        detail_url = reverse("employee_details", args=[employee.pk])
        page = self.client.get(url)
        self.assertContains(page, f'<option value="{self.device.pk}">{self.device.assignment_label}</option>', html=True)
        self.assertNotContains(page, other_device.name)
        rejected = self.client.post(url, {"device": other_device.pk, "user_id": "0090"})
        self.assertContains(rejected, "Select an unlinked device at the employee’s branch.")
        self.assertFalse(employee.enrollments.exists())

        self.assertRedirects(self.client.post(url, {"device": self.device.pk, "user_id": "0012"}), detail_url)
        assignment = employee.enrollments.get()
        self.assertEqual((assignment.device_id, assignment.user_id, assignment.uid), (self.device.pk, "0012", None))
        self.assertFalse(assignment.fingerprints.exists())
        self.assertContains(self.client.get(detail_url), "0012")

        edit_url = reverse("edit_enrollment", args=[employee.pk, assignment.pk])
        for page in (self.client.get(url), self.client.post(url, {"device": self.device.pk, "user_id": "9999"})):
            self.assertContains(page, "All eligible devices are already linked.")
            self.assertContains(page, "0012")
            self.assertContains(page, f'<a class="btn btn-sm row-edit" href="{edit_url}">Edit PIN</a>', html=True)
        self.assertEqual(employee.enrollments.count(), 1)
        self.assertRedirects(self.client.post(edit_url, {"device": other_device.pk, "user_id": "0013"}), detail_url)
        assignment.refresh_from_db()
        self.assertEqual((assignment.device_id, assignment.user_id), (self.device.pk, "0013"))
        zk.assert_not_called()

    def test_link_terminal_explains_missing_branch_and_missing_devices(self):
        self.client.force_login(self.admin)
        employee = Employee.objects.create(first_name="Synthetic", last_name="Employee")
        url = reverse("add_enrollment", args=[employee.pk])
        self.assertContains(self.client.get(url), "This employee has no branch.")
        self.assertContains(self.client.get(url), "Assign a branch in Edit Employee")
        employee.branch = Branch.objects.create(type="school", branch_name="Branch without devices")
        employee.save(update_fields=["branch"])
        self.assertContains(self.client.get(url), "No device is configured for this branch.")
        self.assertContains(self.client.get(url), "assign a terminal to Branch without devices")

    def test_populated_email_unique_in_database_and_blank_emails_repeat(self):
        for index, email in enumerate((None, "", None, "", "example@example.invalid")):
            Employee.objects.create(first_name=f"Test {index}", last_name="Person", email=email)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Employee.objects.create(first_name="Test", last_name="Duplicate", email="EXAMPLE@example.invalid")

    def test_import_preview_and_apply_require_same_files(self):
        self.client.force_login(self.admin)
        url = reverse("cms_import")
        self.assertContains(self.client.get(url), "Preview import")
        files = exports()
        response = self.client.post(url, {**uploads(files), "action": "preview"}, HTTP_X_CMS_PREVIEW="1")
        self.assertContains(response, "Apply import")
        self.assertFalse(Employee.objects.exists())
        token = response.context["preview_token"]
        changed = exports(employees=[{"first_name": "Different"}])
        response = self.client.post(url, {**uploads(changed), "action": "apply", "preview_token": token})
        self.assertContains(response, "Preview the import again")
        self.assertFalse(Employee.objects.exists())
        response = self.client.post(url, {**uploads(files), "action": "apply", "preview_token": token})
        self.assertContains(response, "Import applied")
        self.assertEqual(Employee.objects.count(), 2)

    def test_scoped_import_links_preview_apply_and_repeat(self):
        self.reader.user_permissions.add(*Permission.objects.filter(
            codename__in=["view_branch", "view_department", "import_cms"],
        ))
        self.client.force_login(self.reader)
        # Department heads can be assigned after importing employees.
        files = exports(departments=[{"department_head": NULL_MARKER,
                                      "alternative_department_head": NULL_MARKER}])
        for table, model in TABLES.items():
            with self.subTest(table=table):
                list_url = reverse(table)
                url = reverse("table_csv_import", args=[table])
                self.assertContains(self.client.get(list_url),
                                    f'<a class="btn btn-secondary" href="{url}">Import CSV</a>', html=True)
                form_page = self.client.get(url)
                self.assertContains(form_page, f"Import {table.title()}")
                self.assertContains(form_page, '<input type="file"', count=1)
                self.assertNotContains(form_page, "This field is required.")
                self.assertEqual(list(form_page.context["form"].fields), [table, "preview_token"])
                upload = {table: files[table]}
                for action, before_count in (("new", 0), ("unchanged", 2)):
                    preview = self.client.post(url, {**uploads(upload), "action": "preview"},
                                               HTTP_X_CMS_PREVIEW="1")
                    self.assertContains(preview, f'<th scope="row">{table.title()}</th>', html=True)
                    plan = preview.context["plan"]
                    self.assertEqual(list(plan.summary), [table])
                    self.assertEqual(plan.summary[table][action], 2)
                    self.assertEqual(model.objects.count(), before_count)
                    result = self.client.post(url, {
                        **uploads(upload), "action": "apply", "preview_token": preview.context["preview_token"],
                    })
                    self.assertContains(result, "Import applied")
                    self.assertContains(result, f'<a class="btn btn-secondary" href="{list_url}">'
                                                f'Back to {table.title()}</a>', html=True)
                    self.assertEqual(model.objects.count(), 2)
        self.assertEqual(Department.objects.get(pk=81).parent_department_id, 82)
        employee = Employee.objects.get(pk=91)
        self.assertEqual((employee.branch_id, employee.department_id, employee.manager_id), (72, 81, 92))

    def test_scoped_import_rejects_wrong_csv_and_invalid_route(self):
        self.client.force_login(self.admin)
        files = exports()
        for table, wrong_table in (("branches", "employees"), ("departments", "branches"),
                                   ("employees", "departments")):
            with self.subTest(table=table):
                url = reverse("table_csv_import", args=[table])
                for action in ("preview", "apply"):
                    response = self.client.post(url, {**uploads({table: files[wrong_table]}), "action": action})
                    self.assertContains(response, f"This is a {wrong_table} CSV. Select a {table} CSV.")
                    self.assertNotContains(response, 'name="preview_token"')
        self.assertEqual(self.client.get(reverse("table_csv_import", args=["devices"])).status_code, 404)
        self.assertFalse(any(model.objects.exists() for model in (*TABLES.values(), CMSImportBaseline)))

    def test_scoped_import_actions_require_permission(self):
        self.reader.user_permissions.add(*Permission.objects.filter(
            codename__in=["view_branch", "view_department"],
        ))
        self.client.force_login(self.reader)
        files = exports()
        for table in TABLES:
            with self.subTest(table=table):
                url = reverse("table_csv_import", args=[table])
                self.assertNotContains(self.client.get(reverse(table)), "Import CSV")
                self.assertEqual(self.client.get(url).status_code, 403)
                for action in ("preview", "apply"):
                    response = self.client.post(url, {
                        **uploads({table: files[table]}), "action": action, "preview_token": "ignored",
                    })
                    self.assertEqual(response.status_code, 403)
        self.assertFalse(any(model.objects.exists() for model in (*TABLES.values(), CMSImportBaseline)))

    def test_scoped_import_reports_missing_references_and_checks_preview_scope_and_file(self):
        self.client.force_login(self.admin)
        files = exports()
        employee_url = reverse("table_csv_import", args=["employees"])
        response = self.client.post(employee_url, {**uploads({"employees": files["employees"]}), "action": "preview"})
        self.assertContains(response, "Referenced department ID 81 is missing.")
        self.assertContains(response, "Referenced branch ID 72 is missing.")
        self.assertTrue(any(issue.row == 2 and issue.column == "department_id"
                            for issue in response.context["plan"].issues))
        self.assertFalse(Employee.objects.exists())

        branch_url = reverse("table_csv_import", args=["branches"])
        preview = self.client.post(branch_url, {**uploads({"branches": files["branches"]}), "action": "preview"})
        token = preview.context["preview_token"]
        changed = exports(branches=[{"branch_name": "Changed"}])
        for url, data in ((branch_url, {"branches": changed["branches"]}), (reverse("cms_import"), files)):
            response = self.client.post(url, {**uploads(data), "action": "apply", "preview_token": token})
            self.assertContains(response, "Preview the import again.")
        self.assertFalse(Branch.objects.exists())

    @patch("attendance.views.ZK")
    def test_existing_connection_check_and_attendance_fetch(self, zk):
        terminal = zk.return_value.connect.return_value
        terminal.get_attendance.return_value = [
            Mock(user_id="0012", timestamp=datetime(2020, 1, 1, 8, 30), punch=1),
        ]
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/"), self.device.name)
        self.assertTrue(self.client.post(reverse("check_connection"), {"device": self.device.pk}).json()["success"])
        result = self.client.post(reverse("fetch_attendance"), {
            "device": self.device.pk, "start_date": "2020-01-01", "end_date": "2020-01-01",
        }).json()
        self.assertEqual(result["attendance_logs"], [
            {"user_id": "0012", "timestamp": "2020-01-01 08:30:00", "punch": 1},
        ])
        terminal.disable_device.assert_called_once()
        terminal.enable_device.assert_called_once()
        self.assertEqual(terminal.disconnect.call_count, 2)

    def test_existing_scheduled_fetch_and_dashboard_retry_use_same_cms_payload(self):
        APIUser.objects.create(username="synthetic", password="synthetic")
        self.device.branch = Branch.objects.create(type="school", branch_name="Local branch label")
        self.device.save(update_fields=["branch"])
        today = datetime(2025, 2, 3, 10, tzinfo=timezone.utc)
        command = "attendance.management.commands.auto_fetch_attendance"
        with (
            patch(f"{command}.timezone.now", return_value=today),
            patch(f"{command}._connect_to_device") as connect,
            patch(f"{command}.Command._get_cms_token", return_value="test-token"),
            patch(f"{command}.Command._send_logs_to_cms") as send,
        ):
            terminal = connect.return_value
            terminal.get_attendance.return_value = [
                Mock(user_id="0012", timestamp=datetime(2025, 2, 3, 8, 30), punch=1),
            ]
            call_command("auto_fetch_attendance", stdout=io.StringIO())
            self.client.force_login(self.admin)
            response = self.client.post(reverse("retry_connect_fetch", args=[self.device.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["success"])
            self.assertEqual(send.call_count, 2)
            for call in send.call_args_list:
                self.assertEqual(call.args[:2], ("test-token", [
                    {"user_id": "0012", "timestamp": "2025-02-03 08:30:00", "punch": 1},
                ]))
                self.assertEqual(call.args[-1], self.device.name)
            self.assertEqual(terminal.disconnect.call_count, 2)
        self.assertEqual(AutoFetchDeviceStatus.objects.get(device=self.device).records_fetched_count, 1)


class DeviceBranchMigrationTests(TransactionTestCase):
    def test_migration_preserves_device_link_pin_and_fetch_history(self):
        previous = ("attendance", "0009_cms_personnel")
        executor = MigrationExecutor(connection)
        executor.migrate([previous])
        old = executor.loader.project_state([previous]).apps
        try:
            device = old.get_model("attendance", "Device").objects.create(
                name="Existing terminal", ip="192.0.2.24", password="0",
            )
            employee = old.get_model("attendance", "Employee").objects.create(first_name="Old", last_name="Record")
            old.get_model("attendance", "DeviceEnrollment").objects.create(
                device=device, employee=employee, user_id="0012", uid=2,
            )
            history = old.get_model("attendance", "AutoFetchDeviceStatus").objects.create(
                device=device, device_name_snapshot=device.name, device_ip_snapshot=device.ip,
                records_fetched_count=4,
            )
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
        updated = Device.objects.get(pk=device.pk)
        self.assertIsNone(updated.branch_id)
        self.assertEqual(updated.ip, device.ip)
        self.assertEqual(updated.enrollments.get().user_id, "0012")
        self.assertEqual(AutoFetchDeviceStatus.objects.get(pk=history.pk).records_fetched_count, 4)

    def test_remote_enrollment_migration_enables_existing_devices_and_keeps_templates(self):
        previous = ("attendance", "0013_device_finger_slot_map")
        executor = MigrationExecutor(connection)
        executor.migrate([previous])
        old = executor.loader.project_state([previous]).apps
        slots = {"right_index": 6}
        ciphertext = b"existing encrypted template fixture"
        try:
            devices = old.get_model("attendance", "Device").objects
            device = devices.create(name="Existing terminal", ip="192.0.2.24", password="0", finger_slot_map=slots)
            second = devices.create(name="Second terminal", ip="192.0.2.25", password="0")
            employee = old.get_model("attendance", "Employee").objects.create(first_name="Existing employee")
            assignment = old.get_model("attendance", "DeviceEnrollment").objects.create(
                device=device, employee=employee, user_id="0012", uid=2,
            )
            template = old.get_model("attendance", "FingerprintTemplate").objects.create(
                enrollment=assignment, finger="right_index", slot=6, captured_at=datetime.now(timezone.utc),
                ciphertext=ciphertext,
            )
            capture = old.get_model("attendance", "FingerprintCapture").objects.create(
                enrollment=assignment, operator_id=get_user_model().objects.create_user(username="migration-operator").pk,
                pin="0012", finger="right_index", slot=6, state="saved",
            )
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())

        self.assertEqual(dict(Device.objects.values_list("pk", "remote_enrollment_enabled")),
                         {device.pk: True, second.pk: True})
        self.assertEqual(Device.objects.get(pk=device.pk).finger_slot_map, slots)
        self.assertFalse(Device.objects.get(pk=device.pk).use_global_finger_slots)
        self.assertTrue(Device.objects.get(pk=second.pk).use_global_finger_slots)
        saved = FingerprintTemplate.objects.get(pk=template.pk)
        self.assertEqual(bytes(saved.ciphertext), ciphertext)
        self.assertEqual((saved.enrollment_id, saved.enrollment.device_id), (assignment.pk, device.pk))
        stored_capture = FingerprintCapture.objects.get(pk=capture.pk)
        self.assertEqual((stored_capture.enrollment_id, stored_capture.slot, stored_capture.state),
                         (assignment.pk, 6, "saved"))
