import json
import os
from collections import Counter
from unittest.mock import patch

from django.urls import reverse
from zk.finger import Finger
from zk.user import User

from . import download_picker, exchange_service
from .download_credentials import identity as credential_identity
from .exchange_archive import context as archive_context, decrypt, unpack
from .fingerprint_service import template_key
from .models import (CMSImportBaseline, Department, DeviceEnrollment, Employee, EmployeeExchange,
                     FingerprintTemplate, TerminalArchive, TerminalProfile)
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

    def employees(self, department=None):
        data = {"action": "employees"}
        if department is not None:
            data.update(branch=department.branch_id, department=department.pk)
        result = self.client.post(self.url, data)
        self.assertEqual(result.status_code, 200, result.content)
        data = result.json()
        self.roster_info = data["info"]
        self.ticket = data["ticket"]
        nonce = download_picker.validate(self.ticket, self.operator, self.source)["nonce"]
        self.addCleanup(download_picker.release, nonce)
        self.assertEqual(data["employees"], [[user.user_id, user.name] for user in self.first.people.values()])
        return nonce

    def submit(self, indices, status=200, **overrides):
        params = dict(action="selected", selected=json.dumps(indices), ticket=self.ticket,
                      department=self.department.pk, branch=self.target.branch_id)
        response = self.client.post(self.url, {**params, **overrides})
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def add_scoped_existing(self):
        person = Employee.objects.create(employee_id=1900, first_name="CMS Existing", last_name="Person",
                                         branch=self.target.branch, department=self.department,
                                         position="Kept position")
        self.first.people[93] = User(93, "Different device name", 0, "pass1900", "2", "1900", 777093)
        self.first.slots[93, 0] = b"existing-thumb"
        return person

    def test_all_mode_downloads_existing_and_new_but_skips_conflicts(self):
        existing = self.add_scoped_existing()
        self.employees(self.department)
        self.assertEqual([row["group"] for row in self.roster_info], ["review", "new", "existing"])
        result = self.submit([0], scope="all", review=1)
        self.assertEqual((result["total"], result["created"], result["failed"]), (2, 1, 0), result)
        self.assertEqual(result["unresolved"], 1, result)
        self.assertTrue(any("local registration requiring review" in row["reason"]
                            for row in result["exceptions"]), result)
        self.assertEqual(DeviceEnrollment.objects.get(employee=existing).user_id, "1900")
        self.assertEqual(existing.department_id, self.department.pk)
        self.assertEqual(EmployeeExchange.objects.get().entries.count(), 2)

    def test_new_mode_ignores_existing_and_review_rows(self):
        existing = self.add_scoped_existing()
        self.employees(self.department)
        result = self.submit([0, 2], scope="new")
        self.assertEqual((result["total"], result["created"], result["failed"]), (1, 1, 0), result)
        self.assertFalse(DeviceEnrollment.objects.filter(employee=existing).exists())

    def test_selected_mode_accepts_existing_and_new_rows(self):
        existing = self.add_scoped_existing()
        self.employees(self.department)
        result = self.submit([1, 2], scope="selected")
        self.assertEqual((result["total"], result["created"], result["failed"]), (2, 1, 0), result)
        self.assertEqual((result["cards_saved"], result["password_backups"]), (2, 2), result)
        self.assertEqual(DeviceEnrollment.objects.get(employee=existing).user_id, "1900")

    def test_314_user_roster_all_mode_processes_277_existing_and_one_new(self):
        existing = [Employee(employee_id=10000 + index, first_name=f"CMS Person {index}",
                             last_name="Kept", branch=self.target.branch, department=self.department)
                    for index in range(277)]
        outside = Department.objects.create(branch=self.target.branch, department_name="Outside hierarchy")
        outsiders = [Employee(employee_id=50000 + index, first_name=f"Outside {index}",
                             last_name="Kept", branch=self.target.branch, department=outside)
                     for index in range(35)]
        Employee.objects.bulk_create(existing + outsiders)
        CMSImportBaseline.objects.bulk_create([
            CMSImportBaseline(table="employees", record_id=person.pk, field_digests={}) for person in existing
        ])
        for index in range(277):
            uid = 1000 + index
            self.first.people[uid] = User(uid, f"Different device name {index}", 0, "", "", str(10000 + index), 0)
        for index in range(35):
            uid = 2000 + index
            self.first.people[uid] = User(uid, f"Outside {index}", 0, "", "", str(50000 + index), 0)
        self.employees(self.department)
        self.assertEqual(Counter(row["group"] for row in self.roster_info),
                         {"existing": 277, "new": 1, "review": 36})
        result = self.submit([0], scope="all", include_fingers="0")
        self.assertEqual([result[key] for key in ("total", "created", "updated", "failed", "outside",
                                                   "excluded_outside", "unresolved")],
                         [278, 1, 277, 0, 0, 35, 1], result)
        self.assertEqual(DeviceEnrollment.objects.filter(device=self.source, employee_id__in=[
            person.pk for person in existing]).count(), 277)

    def test_nearly_full_all_mode_reads_templates_in_bulk_without_saving_review_users(self):
        existing = [Employee(employee_id=10000 + index, first_name=f"CMS {index}",
                             branch=self.target.branch, department=self.department) for index in range(17)]
        outside_department = Department.objects.create(branch=self.target.branch, department_name="Outside")
        outsider = Employee(employee_id=50000, first_name="Outside", branch=self.target.branch,
                            department=outside_department)
        Employee.objects.bulk_create([*existing, outsider])
        for index in range(17):
            uid = 1000 + index
            self.first.people[uid] = User(uid, f"Device {index}", 0, "", "", str(10000 + index), 0)
            self.first.slots[uid, 0] = f"thumb-{index}".encode()
        self.first.people[2000] = User(2000, "Outside", 0, "", "", "50000", 0)
        self.first.slots[2000, 0] = b"excluded-thumb"
        self.employees(self.department)
        self.assertEqual(Counter(row["group"] for row in self.roster_info),
                         {"existing": 17, "new": 1, "review": 2})
        with patch.object(self.first, "get_templates", wraps=self.first.get_templates) as bulk, \
             patch.object(self.first, "get_user_template", side_effect=AssertionError, create=True) as single:
            result = self.submit([0], scope="all")
        self.assertEqual((bulk.call_count, single.call_count), (2, 0))
        self.assertEqual((result["total"], result["fingerprints"], result["failed"]), (18, 18, 0), result)
        self.assertEqual(FingerprintTemplate.objects.count(), 18)
        self.assertFalse(FingerprintTemplate.objects.filter(enrollment__employee=outsider).exists())
        self.assertFalse(FingerprintTemplate.objects.filter(enrollment__uid=81).exists())

    def test_verified_legacy_owner_rebinds_to_cms_employee_with_credential_archive(self):
        old_link = DeviceEnrollment.objects.get(device=self.source, uid=81)
        old = old_link.employee
        old.first_name, old.last_name = "Sayed Wazir", "Hashimi"
        old.save(update_fields=["first_name", "last_name"])
        user = self.first.people[81]
        user.name = "Sayed Wazir Hashimi"
        old_link.verified_pin, old_link.verified_uid, old_link.verified_name = user.user_id, user.uid, user.name
        old_link.save(update_fields=["verified_pin", "verified_uid", "verified_name"])
        cms = Employee.objects.create(employee_id=181, first_name="Sayed Wazir", last_name="CMS",
                                      branch=self.target.branch, department=self.department, position="Director")
        CMSImportBaseline.objects.create(table="employees", record_id=cms.pk, field_digests={})
        cipher = template_key()[0]
        manifest = dict(credential_version=1, identity=credential_identity(old_link),
                        complete=False, slots={})
        nonce = os.urandom(12)
        payload = [user.name, user.privilege, user.password, user.group_id, user.card]
        TerminalArchive.objects.create(enrollment=old_link, serial="source", algorithm=None, manifest=manifest,
            sealed=nonce + cipher.encrypt(nonce, json.dumps(payload).encode(),
                                           archive_context(old_link, "source", None, manifest)))
        self.employees(self.department)
        self.assertEqual(self.roster_info[0]["group"], "existing")
        def read(uid, slot):
            raw = self.first.slots.get((uid, slot))
            return Finger(uid, slot, 1, raw) if raw else None
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            result = self.submit([0], review=1)
        self.assertEqual((result["total"], result["created"], result["failed"]), (1, 0, 0), result)
        old_link.refresh_from_db()
        cms.refresh_from_db()
        self.assertEqual((old_link.employee_id, cms.department_id, cms.position),
                         (cms.pk, self.department.pk, "Director"))
        self.assertEqual(str(cms), "Sayed Wazir CMS")
        self.assertEqual(unpack(TerminalArchive.objects.get(enrollment=old_link), cipher).password, user.password)
        self.assertFalse(DeviceEnrollment.objects.filter(employee=old).exists())
        self.assertEqual(old_link.fingerprints.count(), 2, result)
        before = Employee.objects.count()
        self.employees(self.department)
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            repeat = self.submit([0])
        self.assertEqual((repeat["created"], Employee.objects.count()), (0, before), repeat)
        self.assertEqual(DeviceEnrollment.objects.get(device=self.source, user_id="181").employee_id, cms.pk)

    def test_verified_mismatch_with_conflicting_name_remains_unresolved(self):
        old_link = DeviceEnrollment.objects.get(device=self.source, uid=81)
        user = self.first.people[81]
        old_link.verified_pin, old_link.verified_uid, old_link.verified_name = user.user_id, user.uid, user.name
        old_link.save(update_fields=["verified_pin", "verified_uid", "verified_name"])
        cms = Employee.objects.create(employee_id=181, first_name="Completely Different", last_name="Person",
                                      branch=self.target.branch, department=self.department)
        CMSImportBaseline.objects.create(table="employees", record_id=cms.pk, field_digests={})
        self.employees(self.department)
        self.assertEqual(self.roster_info[0]["group"], "review")
        result = self.submit([0], review=1)
        self.assertEqual((result["failed"], result["created"]), (1, 0), result)
        old_link.refresh_from_db()
        self.assertNotEqual(old_link.employee_id, cms.pk)

    def test_corrupt_legacy_archive_rolls_back_rebinding(self):
        old_link = DeviceEnrollment.objects.get(device=self.source, uid=81)
        old = old_link.employee
        old.first_name, old.last_name = "Sayed Wazir", "Hashimi"
        old.save(update_fields=["first_name", "last_name"])
        user = self.first.people[81]
        user.name = "Sayed Wazir Hashimi"
        old_link.verified_pin, old_link.verified_uid, old_link.verified_name = user.user_id, user.uid, user.name
        old_link.save(update_fields=["verified_pin", "verified_uid", "verified_name"])
        cms = Employee.objects.create(employee_id=181, first_name="Sayed Wazir", last_name="CMS",
                                      branch=self.target.branch, department=self.department)
        CMSImportBaseline.objects.create(table="employees", record_id=cms.pk, field_digests={})
        manifest = dict(credential_version=1, identity=credential_identity(old_link), complete=False, slots={})
        TerminalArchive.objects.create(enrollment=old_link, serial="source", algorithm=None,
                                       manifest=manifest, sealed=b"corrupt archive")
        self.employees(self.department)
        self.assertEqual(self.roster_info[0]["group"], "existing")
        result = self.submit([0], review=1)
        self.assertEqual((result["failed"], result["created"]), (1, 0), result)
        old_link.refresh_from_db()
        self.assertEqual(old_link.employee_id, old.pk)
        self.assertEqual(TerminalArchive.objects.get(enrollment=old_link).sealed, b"corrupt archive")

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

    def test_exact_cms_id_in_parent_and_deep_descendant_preserves_cms_fields(self):
        root = self.department
        deepest = root
        for depth in range(9):
            deepest = Department.objects.create(branch=root.branch, parent_department=deepest,
                                                department_name=f"Nested {depth}")
        nested_person = Employee.objects.create(employee_id=1911, first_name="Sayed Esmatullah",
            last_name="AZIMI", branch=root.branch, department=deepest,
            position="Software engineer", email="cms@example.test", father_name="CMS father")
        self.first.people[93] = User(93, "Different device name", 6, "secret", "2", "1911", 777093)
        self.first.slots[93, 0] = b"nested thumb"
        self.first.slots[93, 1] = b"nested index"
        self.department = root
        self.employees(root)
        self.assertEqual(self.roster_info[2]["group"], "existing")
        def read(uid, slot):
            raw = self.first.slots.get((uid, slot))
            return Finger(uid, slot, 1, raw) if raw else None
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            response = self.submit([2], review=1)
        self.assertEqual((response["created"], response["outside"], response["failed"]), (0, 0, 0), response)
        self.assertEqual(response["fingerprints"], 2, response)
        self.assertEqual((response["cards_saved"], response["password_backups"]), (1, 1))
        nested_person.refresh_from_db()
        self.assertEqual((nested_person.first_name, nested_person.last_name, nested_person.department_id,
                          nested_person.position, nested_person.email, nested_person.father_name),
                         ("Sayed Esmatullah", "AZIMI", deepest.pk, "Software engineer",
                          "cms@example.test", "CMS father"))
        link = DeviceEnrollment.objects.get(device=self.source, employee=nested_person)
        self.assertEqual((link.user_id, link.uid, link.verified_name),
                         ("1911", 93, "Different device name"))
        self.assertEqual(link.fingerprints.count(), 2)
        saved = unpack(link.archive, template_key()[0])
        self.assertEqual((saved.card, saved.password, saved.privilege), (777093, "secret", 6))
        before = Employee.objects.count()
        self.employees(root)
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            repeat = self.submit([2])
        self.assertEqual((repeat["created"], repeat["fingerprints"], Employee.objects.count()), (0, 0, before))
        self.first.people[93].password = ""
        self.first.people[93].card = 0
        self.employees(root)
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            self.submit([2])
        link.refresh_from_db()
        preserved = unpack(link.archive, template_key()[0])
        self.assertEqual((preserved.card, preserved.password), (777093, "secret"))

    def test_exact_cms_id_in_selected_parent_matches_without_name_check(self):
        person = Employee.objects.create(employee_id=1900, first_name="CMS Parent", last_name="Name",
                                         branch=self.target.branch, department=self.department, position="Director")
        self.first.people[94] = User(94, "Different terminal name", 0, "", "", "1900", 0)
        self.employees(self.department)
        self.assertEqual(self.roster_info[2]["group"], "existing")
        result = self.submit([2])
        self.assertEqual((result["created"], result["outside"], result["failed"]), (0, 0, 0), result)
        person.refresh_from_db()
        self.assertEqual((person.first_name, person.last_name, person.department_id, person.position),
                         ("CMS Parent", "Name", self.department.pk, "Director"))
        self.assertEqual(DeviceEnrollment.objects.get(employee=person).user_id, "1900")

    def test_exact_existing_id_accepts_missing_device_name_without_changing_cms_name(self):
        person = Employee.objects.create(employee_id=1900, first_name="CMS Name", last_name="Kept",
                                         branch=self.target.branch, department=self.department)
        self.first.people[94] = User(94, "", 0, "", "", "1900", 0)
        self.employees(self.department)
        self.assertEqual(self.roster_info[2]["group"], "existing")
        result = self.submit([2])
        self.assertEqual((result["created"], result["failed"]), (0, 0), result)
        person.refresh_from_db()
        self.assertEqual(str(person), "CMS Name Kept")

    def test_exact_id_outside_hierarchy_is_reported_without_relocation(self):
        outsider = Employee.objects.create(employee_id=441, first_name="CMS Outside",
            branch=self.target.branch, department=Department.objects.create(
                branch=self.target.branch, department_name="Other tree"))
        self.first.people[92].user_id = "441"
        self.employees(self.department)
        self.assertEqual(self.roster_info[1]["group"], "review")
        result = self.submit([1])
        self.assertEqual((result["outside"], result["created"], result["failed"]), (1, 0, 0), result)
        outsider.refresh_from_db()
        self.assertEqual(outsider.department.department_name, "Other tree")
        self.assertFalse(DeviceEnrollment.objects.filter(employee=outsider).exists())

    def test_scoped_roster_cannot_be_reused_for_another_destination(self):
        other = Department.objects.create(branch=self.target.branch, department_name="Changed destination")
        self.employees(self.department)
        result = self.submit([1], status=400, department=other.pk)
        self.assertIn("Destination changed", result["error"])
        self.assertFalse(Employee.objects.filter(first_name="New Person").exists())

    def test_verified_link_to_different_employee_id_is_not_reused(self):
        original = DeviceEnrollment.objects.get(device=self.source, uid=81).employee
        original.branch, original.department = self.target.branch, self.department
        original.save(update_fields=["branch", "department"])
        cms = Employee.objects.create(employee_id=181, first_name="CMS 181",
                                      branch=self.target.branch, department=self.department)
        self.employees(self.department)
        self.assertEqual(self.roster_info[0]["group"], "review")
        result = self.submit([0])
        self.assertEqual((result["created"], result["failed"]), (0, 1), result)
        self.assertFalse(DeviceEnrollment.objects.filter(employee=cms).exists())

    def test_leading_zero_pin_does_not_match_numeric_employee_id(self):
        existing = Employee.objects.create(employee_id=441, first_name="CMS 441",
                                           branch=self.target.branch, department=self.department)
        self.employees(self.department)
        result = self.submit([1])
        self.assertEqual((result["created"], result["outside"], result["failed"]), (0, 0, 1), result)
        self.assertTrue(Employee.objects.filter(pk=existing.pk).exists())
        self.assertFalse(DeviceEnrollment.objects.filter(employee=existing).exists())

    def test_scoped_new_employee_keeps_exact_zero_prefixed_device_pin(self):
        lookalike = Employee.objects.create(first_name="New Person", branch=self.target.branch,
                                            department=self.department)
        uid_lookalike = Employee.objects.create(employee_id=92, first_name="Internal UID lookalike",
                                                branch=self.target.branch, department=self.department)
        before = Employee.objects.count()
        self.employees(self.department)
        def read(uid, slot):
            raw = self.first.slots.get((uid, slot))
            return Finger(uid, slot, 1, raw) if raw else None
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            result = self.submit([1])
        self.assertEqual((result["created"], result["fingerprints"], result["failed"]), (1, 1, 0), result)
        self.assertEqual(Employee.objects.count(), before + 1)
        person = DeviceEnrollment.objects.get(device=self.source, user_id="00441").employee
        self.assertNotEqual(person.pk, lookalike.pk)
        self.assertNotEqual(person.pk, uid_lookalike.pk)
        self.assertEqual(person.department_id, self.department.pk)
        self.assertEqual(DeviceEnrollment.objects.get(employee=person).user_id, "00441")
        self.employees(self.department)
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            repeat = self.submit([1])
        self.assertEqual((repeat["created"], Employee.objects.count()), (0, before + 1))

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
