from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from .employee_excel import HEADERS
from .fingerprint_service import template_key
from .terminal_provisioning import open_credentials
from .models import Branch, BranchAssignment, Department, Device, DeviceEnrollment, Employee, TerminalProfile


class EmployeeExcelTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", ATTENDANCE_FINGERPRINT_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="))
        self.user = get_user_model().objects.create_superuser(username="excel-admin")
        self.client.force_login(self.user)
        self.branch = Branch.objects.create(type="school", branch_name="Country Representation")
        self.other = Branch.objects.create(type="school", branch_name="Another branch")
        parent = None
        for index in range(14):
            parent = Department.objects.create(parent_department_id=getattr(parent, "pk", None),
                                               branch=self.branch, department_name=f"Level {index}")
        self.department = parent
        self.device = Device.objects.create(name="Simulated", ip="192.0.2.55", password="0", branch=self.branch)

    def url(self, department=None, branch=None, template=False):
        return reverse("department_employee_excel_template" if template else "import_department_employees",
                       args=[(department or self.department).pk, (branch or self.branch).pk])

    def book(self, rows, headers=HEADERS):
        file = BytesIO()
        workbook = Workbook()
        workbook.active.title = "Employees"
        workbook.active.append(headers)
        for row in rows:
            workbook.active.append(row)
        workbook.save(file)
        return file.getvalue()

    def post(self, worker, action="preview", token="", url=None):
        return self.client.post(url or self.url(), dict(action=action, token=token,
            workbook=SimpleUploadedFile("employees.xlsx", worker)))

    def put(self, worker, url=None):
        preview = self.post(worker, url=url).json()
        return self.post(worker, "import", preview["token"], url).json()

    def test_template_and_single_import_at_nested_department(self):
        response = self.client.get(self.url(template=True))
        self.assertIn("Employee_Import_Template.xlsx", response["Content-Disposition"])
        wb = load_workbook(BytesIO(b"".join(response.streaming_content)))
        self.assertEqual(wb.sheetnames, ["Employees", "راهنما"])
        sheet = wb["Employees"]
        self.assertEqual(tuple(cell.value for cell in sheet[1]),
                         ("User ID", "Employee Name", "User Role", "Verification Mode", "Card Number", "Password"))
        self.assertTrue(all(cell.value is None for row in sheet.iter_rows(min_row=2) for cell in row))
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual([sheet[f"{column}2"].number_format for column in "AEF"], ["@", "@", "@"])
        self.assertEqual((sheet.column_dimensions["A"].number_format,
                          sheet.column_dimensions["E"].number_format), ("@", "@"))
        validations = {str(rule.sqref): rule for rule in sheet.data_validations.dataValidation}
        self.assertEqual(set(validations), {"C2:C10001", "D2:D10001"})
        self.assertEqual(validations["C2:C10001"].formula1, '"User,Supervisor"')
        self.assertEqual(validations["D2:D10001"].formula1, '"Fingerprint,Card,Password"')
        for rule in validations.values():
            self.assertEqual((rule.type, rule.errorStyle), ("list", "stop"))
            self.assertTrue(rule.allow_blank and rule.showErrorMessage)
            self.assertFalse(rule.showDropDown)  # Excel uses false to display the arrow.
        guide = wb["راهنما"]
        self.assertTrue(guide.sheet_view.rightToLeft)
        self.assertFalse(guide.sheet_view.showGridLines)
        self.assertEqual(guide["A1"].value, "راهنمای وارد کردن معلومات کارمندان")
        self.assertEqual([guide[f"D{row}"].value for row in (32, 33, 34)], ["Fingerprint", "Card", "Password"])
        self.assertEqual((guide["A33"].value, guide["E33"].value, guide["F34"].value), ("00042", "00012345", "0042"))
        self.assertEqual([guide[f"A{row}"].value for row in range(4, 10)], list(HEADERS))
        self.assertEqual((guide["F4"].value, guide["F9"].value), ("ضروری", "اختیاری"))
        self.assertTrue(all(guide[f"{column}{row}"].value for column in "AD" for row in range(24, 30)))
        self.assertEqual((guide["A1"].font.name, guide["A13"].alignment.readingOrder), ("Tahoma", 2))
        self.assertEqual((guide.page_setup.paperSize, guide.page_setup.orientation), (9, "landscape"))
        self.assertEqual((guide.page_setup.fitToWidth, guide.page_setup.fitToHeight), (1, 1))
        self.assertIn("Import Employees", self.client.get(reverse("departments"), {"department": self.department.pk}).content.decode())
        book = self.book([["00042", "New Employee", "", "Card", "00012345", "00617283"]])
        preview = self.post(book)
        self.assertNotContains(preview, "00617283")
        token = preview.json()["token"]
        self.assertFalse(Employee.objects.exists())
        response = self.post(book, "import", token)
        self.assertNotContains(response, "00617283")
        data = response.json()
        employee = Employee.objects.get()
        self.assertEqual((employee.branch, employee.department, employee.position),
                         (self.branch, self.department, None))
        self.assertEqual((employee.terminal_profile.user_id, employee.terminal_profile.card_number,
                          employee.terminal_profile.role), ("00042", "", "user"))
        profile = employee.terminal_profile
        self.assertEqual(profile.password_hash, "")
        self.assertEqual(open_credentials(profile.provisioning, profile, template_key()), ["00012345", "00617283"])
        self.assertNotIn(b"00617283", bytes(profile.provisioning.sealed))
        page = self.client.get(reverse("employee_details", args=[employee.pk]))
        self.assertContains(page, "Card Saved Locally")
        self.assertContains(page, "Password Saved Locally")
        self.assertContains(page, "Pending Device Registration")
        self.assertNotContains(page, "00617283")
        self.assertNotContains(page, "00012345")
        self.assertContains(self.client.get(reverse("employees")), "Password Saved Locally")
        self.assertEqual(self.put(self.book([["42", "Duplicate"]]))["duplicates"], 1)
        self.assertEqual(open_credentials(profile.provisioning, profile, template_key())[1], "00617283")
        card_duplicate = self.post(self.book([["43", "Card collision", "", "", "12345"]])).json()
        self.assertEqual(card_duplicate["failed"], 1)
        self.assertEqual(BranchAssignment.objects.get(employee=employee).device, self.device)
        self.assertFalse(DeviceEnrollment.objects.exists())
        self.assertEqual((data["count"], data["imported"]), (1, 1))
        self.assertIn("New Employee", data["employees"])

    def test_bulk_duplicates_invalid_and_preserve_existing_department(self):
        old = Employee.objects.create(first_name="Original", branch=self.other, position="Retained position")
        TerminalProfile.objects.create(employee=old, user_id="7", card_number="100")
        sample = [[str(1000+i),f"Sample {i}"] for i in range(100)] + [
            ["0007", "Duplicate existing"], ["1001", "Repeat"], ["506", "Card collision", "", "", "000100"],
            ["507", None], ["508", "=1+2"]]
        result = self.put(self.book(sample))
        self.assertEqual((result["total"], result["imported"], result["duplicates"], result["failed"]),
                         (105, 100, 2, 3))
        self.assertEqual([row["row"] for row in result["issues"]], [102, 103, 104, 105, 106])
        self.assertEqual(Employee.objects.filter(department=self.department, branch=self.branch).count(),100)
        self.assertEqual(BranchAssignment.objects.filter(device=self.device).count(),100)
        old.refresh_from_db()
        self.assertIsNone(old.department_id)
        self.assertEqual(old.branch, self.other)
        self.assertEqual(old.position, "Retained position")

    def test_permissions_branch_scope_and_bound_preview(self):
        staff = get_user_model().objects.create_user(username="excel-operator")
        staff.user_permissions.set(Permission.objects.filter(codename__in=["view_department","view_employee","add_employee"]))
        self.client.force_login(staff)
        sample = self.book([["42","Supervisor Example","Supervisor"], ["43","Regular User"],
                            ["44", "Password example", "User", "Password", "", "004567"]])
        self.assertEqual(self.post(sample, url=self.url(branch=self.other)).status_code,403)
        preview = self.post(sample).json()
        self.assertEqual((preview["ready"],preview["failed"]), (1,2))
        altered = self.book([["99","Substituted employee"]])
        self.assertEqual(self.post(altered, "import", preview["token"]).status_code,409)
        self.assertFalse(Employee.objects.exists())
        shared = Department.objects.create(department_name="Shared Department")
        result = self.put(sample, url=self.url(department=shared, branch=self.other))
        self.assertEqual(result["imported"],1)
        self.assertEqual(Employee.objects.get().branch,self.other)
        self.assertEqual(Employee.objects.get().department,shared)
        staff.user_permissions.remove(Permission.objects.get(codename="add_employee"))
        self.assertEqual(self.post(sample).status_code,403)

    def test_required_columns_only_use_default_role(self):
        sample = self.book([["00019", "Basic Employee"]], headers=["User ID", "Employee Name"])
        self.assertEqual(self.put(sample)["imported"], 1)
        profile = TerminalProfile.objects.get()
        self.assertEqual((profile.user_id, profile.role, profile.card_number), ("00019", "user", ""))

    def test_backend_rejects_other_roles_and_modes_and_accepts_optional_credentials(self):
        sample = self.book([
            ["11", "Supervisor without password", "Supervisor", "Password"],
            ["12", "User without card", "User", "Card"],
            ["13", "Unsupported role", "Manager", "Fingerprint"],
            ["14", "Unsupported mode", "User", "Face"],
        ])
        result = self.put(sample)
        self.assertEqual((result["imported"], result["failed"]), (2, 2))
        self.assertEqual([(row["row"]) for row in result["issues"]], [4, 5])
        supervisor = TerminalProfile.objects.get(user_id="11")
        self.assertEqual((supervisor.role, supervisor.verification_mode, supervisor.password_hash),
                         ("supervisor", "password", ""))
        self.assertEqual(TerminalProfile.objects.get(user_id="12").card_number, "")
        self.assertFalse(DeviceEnrollment.objects.exists())

    def test_previous_position_header_is_rejected(self):
        old = self.book([["42", "Sample", "Assistant"]], headers=("User ID", "Employee Name", "Position"))
        self.assertEqual(self.post(old).status_code, 400)
        self.assertFalse(Employee.objects.exists())

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_sensitive_upload_uses_memory_and_still_requires_csrf(self):
        from django.core.files.uploadedfile import InMemoryUploadedFile
        from . import employee_excel

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        workbook = self.book([["0081", "Upload Sample", "", "Password", "", "00076543"]])
        def upload():
            return SimpleUploadedFile("employees.xlsx", workbook)
        self.assertEqual(client.post(self.url(), {"action": "preview", "workbook": upload()}).status_code, 403)
        client.get(reverse("departments"), {"department": self.department.pk})
        token = client.cookies["csrftoken"].value
        view = employee_excel.protected_import
        def inspect_upload(request, *args):
            self.assertIsInstance(request.FILES["workbook"], InMemoryUploadedFile)
            return view(request, *args)
        with patch.object(employee_excel, "protected_import", side_effect=inspect_upload):
            response = client.post(self.url(), {"action": "preview", "workbook": upload()}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotContains(response, "00076543")
