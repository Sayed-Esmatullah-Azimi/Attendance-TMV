from unittest.mock import patch

from django.urls import reverse
from zk.user import User

from . import exchange_service as service
from .models import (CMSImportBaseline, Department, Device, DeviceEnrollment, Employee,
                     FingerprintTemplate, TerminalArchive, TerminalProfile)
from .test_transfer import TerminalCase, SimulatedTerminal


class ExchangeTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(service, "launch", side_effect=lambda job: service.run(job.pk)))
        self.backup = self.enterContext(patch.object(service, "backup_database", return_value="test.sqlite3"))
        parent = Department.objects.create(department_name="Parent", branch=self.branch)
        self.dept = Department.objects.create(department_name="Unit", branch=self.branch, parent_department=parent)
        self.endpoint = reverse("exchange_api")

    def call(self, action, **kwargs):
        response = self.client.post(self.endpoint, {"action":action, **kwargs}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        for value in (b"synthetic-", b"p5678", b"777081", b"secret-device-error"):
            self.assertNotIn(value, response.content)
        return response.json()

    def scan(self):
        return self.call("scan", source=self.source.pk)

    def download(self, keys=None):
        roster = self.scan()
        self.assertEqual(roster["state"], "Roster", roster)
        return self.call("download", job=roster["id"], branch=self.branch.pk, department=self.dept.pk,
                         all=keys is None, keys=keys, confirmed=True)

    def check(self, *targets):
        return self.call("check", keys=self.keys, devices=list(targets) or [self.target.pk])

    def test_individual(self):
        with patch("attendance.views._connect_to_device", return_value=self.first) as connect:
            self.assertTrue(self.client.post(reverse("check_connection"), {"device":self.source.pk}).json()["success"])
            connect.assert_called_once_with(self.source)
        with patch("attendance.views._connect_to_device", side_effect=TimeoutError):
            self.assertEqual(self.client.post(reverse("check_connection"), {"device":self.source.pk}).json()["status"], "Offline")

    def test_import_all_and_repeat(self):
        self.first.people[90] = User(90, "New Person", 0, "", "", "558", 0)
        self.first.slots[90,0] = b"other"
        result = self.download()
        self.assertEqual(result["saved"], 3, result)
        self.assertEqual(Employee.objects.get(first_name="New Person").department, self.dept)
        self.assertIsNone(Employee.objects.get(first_name="Test").department_id)
        self.assertEqual(self.download()["saved"], 3)
        self.assertEqual(Employee.objects.count(), 2)
        self.assertEqual(FingerprintTemplate.objects.count(), 3)
        self.assertEqual(TerminalArchive.objects.count(), 2)
        self.assertNotIn(b"p5678", TerminalArchive.objects.first().sealed)
        self.assertFalse(self.first.registrations or self.first.removals or self.first.uploads)

    def test_selected_partial(self):
        self.first.people[90] = User(90, "New Person", 0, "", "", "558", 0)
        result = self.download([81])
        self.assertEqual(result["counts"], {"Partial":1,"Skipped":1})
        self.assertEqual(Employee.objects.count(), 1)
        self.assertTrue(TerminalArchive.objects.get().warning)

    def test_restore_without_source(self):
        self.assertEqual(self.download()["saved"], 2)
        self.first.offline = True
        plan = self.check()
        self.assertEqual(plan["counts"], {"Ready":1}, plan)
        self.assertFalse(self.second.people)
        result = self.call("confirm", job=plan["id"], confirmed=True)
        self.assertEqual(result["counts"], {"Transferred":1}, result)
        self.assertEqual(self.second.people[1].password, "p5678")
        self.assertEqual(self.second.people[1].card, 777081)
        self.assertEqual(self.second.slots, {(1,9):b"synthetic-thumb",(1,4):b"synthetic-index"})
        self.assertEqual(Employee.objects.get().branch, self.branch)
        self.assertEqual(FingerprintTemplate.objects.count(), 4)

    def test_conflicts_and_capacity(self):
        self.download()
        self.second.version = 9
        self.assertEqual(self.check()["counts"], {"Unsupported":1})
        self.second.version = 10
        self.second.people[22] = User(22, "Other", 0, "", "", "181")
        self.assertEqual(self.check()["counts"], {"Conflict":1})
        self.second.people.clear()
        self.second.users_cap = 1
        self.second.people[1] = User(1, "Other", 0, "", "", "18")
        self.assertEqual(self.check()["counts"], {"Unsupported":1})
        self.assertFalse(self.second.registrations)

    def test_partial_retry(self):
        self.download()
        self.second.partial = True
        job = self.check()
        result = self.call("confirm", job=job["id"], confirmed=True)
        self.assertEqual(result["counts"], {"Failed":1}, result)
        self.second.partial = False
        self.assertEqual(self.call("retry", job=job["id"])["counts"], {"Transferred":1})
        self.assertEqual(self.second.registrations, 1)

    def test_multi(self):
        self.download()
        other = Device.objects.create(name="Other", ip="192.0.2.20", password="0", branch=self.branch)
        third = SimulatedTerminal("other")
        with patch("attendance.fingerprint_device._connect_to_device",
                   side_effect=lambda d: {self.target.pk:self.second,other.pk:third}[d.pk]):
            job = self.check(self.target.pk,other.pk)
            result = self.call("confirm", job=job["id"], confirmed=True)
            self.assertEqual(result["counts"], {"Transferred":2}, result)
            self.assertEqual(third.registrations, 1)

    def test_pages_and_archive_tampering(self):
        self.download()
        for url in [reverse("download_employees",args=[self.source.pk]),reverse("local_transfer"),
                    reverse("employee_details",args=[Employee.objects.get().pk]),reverse("fingerprint_report")]:
            response = self.client.get(url)
            self.assertEqual(response.status_code,200)
            self.assertNotContains(response,"synthetic-")
            self.assertNotContains(response,"p5678")
        TerminalArchive.objects.update(sealed=b"invalid")
        self.assertEqual(self.check()["counts"], {"Failed":1})
        self.assertFalse(self.second.people)

    def test_missing_uid_and_name_only_match_blocked(self):
        self.first.people[50] = User(50,"Test 81",0,"","","600")
        DeviceEnrollment.objects.update(uid=70)
        self.assertEqual(self.scan()["counts"], {"Genuine Conflict":1, "Needs Review":1})
        self.assertFalse(TerminalArchive.objects.exists())

    def test_preview_and_role_change(self):
        self.download()
        job = self.check()
        self.second.serial = "different"
        self.assertEqual(self.call("confirm",job=job["id"],confirmed=True)["counts"], {"Conflict":1})
        self.assertFalse(self.second.people)
        Employee.objects.update(employment_status="Terminated")
        self.assertEqual(self.scan()["counts"], {"Genuine Conflict":1})

    def test_invalid_department_and_changed_source(self):
        roster = self.scan()
        args = dict(action="download",job=roster["id"],branch=self.target.branch_id,
                    department=self.dept.pk,all=True,confirmed=True)
        self.assertEqual(self.client.post(self.endpoint,args,content_type="application/json").status_code,400)
        args["branch"] = self.branch.pk
        self.first.people[81].user_id = "998"
        self.assertEqual(self.call(**args)["counts"],{"Conflict":1})
        self.assertFalse(TerminalArchive.objects.exists())

    def test_interrupted_and_cancelled(self):
        from .models import EmployeeExchange
        with patch.object(service, "launch"):
            scan = self.scan()
            self.assertEqual(scan["state"],"Scanning")
            self.call("cancel",job=scan["id"])
        service.run(scan["id"])
        self.assertEqual(EmployeeExchange.objects.get().state,"Cancelled")
        with patch.object(service,"launch"):
            scan = self.scan()
        self.assertEqual(self.call("resume",job=scan["id"])["state"],"Roster")

    def test_selected_when_all_owners_verified(self):
        self.add_employee(82)
        for row in DeviceEnrollment.objects.all():
            row.verified_name, row.verified_pin, row.verified_uid = str(row.employee),row.user_id,row.uid
            row.save()
        result = self.download([81])
        self.assertEqual(result["saved"],2,result)
        self.assertEqual(TerminalArchive.objects.get().enrollment.uid,81)
        self.assertEqual(FingerprintTemplate.objects.count(),2)

    def test_existing_backup_and_copy_move(self):
        from . import fingerprint_backup
        from .models import FingerprintSync
        url=reverse("fingerprint_report")
        self.client.post(url,{"action":"preview","device":self.source.pk})
        fingerprint_backup.sweep()
        state=FingerprintSync.objects.get()
        self.assertEqual(state.status,"Review",state.message)
        self.assertEqual(state.report["missing"],2)
        page=self.client.get(url)
        token=next(s.token for s in page.context["states"] if s.pk==state.pk)
        with patch("attendance.fingerprint_backup_views.backup_database",return_value="test.sqlite3"):
            self.client.post(url,{"action":"approve","device":self.source.pk,"token":token})
        fingerprint_backup.sweep()
        state.refresh_from_db()
        self.assertEqual(state.status,"Synchronized",state.message)
        self.assertEqual(self.download()["saved"],2)
        self.assertEqual(self.preview("move")["counts"]["ready"],1)
        self.assertEqual(self.finish()["counts"]["successful"],1)
        self.assertEqual(TerminalArchive.objects.count(),1)
        self.assertEqual(FingerprintTemplate.objects.count(),4)

    def test_missing_biometrics_keeps_employee_and_prior_ciphertext(self):
        self.download()
        before = list(FingerprintTemplate.objects.order_by("pk").values_list("ciphertext",flat=True))
        with patch.object(self.first, "get_templates", side_effect=TimeoutError):
            result=self.download()
        self.assertEqual(result["counts"],{"Partial":1})
        self.assertEqual(before,list(FingerprintTemplate.objects.order_by("pk").values_list("ciphertext",flat=True)))
        self.assertTrue(TerminalArchive.objects.get().warning)
        self.assertEqual(self.call("retry",job=result["id"])["saved"],2)
        self.assertFalse(TerminalArchive.objects.get().warning)

    def test_uid_reallocated_and_no_duplicate_repeat_copy(self):
        self.download()
        self.second.people[1] = User(1,"Other",0,"","","100")
        job=self.check()
        first=self.call("confirm",job=job["id"],confirmed=True)
        self.assertEqual(first["counts"],{"Transferred":1})
        self.assertEqual(self.second.people[2].user_id,"181")
        job=self.check()
        result=self.call("confirm",job=job["id"],confirmed=True)
        self.assertEqual(result["counts"],{"Already Exists":1})
        self.assertEqual(self.second.registrations,1)

    def test_selective_uid_filter_and_masked_password(self):
        from zk.finger import Finger
        self.first.people[90]=User(90,"Unknown",0,"","","442")
        def read(uid,slot):
            self.assertEqual(uid,81)
            if (uid,slot) in self.first.slots:
                return Finger(uid,slot,1,self.first.slots[uid,slot])
        with patch.object(self.first,"get_user_template",side_effect=read,create=True) as reader:
            report=self.download([81])
            self.assertTrue(all(call.args[0]==81 for call in reader.call_args_list))
            self.assertEqual(report["saved"],2)
            self.assertEqual(report["counts"]["Partial"],1)
        del self.first.people[90]
        self.first.people[81].password = "****"
        self.assertEqual(self.download()["counts"],{"Partial":1})
        self.assertIn("Reset", TerminalArchive.objects.get().warning)

    def test_offline_destination_retry_requires_approval(self):
        self.download()
        with patch("attendance.fingerprint_device._connect_to_device", side_effect=TimeoutError):
            job = self.check()
        self.assertEqual(job["counts"], {"Offline": 1})
        reviewed = self.call("retry",job=job["id"])
        self.assertEqual(reviewed["counts"], {"Ready": 1})
        self.assertFalse(self.second.registrations)
        self.assertEqual(self.call("confirm",job=job["id"],confirmed=True)["counts"], {"Transferred": 1})

    def test_unauthorized_and_backup_failure(self):
        self.backup.side_effect = OSError
        self.assertEqual(self.download()["state"], "Failed")
        self.assertFalse(TerminalArchive.objects.exists())
        self.operator.is_superuser = False
        self.operator.save()
        self.assertEqual(self.client.post(self.endpoint, {}).status_code, 403)

    def cms(self, name, pk=456, **kwargs):
        person = Employee.objects.create(pk=pk, first_name=name, **kwargs)
        CMSImportBaseline.objects.create(table="employees", record_id=person.pk, field_digests={})
        return person

    def test_cms_auto_link_different_uid_and_preserve_cross_branch(self):
        person = self.cms("Sara Example", branch=self.target.branch)
        self.first.people[55] = User(55,"Sara Example",2,"","","456")
        self.first.slots[55,0] = b"synthetic-first"
        self.first.slots[55,1] = b"synthetic-second"
        roster = self.scan()
        row = next(r for r in roster["rows"] if r["key"] == 55)
        self.assertEqual((row["status"],row["count"]),("Automatically Matched",2))
        self.assertFalse(person.enrollments.exists())
        report = self.download()
        self.assertEqual(report["saved"],4,report)
        self.assertEqual(Employee.objects.count(),2)
        person.refresh_from_db()
        self.assertEqual(person.branch,self.target.branch)
        link = person.enrollments.get()
        self.assertEqual((link.user_id,link.verified_pin,link.verified_uid),("456","456",55))
        self.assertEqual(link.archive.manifest["role"],2)
        self.assertEqual(link.fingerprints.count(),2)
        self.assertIn("Read-only",service.available(link))
        self.assertEqual(self.first.registrations+self.first.uploads,0)
        self.assertEqual(self.scan()["counts"],{"Already Downloaded":2})

    def test_manager_backup_zero_fingerprints(self):
        self.first.people[90] = User(90,"New Manager",6,"","","559",0)
        self.assertEqual(self.download()["counts"], {"Updated":1,"Downloaded":1})
        person = Employee.objects.get(first_name="New Manager")
        link = person.enrollments.get()
        self.assertEqual(link.archive.manifest["role"],6)
        self.assertFalse(hasattr(person,"terminal_profile"))
        self.assertEqual(link.fingerprints.count(),0)
        self.assertIn("Read-only",service.available(link))
        self.assertEqual(self.operator.__class__.objects.count(),1)

    def test_in_place_resolution_then_revalidate(self):
        person = self.cms("Full Name", branch=self.branch)
        self.first.people[55] = User(55,"F. Name",0,"","","456")
        job = self.scan()
        row = next(r for r in job["rows"] if r["key"]==55)
        self.assertEqual(row["status"],"Needs Review")
        self.assertFalse(row["selectable"])
        self.assertEqual(row["suggestions"][0]["id"],person.pk)
        self.assertNotIn("source_stamp",row)
        data = dict(action="resolve", job=job["id"], key=55, employee=999, confirmed=True)
        self.assertEqual(self.client.post(self.endpoint,data,content_type="application/json").status_code,400)
        data["employee"] = person.pk
        resolved = self.call(**data)
        self.assertEqual(resolved["counts"]["Ready to Download"],1)
        self.assertFalse(person.enrollments.exists())
        result = self.call("download",job=job["id"],all=True,confirmed=True,
                           branch=self.branch.pk,department=self.dept.pk)
        self.assertEqual(result["counts"],{"Updated":2},result)
        self.assertEqual(person.enrollments.get().verified_uid,55)

    def test_review_does_not_block_eligible_and_preview_avoids_mixed_reads(self):
        from zk.finger import Finger
        self.cms("Other Name",branch=self.branch)
        self.first.people[99] = User(99,"Unverified",2,"","","456")
        def selective(uid, slot):
            if uid != 81:
                raise AssertionError
            if slot in (0,1):
                return Finger(uid,slot,1,self.first.slots[81,slot])
        with patch.object(self.first,"get_user_template",side_effect=selective,create=True) as read:
            roster=self.scan()
            read.assert_not_called()
            self.assertEqual(roster["rows"][0]["finger_state"],"Not yet checked")
            self.assertEqual(roster["rows"][1]["finger_state"],"Identity verification required")
            counts = self.call("counts",job=roster["id"],keys=[81])
            self.assertEqual(counts["rows"][0]["count"],2)
            result = self.download()
            self.assertEqual(result["counts"],{"Partial":1,"Needs Review":1})
            self.assertTrue(all(c.args[0] == 81 for c in read.call_args_list))
        self.assertEqual(TerminalArchive.objects.count(),1)

    def test_failed_read_never_means_zero(self):
        from zk.finger import Finger
        with patch.object(self.first,"get_templates",side_effect=TimeoutError):
            row=self.scan()["rows"][0]
            self.assertIsNone(row["count"])
            self.assertEqual(row["finger_state"],"Read failed")
        self.first.slots.clear()
        row=self.scan()["rows"][0]
        self.assertEqual((row["count"],row["finger_state"]),(0,"No fingerprints registered"))
        self.first.extra_fingers=[Finger(81,0,2,b"synthetic-invalid")]
        row=self.scan()["rows"][0]
        self.assertIsNone(row["count"])
        self.assertEqual(row["finger_state"],"Unsupported template")

    def test_ambiguous_cms_name_never_auto_links(self):
        self.cms("Same Name",branch=self.branch)
        self.cms("Same Name",pk=457,branch=self.branch)
        self.first.people[55] = User(55,"Same Name",0,"","","456")
        row=self.scan()["rows"][1]
        self.assertEqual(row["status"],"Needs Review")
        self.assertEqual(len(row["suggestions"]),2)

    def simple(self, **overrides):
        payload = dict(action="start", branch=self.branch.pk, department=self.dept.pk)
        payload.update(overrides)
        response = self.client.post(reverse("download_employees", args=[self.source.pk]), payload)
        self.assertEqual(response.status_code, 200, response.content)
        for value in (b"synthetic-", b"p5678", b"777081", b"rows", b"Test 81"):
            self.assertNotIn(value, response.content)
        return response.json()

    def test_picker_loads_roster_only_after_authorized_post(self):
        with patch("attendance.fingerprint_device._connect_to_device") as connect:
            page = self.client.get(reverse("download_employees",args=[self.source.pk]), {"picker":1})
            self.assertContains(page,"department-tree")
            self.assertContains(page,"Parent")
            self.assertContains(page,"Unit")
            self.assertContains(page,">Download</button>")
            self.assertContains(page,"Users in Local Database")
            self.assertContains(page,"Browse Users in Device")
            self.assertContains(page,"Invert Selection",count=2)
            self.assertContains(page,"Include Fingerprints")
            self.assertContains(page,"Select All")
            self.assertContains(page,"Deselect All")
            self.assertContains(page,">Close</button>")
            for value in ("Preview", "Password", "Privilege", "UID", "Card Number"):
                self.assertNotContains(page,value)
            connect.assert_not_called()

    def test_simple_download_all_in_one_session(self):
        self.first.people[90] = User(90, "New Person", 6, "", "", "558", 0)
        self.first.slots[90,0] = b"other"
        with patch("attendance.fingerprint_device._connect_to_device", return_value=self.first) as connect:
            data = self.simple(source=self.target.pk, keys=[90])
            connect.assert_called_once_with(self.source)
        self.assertEqual(data["state"],"Finished",data)
        self.assertEqual([data[x] for x in ("total","downloaded","updated","fingerprints","skipped")],[2,2,1,3,0])
        self.assertEqual(Employee.objects.filter(department=self.dept,branch=self.branch).count(),2)
        self.assertEqual(DeviceEnrollment.objects.get(uid=90).archive.manifest["role"],6)
        self.assertEqual(self.simple()["updated"],2)
        self.assertEqual(Employee.objects.count(),2)
        self.assertEqual(FingerprintTemplate.objects.count(),3)
        self.assertFalse(self.first.registrations or self.first.uploads or self.first.removals)

    def test_simple_preserves_prior_assignments_and_skips_unverified(self):
        other=Department.objects.create(department_name="Original", branch=self.target.branch)
        Employee.objects.update(branch=self.target.branch,department=other)
        self.cms("Different",branch=self.branch)
        self.first.people[91]=User(91,"Ambiguous",2,"","","456")
        data=self.simple(reassign=True)
        self.assertEqual(data["skipped"],1,data)
        self.assertEqual(data["partial"],1,data)
        self.assertEqual(Employee.objects.get(first_name="Test").department,other)
        self.assertFalse(DeviceEnrollment.objects.filter(uid=91).exists())

    def test_optional_credentials_and_empty_fingers_are_success(self):
        self.first.people[90] = User(90, "No Credentials", 6, "", "", "558", 0)
        data = self.simple()
        self.assertEqual((data["downloaded"], data["updated"], data["partial"]), (2, 1, 0))
        self.assertEqual(data["retryable"], 0)
        archive = TerminalArchive.objects.get(enrollment__uid=90)
        self.assertEqual(archive.manifest["role"], 6)
        self.assertTrue(archive.manifest["complete"])
        self.assertFalse(archive.manifest["slots"])
        self.assertTrue(service.available(archive.enrollment))

    def test_selective_success_and_historical_report(self):
        from zk.finger import Finger
        from .models import EmployeeExchange
        self.cms("Other", branch=self.branch)
        self.first.people[90] = User(90, "Uncertain", 0, "", "", "456")
        def read(uid, slot):
            self.assertEqual(uid, 81)
            if slot == 0:
                return Finger(uid, slot, 1, b"sample")
        with patch.object(self.first, "get_user_template", side_effect=read, create=True):
            data = self.simple()
        self.assertEqual([data[k] for k in ("downloaded","updated","limited","partial","omitted","failed")],
                         [1,1,1,0,1,0])
        job = EmployeeExchange.objects.get(pk=data["job"])
        self.assertEqual(job.entries.get(key=81).status, "Updated")
        job.entries.filter(key=81).update(status="Partial")
        self.assertEqual(self.simple(action="status", job=data["job"])["updated"], 1)
        self.assertFalse(TerminalArchive.objects.get().manifest["complete"])
        response = self.client.post(self.endpoint, dict(action="check", keys=self.keys, devices=[self.target.pk]),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.second.registrations)
        url = reverse("download_employees", args=[self.source.pk])
        report = self.client.post(url, dict(action="status", job=data["job"], review=1)).json()
        self.assertEqual(len(report["exceptions"]), 2)
        self.assertEqual(report["retryable"], 0)
        self.assertIn("CMS ID", str(report["reasons"]))
        self.assertNotIn("p5678", str(report))
        self.assertEqual(self.client.post(url, dict(action="retry", job=data["job"])).status_code, 400)

    def test_failed_employee_retry_scoped_and_identity_checked(self):
        from django.db import IntegrityError
        from .models import EmployeeExchange
        self.add_employee(82)
        original = service.download
        def save(terminal, entry, *args):
            if entry.key == 82:
                raise IntegrityError("private database details")
            return original(terminal, entry, *args)
        with patch.object(service, "download", side_effect=save):
            data = self.simple()
        self.assertEqual((data["downloaded"], data["failed"], data["omitted"], data["retryable"]), (1,1,0,1))
        self.assertNotIn("private database details", str(data))
        self.assertIn("Database constraint", str(data["reasons"]))
        self.first.people[82].user_id = "999"
        with patch.object(self.first, "get_templates") as bulk, patch.object(
                self.first, "get_user_template", create=True) as single:
            result = self.simple(action="retry", job=data["job"])
            bulk.assert_not_called()
            single.assert_not_called()
        self.assertEqual((result["total"], result["downloaded"], result["omitted"]), (1,0,1))
        self.assertEqual(EmployeeExchange.objects.get(pk=data["job"]).entries.get(key=82).status, "Failed")
        self.assertEqual(FingerprintTemplate.objects.count(), 2)

    def test_retry_targets_only_incomplete_preserving_previous_results(self):
        from zk.finger import Finger
        from .models import EmployeeExchange
        self.add_employee(82)
        self.first.extra_fingers = [Finger(82, 0, 1, b"conflicting")]
        data = self.simple()
        self.assertEqual((data["downloaded"],data["partial"],data["retryable"]), (2,1,1))
        original = EmployeeExchange.objects.get(pk=data["job"])
        good = TerminalArchive.objects.get(enrollment__uid=81).sealed
        self.first.extra_fingers.clear()
        def read(uid, slot):
            if uid != 82:
                raise AssertionError
            if slot in (0,1):
                return Finger(uid, slot, 1, self.first.slots[uid, slot])
        with patch.object(self.first, "get_user_template", side_effect=read, create=True) as reader, \
             patch.object(self.first, "get_templates") as bulk:
            result = self.simple(action="retry", job=data["job"], keys=[81])
            bulk.assert_not_called()
            self.assertTrue(all(c.args[0] == 82 for c in reader.call_args_list))
        self.assertNotEqual(result["job"], data["job"])
        self.assertEqual((result["total"],result["downloaded"],result["fingerprints"]), (1,1,2))
        self.assertEqual(original.entries.get(key=82).status, "Partial")
        self.assertEqual(TerminalArchive.objects.get(enrollment__uid=81).sealed, good)
        self.assertEqual(Employee.objects.count(), 2)
        self.assertFalse(self.first.registrations or self.first.removals or self.first.uploads)

    def test_simple_download_rejects_wrong_branch_and_backup_failure(self):
        url=reverse("download_employees",args=[self.source.pk])
        response=self.client.post(url,dict(action="start",branch=self.target.branch_id,department=self.dept.pk))
        self.assertEqual(response.status_code,400)
        self.backup.assert_not_called()
        self.backup.side_effect=OSError
        self.assertEqual(self.simple()["state"],"Failed")
        self.assertFalse(TerminalArchive.objects.exists())
        self.operator.is_superuser=False
        self.operator.save()
        self.assertEqual(self.client.post(url,dict(action="start")).status_code,403)

    def test_download_single_start_and_status_is_read_only(self):
        with patch.object(service, "launch") as start:
            job = self.simple()
            self.assertEqual(self.simple()["job"], job["job"])
            for _ in range(3):
                progress = self.simple(action="status", job=job["job"])
                self.assertEqual(progress["processed"], 0)
                self.assertIn("elapsed", progress)
            start.assert_called_once()
            self.backup.assert_not_called()
            self.assertFalse(TerminalArchive.objects.exists())
        service.run(job["job"])
        self.assertEqual(self.simple(action="status", job=job["job"])["processed"], 1)

    def test_download_batches_reconcile_only_local_memberships(self):
        from .models import BranchAssignment
        other = Device.objects.create(name="Other", ip="192.0.2.31", password="0", branch=self.branch)
        for uid in range(100, 119):
            self.first.people[uid] = User(uid, f"Person {uid}", 0, "", "", str(9000 + uid))
        with patch.object(service, "template_key", wraps=service.template_key) as key:
            result = self.simple()
            key.assert_called_once()
        self.assertEqual(result["downloaded"], 20)
        self.assertEqual(BranchAssignment.objects.filter(device=other, active=True).count(), 20)
        self.assertFalse(BranchAssignment.objects.filter(device=self.source, active=True).exists())
        self.assertFalse(DeviceEnrollment.objects.filter(device=other).exists())

    def test_bulk_download_reads_and_reuses_archive(self):
        with patch.object(self.first, "get_users", wraps=self.first.get_users) as users, \
             patch.object(self.first, "get_templates", wraps=self.first.get_templates) as templates, \
             patch.object(self.first, "disconnect") as close:
            self.simple()
            self.assertEqual((users.call_count, templates.call_count, close.call_count), (2, 2, 1))
        old = TerminalArchive.objects.get()
        self.simple()
        self.assertEqual(TerminalArchive.objects.get().sealed, old.sealed)

    def test_mixed_download_only_verifies_present_slots(self):
        from zk.finger import Finger
        self.first.people[91] = User(91, "Test 81", 0, "", "", "456")
        calls = []
        def single(uid, slot):
            calls.append((uid, slot))
            if (uid, slot) in self.first.slots:
                raw = self.first.slots[uid, slot]
                if slot == 1 and calls.count((uid, slot)) > 1:
                    raw = b"changed"
                return Finger(uid, slot, 1, raw)
        with patch.object(self.first, "get_user_template", side_effect=single, create=True), \
             patch.object(self.first, "get_templates") as bulk:
            data = self.simple()
            bulk.assert_not_called()
        self.assertEqual(calls, [(81, slot) for slot in [*range(10), 0, 1]])
        self.assertEqual(data["partial"], 1)
        self.assertEqual(FingerprintTemplate.objects.get().slot, 0)

    def test_transfer_tabs_and_source_inspection(self):
        url = reverse("employee_transfer")
        page = self.client.get(url)
        for label in ("Device to Department", "Department to Device", "Device to Device",
                      "Copy Employees", "department-tree", "Destination Department"):
            self.assertContains(page, label)
        for label in ("Local Database", "Preview compatibility", "<table", "id=\"roster\""):
            self.assertNotContains(page, label)
        self.assertContains(self.client.get(url, {"tab":"devices"}), 'id="roster"')
        self.assertContains(self.client.get(reverse("local_transfer")), "Source Department")
        with patch.object(self.first, "get_templates") as bulk:
            inspect = self.simple(action="inspect")
            self.assertEqual(inspect["total"], 1)
            bulk.assert_not_called()
        self.first.serial = "replacement"
        self.assertEqual(self.simple(identity=inspect["identity"])["state"], "Conflict")
        self.assertFalse(TerminalArchive.objects.exists())

    def test_cross_branch_and_explicit_assignment_review(self):
        other = Department.objects.create(department_name="East unit", branch=self.target.branch)
        self.first.people[90] = User(90, "New Person", 6, "", "", "558", 0)
        url = reverse("download_employees", args=[self.source.pk])
        result = self.client.post(url, dict(action="start", review=1, branch=self.target.branch_id,
                                            department=other.pk)).json()
        self.assertEqual(result["created"], 1)
        self.assertEqual(result["existing"], 1)
        self.assertEqual(len(result["exceptions"]), 2)
        self.assertEqual(sum(bool(row["edit"]) for row in result["exceptions"]), 1)
        self.assertIn("Role saved", str(result["reasons"]))
        self.assertEqual(Employee.objects.get(first_name="New Person").department, other)
        self.assertEqual(Employee.objects.get(first_name="Test").branch, self.branch)
        self.assertFalse(self.first.registrations or self.first.removals or self.first.uploads)

    def local_employee(self, name, pin=None, **fields):
        person = Employee.objects.create(first_name=name, last_name="", branch=self.branch, department=self.dept)
        if pin:
            TerminalProfile.objects.create(employee=person, user_id=pin, **fields)
        return person

    def local_copy(self, *people, pins=None):
        plan = self.call("check", branch=self.branch.pk, department=self.dept.pk,
                         keys=[p.pk for p in people], devices=[self.target.pk], pins=pins or {})
        if plan["counts"].get("Ready"):
            return self.call("confirm", job=plan["id"], confirmed=True)
        return plan

    def test_local_members_and_bulk_without_archive(self):
        manual = self.local_employee("Manual", "0071")
        card = self.local_employee("Card", "72", card_number="42001")
        imported = self.local_employee("CMS")
        CMSImportBaseline.objects.create(table="employees", record_id=imported.pk, field_digests={})
        self.first.offline = True
        self.second.people[1] = User(1, "Existing", 14, "", "", "90")
        with patch("attendance.fingerprint_device._connect_to_device") as connect:
            page = self.client.get(reverse("local_transfer"))
            for label in ("Select All", "Deselect All", "Employee Name", "Fingerprints", "member-search"):
                self.assertContains(page, label)
            rows = self.call("members", branch=self.branch.pk, department=self.dept.pk)["rows"]
            connect.assert_not_called()
        self.assertEqual({r["key"]:r["pin"] for r in rows if r["selectable"]},
                         {manual.pk:"0071", card.pk:"72", imported.pk:str(imported.pk)})
        self.assertTrue(all(r["count"] == 0 for r in rows))
        with patch("attendance.department_copy.template_key", side_effect=AssertionError):
            result = self.local_copy(manual, card, imported)
        self.assertEqual(result["counts"], {"Transferred":3}, result)
        self.assertEqual(self.second.people[1].privilege, 14)
        for person in (manual, card, imported):
            link = person.enrollments.get(device=self.target)
            self.assertEqual(link.registration_status, "Verified")
            self.assertEqual(self.second.people[link.uid].privilege, 0)
            self.assertEqual(self.second.people[link.uid].name, str(person))
            person.refresh_from_db()
            self.assertEqual(person.department, self.dept)
        self.assertEqual(self.second.people[card.enrollments.get().uid].card, 42001)
        self.assertEqual(self.local_copy(manual, card, imported)["counts"], {"Already Exists":3})
        self.assertEqual(self.second.registrations, 3)
        self.assertEqual(list(TerminalArchive.objects.values_list("enrollment__device_id", flat=True)),
                         [self.target.pk])

    def test_requested_pin_and_failed_registration_readback(self):
        person = self.local_employee("New")
        pins = {str(person.pk):"403"}
        with patch.object(self.second, "set_user"):
            self.assertEqual(self.local_copy(person, pins=pins)["counts"], {"Failed":1})
        self.assertFalse(person.enrollments.exists())
        self.assertEqual(self.local_copy(person, pins=pins)["counts"], {"Transferred":1})
        self.assertEqual(person.enrollments.get().verified_pin, "403")

    def test_encrypted_local_credentials_are_provisioned_without_source(self):
        from .fingerprint_service import template_key
        from .terminal_provisioning import seal

        person = self.local_employee("Imported locally", "0071")
        seal(person.terminal_profile, "00014920", "007421", template_key()).save()
        self.first.offline = True
        result = self.local_copy(person)
        self.assertEqual(result["counts"], {"Transferred": 1}, result)
        actual = next(iter(self.second.people.values()))
        self.assertEqual((actual.card, actual.password, actual.privilege), (14920, "007421", 0))
        self.assertNotIn("007421", str(result))

    def test_department_conflicts_and_eligibility(self):
        one = self.local_employee("First", "42")
        two = self.local_employee("Second", "042")
        self.assertEqual(self.local_copy(one, two)["counts"], {"Conflict":2})
        self.second.people[6] = User(6, "First", 0, "", "", "42")
        self.assertEqual(self.local_copy(one)["counts"], {"Conflict":1})
        self.assertEqual(self.local_copy(two)["counts"], {"Conflict":1})
        admin = self.local_employee("Admin", "43", role="supervisor")
        Employee.objects.filter(pk=one.pk).update(employment_status="Terminated")
        for person in (admin, one, Employee.objects.exclude(department=self.dept).get()):
            response = self.client.post(self.endpoint, dict(action="check", branch=self.branch.pk,
                department=self.dept.pk, keys=[person.pk], devices=[self.target.pk]), content_type="application/json")
            self.assertEqual(response.status_code, 400)
        self.assertFalse(self.second.registrations or self.second.uploads)

    def test_local_verified_templates_without_archive_and_partial_retry(self):
        self.simple()
        TerminalArchive.objects.all().delete()
        self.first.offline = True
        person = Employee.objects.get()
        self.assertFalse(TerminalArchive.objects.exists())
        self.second.partial = True
        result = self.local_copy(person)
        self.assertEqual(result["counts"], {"Transferred":1}, result)
        self.assertEqual(result["saved"], 0)
        self.assertTrue(result["rows"][0]["finger_note"])
        self.assertEqual(person.enrollments.get(device=self.target).registration_status, "Verified")
        self.second.partial = False
        result = self.local_copy(person)
        self.assertEqual(result["rows"][0]["count"], 2, result)
        self.assertEqual(self.second.registrations, 1)
        self.assertEqual(self.second.slots, {(1,9):b"synthetic-thumb",(1,4):b"synthetic-index"})

    def test_department_incompatible_fingers_keep_registration_and_credentials(self):
        self.download()
        Employee.objects.update(department=self.dept)
        self.second.version = 9
        self.first.offline = True
        result = self.local_copy(Employee.objects.get())
        self.assertEqual(result["counts"], {"Transferred":1}, result)
        self.assertEqual(self.second.people[1].password, "p5678")
        self.assertEqual(self.second.people[1].card, 777081)
        self.assertEqual(result["saved"], 0)
        self.assertTrue(result["rows"][0]["finger_note"])
        self.assertFalse(self.second.uploads)

    def test_department_only_copies_verified_fingers(self):
        self.simple()
        FingerprintTemplate.objects.filter(slot=1).update(verified_at=None)
        result = self.local_copy(Employee.objects.get())
        self.assertEqual(result["saved"], 1, result)
        self.assertTrue(result["rows"][0]["finger_note"])
        self.assertEqual(self.second.slots, {(1,9):b"synthetic-thumb"})

    def test_department_revalidates_pending_once_before_copy_without_rewriting_sources(self):
        self.simple()
        FingerprintTemplate.objects.update(valid=None)
        with patch.object(self.first, "get_templates", wraps=self.first.get_templates) as reads:
            result = self.local_copy(Employee.objects.get())
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(result["saved"], 2, result)
        self.assertEqual(FingerprintTemplate.objects.filter(enrollment__device=self.source, valid=None).count(), 2)
        self.assertEqual(FingerprintTemplate.objects.filter(enrollment__device=self.target, valid=True).count(), 2)

    def test_offline_pending_keeps_basic_registration(self):
        self.simple()
        FingerprintTemplate.objects.update(valid=None)
        self.first.offline = True
        result = self.local_copy(Employee.objects.get())
        self.assertEqual(result["counts"], {"Transferred": 1})
        self.assertEqual(result["rows"][0]["pending_slots"], 2)
        self.assertEqual(result["saved"], 0)
        self.assertFalse(self.second.uploads)

    def test_individual_record_with_real_flag_is_restorable_without_complete_archive(self):
        from zk.finger import Finger
        self.first.people[91] = User(91, "Other", 0, "", "", "456")
        def record(uid, slot):
            self.assertEqual(uid, 81)
            if slot in (0, 1):
                return Finger(uid, slot, 1, self.first.slots[uid, slot]).repack()
        with patch.object(self.first, "get_user_template_record", side_effect=record, create=True), \
             patch.object(self.first, "get_templates", side_effect=AssertionError) as bulk:
            result = self.download([81])
        bulk.assert_not_called()
        self.assertEqual(result["saved"], 2, result)
        self.assertEqual(FingerprintTemplate.objects.filter(valid=True).count(), 2)
        self.assertTrue(TerminalArchive.objects.get().warning)
        Employee.objects.update(department=self.dept)
        self.first.offline = True
        self.assertEqual(self.local_copy(Employee.objects.get())["saved"], 2)

    def test_department_checks_destination_again_before_writing(self):
        person = self.local_employee("Staff", "784")
        plan = self.call("check", keys=[person.pk], devices=[self.target.pk],
                         branch=self.branch.pk, department=self.dept.pk)
        self.second.people[1] = User(1, "Other", 14, "", "", "784")
        result = self.call("confirm", job=plan["id"], confirmed=True)
        self.assertEqual(result["counts"], {"Conflict":1})
        self.assertFalse(self.second.registrations or self.second.uploads or person.enrollments.exists())

    def test_department_pending_assignment_does_not_need_uid_or_credentials(self):
        person = self.local_employee("Staff", "783", verification_mode="password")
        link = person.enrollments.create(device=self.target, user_id="783")
        self.assertEqual(self.local_copy(person)["counts"], {"Transferred":1})
        link.refresh_from_db()
        self.assertEqual(link.registration_status, "Verified")
        self.assertEqual(self.second.people[link.uid].password, "")

    def test_department_to_device_rechecks_membership(self):
        self.simple()
        scope = dict(branch=self.branch.pk, department=self.dept.pk)
        rows = self.call("members", **scope)["rows"]
        keys = [Employee.objects.get().pk]
        self.assertEqual([r["key"] for r in rows if r["selectable"]], keys)
        plan = self.call("check", keys=keys, devices=[self.target.pk], **scope)
        Employee.objects.update(department=None)
        self.assertEqual(self.call("confirm", job=plan["id"], confirmed=True)["counts"], {"Conflict":1})
        self.assertFalse(self.second.people)
        Employee.objects.update(department=self.dept)
        plan = self.call("check", keys=keys, devices=[self.target.pk], **scope)
        self.assertEqual(self.call("confirm", job=plan["id"], confirmed=True)["counts"], {"Transferred":1})
        self.assertEqual(len(self.second.slots), 2)

    def test_simple_cancel_and_poll_scoped_to_device(self):
        with patch.object(service,"launch"):
            result=self.simple()
        self.assertTrue(result["busy"])
        wrong=reverse("download_employees",args=[self.target.pk])
        self.assertEqual(self.client.post(wrong,{"action":"status","job":result["job"]}).status_code,404)
        self.simple(action="cancel",job=result["job"])
        service.run(result["job"])
        self.assertEqual(self.simple(action="status",job=result["job"])["state"],"Cancelled")
        self.backup.assert_not_called()
