import json
from unittest.mock import patch

from django.urls import reverse
from zk.finger import Finger
from zk.user import User

from . import download_picker, exchange_service
from .exchange_archive import decrypt, unpack
from .fingerprint_service import template_key
from .models import (Department, DeviceEnrollment, Employee, EmployeeExchange, FingerprintTemplate,
                     TerminalArchive, TerminalProfile)
from .test_transfer import TerminalCase


class DownloadPickerTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(exchange_service, "launch", side_effect=lambda j: exchange_service.run(j.pk)))
        self.enterContext(patch.object(exchange_service, "backup_database", return_value="test.sqlite3"))
        self.url = reverse("download_employees", args=[self.source.pk])
        self.department = Department.objects.create(branch=self.target.branch, department_name="Other branch")
        self.first.people[92] = User(92, "New Person", 6, "private", "2", "00441", 777092)
        self.first.slots[92, 0] = b"synthetic-new"

    def employees(self):
        result = self.client.post(self.url, {"action":"employees"})
        self.assertEqual(result.status_code, 200, result.content)
        data = result.json()
        self.ticket = data["ticket"]
        nonce = download_picker.validate(self.ticket, self.operator, self.source)["nonce"]
        self.addCleanup(download_picker.release, nonce)
        self.assertEqual(data["employees"], [["181", "Test 81"], ["00441", "New Person"]])
        return nonce

    def submit(self, indices, status=200, **overrides):
        params = dict(action="selected", selected=json.dumps(indices), ticket=self.ticket,
                      department=self.department.pk, branch=self.target.branch_id)
        response = self.client.post(self.url, {**params, **overrides})
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_one_connection_selection_and_encryption(self):
        def read(uid, slot):
            self.assertEqual(uid, 92)
            if slot == 0:
                return Finger(uid, slot, 1, self.first.slots[uid, slot])
        with patch("attendance.fingerprint_device._connect_to_device", return_value=self.first) as connect, \
             patch.object(self.first, "get_user_template", side_effect=read, create=True) as single, \
             patch.object(self.first, "get_templates") as bulk, patch.object(self.first, "disconnect") as close:
            self.employees()
            single.assert_not_called()
            bulk.assert_not_called()
            data = self.submit([1,1])
            connect.assert_called_once_with(self.source)
            close.assert_called_once()
            bulk.assert_not_called()
            self.assertEqual({call.args[0] for call in single.call_args_list}, {92})
        self.assertEqual([data[k] for k in ("total","created","fingerprints","skipped")], [1,1,1,0])
        employee = Employee.objects.get(first_name="New Person")
        self.assertEqual((employee.department, employee.branch), (self.department, self.target.branch))
        link = DeviceEnrollment.objects.get(employee=employee)
        self.assertEqual((link.verified_pin,link.verified_uid,link.device_id), ("00441",92,self.source.pk))
        archive = TerminalArchive.objects.get(enrollment=link)
        self.assertEqual((data["cards_saved"], data["password_backups"]), (1, 1))
        self.assertNotIn(b"private", bytes(archive.sealed))
        saved = unpack(archive, template_key()[0])
        self.assertEqual((saved.card, saved.password, saved.privilege), (777092, "private", 6))
        self.assertFalse(TerminalProfile.objects.exists())
        entry = EmployeeExchange.objects.get().entries.get()
        self.assertFalse({"password","card","privilege","verification_mode"} & entry.detail.keys())
        fp = FingerprintTemplate.objects.get()
        self.assertNotIn(b"synthetic", bytes(fp.ciphertext))
        self.assertEqual(decrypt(fp, template_key()[0]), b"synthetic-new")
        self.assertFalse(self.first.registrations or self.first.removals or self.first.uploads)

    def test_all_repeat_and_unchanged_assignments(self):
        with patch.object(self.first, "get_templates", wraps=self.first.get_templates) as read:
            self.employees()
            result = self.submit([0,1])
            self.assertEqual(read.call_count, 2)
        self.assertEqual((result["created"], result["updated"], result["fingerprints"]), (1,1,3))
        self.assertEqual(Employee.objects.get(first_name="Test").branch, self.branch)
        original = list(FingerprintTemplate.objects.order_by("pk").values_list("ciphertext",flat=True))
        self.employees()
        result = self.submit([0,1])
        self.assertEqual((result["unchanged"],result["fingerprints"],result["skipped"]), (2,0,0))
        self.assertEqual(Employee.objects.count(), 2)
        self.assertEqual(original,list(FingerprintTemplate.objects.order_by("pk").values_list("ciphertext",flat=True)))

    def test_zero_templates_needs_no_optional_credentials(self):
        self.first.slots.clear()
        self.first.people[92] = User(92, "New Person", 0, "", "", "00441", 0)
        self.employees()
        with patch.object(exchange_service, "template_key", side_effect=AssertionError):
            result = self.submit([0,1])
        self.assertEqual((result["created"],result["skipped"],result["fingerprints"]), (1,0,0))

    def test_changed_identity_and_conflict_never_read_other_users(self):
        self.employees()
        self.first.people[92].user_id = "31"
        with patch.object(self.first, "get_templates") as bulk, \
             patch.object(self.first, "get_user_template", create=True, return_value=None) as single:
            result = self.submit([0,1], review=1)
            bulk.assert_not_called()
            self.assertEqual({call.args[0] for call in single.call_args_list}, {81})
        self.assertEqual((result["total"], result["updated"], result["skipped"]), (2,1,1))
        self.assertIn("changed",str(result["exceptions"]))
        self.assertFalse(DeviceEnrollment.objects.filter(uid=92).exists())

    def test_duplicate_uid_isolated_and_same_request_idempotent(self):
        self.first.people[88] = User(92, "Duplicate", 0, "", "", "188", 0)
        self.ticket = self.client.post(self.url, {"action":"employees"}).json()["ticket"]
        nonce = download_picker.validate(self.ticket,self.operator,self.source)["nonce"]
        self.addCleanup(download_picker.release, nonce)
        with patch.object(self.first, "get_templates") as bulk, \
             patch.object(self.first, "get_user_template", create=True, return_value=None) as single:
            result = self.submit([0,1,2], review=1)
            self.assertEqual(self.submit([0,1,2])["job"], result["job"])
            self.assertEqual(EmployeeExchange.objects.count(), 1)
            self.assertEqual((result["updated"],result["skipped"]), (1,2))
            self.assertIn("ambiguous",str(result["exceptions"]))
            bulk.assert_not_called()
            self.assertEqual({call.args[0] for call in single.call_args_list}, {81})

    def test_preserve_encrypted_fingerprints_and_existing_credentials(self):
        self.employees()
        self.submit([0,1])
        before = FingerprintTemplate.objects.get(enrollment__uid=92).ciphertext
        self.first.people[92].card = 99
        self.first.people[92].password = "changed"
        self.first.people[92].privilege = 14
        self.employees()
        updated = self.submit([0,1])
        self.assertEqual((updated["failed"], updated["cards_saved"], updated["password_backups"]), (0, 0, 0), updated)
        archive = TerminalArchive.objects.get(enrollment__uid=92)
        saved = unpack(archive, template_key()[0])
        self.assertEqual((saved.card, saved.password), (777092, "private"))
        self.assertEqual((archive.manifest["card_state"], archive.manifest["password_state"]), ("conflict", "reset"))
        self.first.slots[92,0] = b"different"
        self.employees()
        report = self.submit([0,1], review=1)
        self.assertEqual((report["failed"],report["finger_errors"]), (0,1), report)
        self.assertEqual(FingerprintTemplate.objects.get(enrollment__uid=92).ciphertext,before)
        self.assertNotIn("changed",str(report["exceptions"]))

    def test_85_device_users_81_local_4_new_143_prints(self):
        from .models import CMSImportBaseline
        del self.first.people[92]
        del self.first.slots[92,0]
        for i in range(1,85):
            name, uid, pin = f"Employee {i}", 300+i, str(8000+i)
            if i <= 80:
                person = Employee.objects.create(pk=int(pin),first_name=name.replace(" ", "-") if i == 4 else name)
                CMSImportBaseline.objects.create(table="employees",record_id=person.pk,field_digests={})
            self.first.people[uid] = User(uid,name,0,"","",pin,0)
            if i <= 83:
                self.first.slots[uid,0] = f"thumb-{uid}".encode()
            if i <= 58:
                self.first.slots[uid,1] = f"index-{uid}".encode()
        self.department = Department.objects.create(branch=self.branch,department_name="Payroll")
        source = dict(self.first.slots)

        def browse():
            data = self.client.post(self.url, {"action":"employees"}).json()
            self.ticket = data["ticket"]
            nonce = download_picker.validate(self.ticket,self.operator,self.source)["nonce"]
            self.addCleanup(download_picker.release,nonce)
            return [row["group"] for row in data["info"]]

        groups = browse()
        self.assertEqual((groups.count("existing"),groups.count("new")), (81,4))
        result = self.submit(list(range(85)),branch=self.branch.pk)
        self.assertEqual([result[k] for k in ("total","created","updated","fingerprints","failed")],
                         [85,4,81,143,0], result)
        self.assertEqual(Employee.objects.filter(department=self.department,branch=self.branch).count(),85)
        self.assertEqual(DeviceEnrollment.objects.filter(device=self.source,verified_uid__isnull=False).count(),85)
        cipher = template_key()[0]
        saved = {(fp.enrollment.uid,fp.slot):decrypt(fp,cipher)
                 for fp in FingerprintTemplate.objects.select_related("enrollment")}
        self.assertEqual(saved,source)
        tree = self.client.get(reverse("departments"), {"department":self.department.pk})
        pages = [self.client.get(reverse("employees"), {"department":self.department.pk,"page":n})
                 for n in range(1,5)]
        for person in Employee.objects.all():
            self.assertContains(tree,reverse("employee_details",args=[person.pk]))
            self.assertTrue(any(reverse("employee_details",args=[person.pk]) in p.content.decode() for p in pages))
        self.assertEqual(browse().count("existing"),85)
        result = self.submit(list(range(85)),branch=self.branch.pk)
        self.assertEqual((result["unchanged"], result["fingerprints"]), (85,0))
        for indexes in [[1],[3,4,5]]:
            browse()
            result = self.submit(indexes, branch=self.branch.pk, include_fingers=0)
            self.assertEqual((result["unchanged"],result["total"]), (len(indexes),len(indexes)))
        self.assertEqual(Employee.objects.count(),85)
        self.assertEqual(FingerprintTemplate.objects.count(),143)
        self.assertEqual(self.first.slots,source)
        self.assertFalse(self.first.registrations or self.first.removals or self.first.uploads)

    def test_unreadable_directory_keeps_person_and_reports_print_warning(self):
        self.employees()
        with patch.object(self.first, "get_templates", side_effect=OSError):
            result = self.submit([0, 1])
        self.assertEqual((result["created"], result["failed"], result["finger_errors"]), (1, 0, 2))
        link = DeviceEnrollment.objects.get(device=self.source, verified_pin="00441")
        self.assertEqual((link.employee.first_name, link.employee.department_id), ("New Person", self.department.pk))
        self.assertFalse(FingerprintTemplate.objects.exists())

    def test_optional_fingerprint_failure_does_not_rollback_people(self):
        self.employees()
        with patch.object(exchange_service, "template_key", side_effect=RuntimeError):
            result = self.submit([0,1])
        self.assertEqual((result["created"],result["updated"],result["failed"],result["finger_errors"]), (1,1,0,2))
        self.assertEqual(Employee.objects.count(),2)
        self.assertEqual(DeviceEnrollment.objects.filter(verified_uid__isnull=False).count(),2)
        self.assertFalse(FingerprintTemplate.objects.exists())

        retry = self.client.post(self.url, dict(action="retry", job=result["job"])).json()
        self.assertEqual((retry["failed"], retry["created"], retry["fingerprints"]), (0, 0, 3))
        self.assertEqual(Employee.objects.count(), 2)

    def test_formatting_alone_cannot_link_or_create_a_duplicate(self):
        Employee.objects.create(first_name="New-Person")
        self.employees()
        result = self.submit([1], include_fingers=0)
        self.assertEqual((result["failed"], result["created"]), (1, 0))
        self.assertEqual(Employee.objects.count(), 2)

    def test_reassign_only_with_explicit_choice_and_no_finger_reads(self):
        self.employees()
        with patch.object(self.first, "get_templates") as bulk, patch.object(
                self.first, "get_user_template", create=True) as single:
            result = self.submit([0], include_fingers=0)
            self.assertEqual(result["kept"],1)
            self.assertEqual(Employee.objects.get().branch,self.branch)
            self.employees()
            result = self.submit([0], include_fingers=0, reassign=1)
            self.assertEqual(result["kept"],0)
            self.assertEqual(Employee.objects.get().department,self.department)
            bulk.assert_not_called()
            single.assert_not_called()

    def test_ticket_and_release(self):
        with patch.object(self.first, "disconnect") as close:
            self.employees()
            self.submit([], status=400)
            self.submit([-1], status=400)
            self.submit([0], status=400, ticket=self.ticket+"x")
            wrong = reverse("download_employees", args=[self.target.pk])
            params = dict(action="release",ticket=self.ticket)
            self.assertEqual(self.client.post(wrong,params).status_code,400)
            self.assertEqual(self.client.post(self.url,params).status_code,200)
            close.assert_called_once()
        self.assertFalse(EmployeeExchange.objects.exists())
        self.operator.is_superuser = False
        self.operator.save()
        self.assertEqual(self.client.post(self.url, {"action":"employees"}).status_code,403)

    def test_expired_session_reconnects_and_checks_serial(self):
        nonce = self.employees()
        download_picker.release(nonce)
        self.first.serial = "replaced"
        with patch.object(self.first, "get_templates") as bulk:
            data = self.submit([0,1])
            bulk.assert_not_called()
        self.assertEqual(data["skipped"], 2)
        self.assertFalse(FingerprintTemplate.objects.exists())
