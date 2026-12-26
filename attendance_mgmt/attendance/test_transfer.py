import base64
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from zk.finger import Finger
from zk.user import User

from .fingerprint_config import template_context
from .fingerprint_service import template_key
from .models import (
    AutoFetchDeviceStatus, Branch, CMSImportBaseline, Department, Device, DeviceEnrollment, Employee, EmployeeTransfer, FingerprintTemplate,
    GlobalFingerSlotConfiguration,
)
from .transfer_devices import digest


class SimulatedTerminal:
    user_packet_size = 72
    encoding = "UTF-8"
    users_cap = fingers_cap = 100
    version = 10
    partial = offline = refuse = lost_reply = False
    registrations = uploads = removals = 0

    def __init__(self, serial):
        self.serial = serial
        self.people = {}
        self.slots = {}
        self.extra_fingers = []
        self.logs = [(81, "2025-01-01")]

    def get_serialnumber(self):
        if self.offline:
            raise TimeoutError("secret-device-error")
        return self.serial

    def get_users(self):
        self.users = len(self.people)
        return list(self.people.values())

    def get_templates(self):
        self.fingers = len(self.slots) + len(self.extra_fingers)
        return [Finger(uid, slot, 1, data) for (uid, slot), data in self.slots.items()] + self.extra_fingers

    def get_fp_version(self):
        return self.version

    def set_user(self, **values):
        self.registrations += 1
        self.people[values["uid"]] = User(**values)

    def save_user_template(self, user, fingers):
        self.uploads += 1
        for finger in fingers:
            self.slots[user.uid, finger.fid] = finger.template
            if self.partial:
                break

    def delete_user(self, uid):
        self.removals += 1
        if self.refuse:
            return False
        del self.people[uid]
        self.slots = {key: data for key, data in self.slots.items() if key[0] != uid}
        if self.lost_reply:
            raise TimeoutError

    def disconnect(self):
        pass


class TerminalCase(TestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser(username="operator")
        self.client.force_login(self.operator)
        self.branch = Branch.objects.create(type="school", branch_name="West")
        self.source = Device.objects.create(name="West", ip="192.0.2.10", password="0", branch=self.branch)
        self.target = Device.objects.create(name="East", ip="192.0.2.11", password="0",
                                            branch=Branch.objects.create(type="school", branch_name="East"),
                                            use_global_finger_slots=False,
                                            finger_slot_map={"right_index": 4, "left_thumb": 9})
        GlobalFingerSlotConfiguration.objects.create(slots={"right_index": 1, "left_thumb": 0})
        self.first = SimulatedTerminal("source")
        self.second = SimulatedTerminal("destination")
        terminals = {self.source.pk: self.first, self.target.pk: self.second}
        self.enterContext(patch("attendance.fingerprint_device._connect_to_device",
                                side_effect=lambda device: terminals[device.pk]))
        self.enterContext(patch.dict(os.environ, ATTENDANCE_FINGERPRINT_KEY=base64.b64encode(os.urandom(32)).decode()))
        self.keys = []
        self.add_employee(81)
        self.api = reverse("transfer_api")

    def add_employee(self, uid):
        employee = Employee.objects.create(first_name="Test", last_name=str(uid), branch=self.branch)
        pin = str(uid + 100)
        self.first.people[uid] = User(uid, str(employee), 0, "p5678", "2", pin, 777000 + uid)
        self.first.slots[uid, 1] = b"synthetic-index"
        self.first.slots[uid, 0] = b"synthetic-thumb"
        self.keys.append(DeviceEnrollment.objects.create(device=self.source, employee=employee,
                                                         uid=uid, user_id=pin).pk)

    def post(self, action, **data):
        response = self.client.post(self.api, {"action": action, **data}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        for value in (b"p5678", b"777081", b"synthetic-", b"secret-device-error"):
            self.assertNotIn(value, response.content)
        return response.json()

    def preview(self, operation="copy"):
        self.operation = operation
        result = self.post("preview", source=self.source.pk, destination=self.target.pk,
                           operation=operation, keys=self.keys, identities=[digest("SOURCE"), digest("DESTINATION")])
        self.job = result["id"]
        return result

    def finish(self, action="confirm"):
        result = self.post(action, operation=self.operation, id=self.job)
        for index in range(len(self.keys)):
            if result["status"] != "Running":
                break
            result = self.post("next", id=self.job, item=result["current"])
        return result


class TransferTests(TerminalCase):
    def test_copy_rebinds_verified_pre_cms_source_to_exact_employee_id(self):
        link = DeviceEnrollment.objects.get(pk=self.keys[0])
        old = link.employee
        old.first_name, old.last_name = "Sayed Wazir", "Hashimi"
        old.save(update_fields=["first_name", "last_name"])
        user = self.first.people[81]
        user.name = "Sayed Wazir Hashimi"
        link.verified_pin, link.verified_uid, link.verified_name = user.user_id, user.uid, user.name
        link.save(update_fields=["verified_pin", "verified_uid", "verified_name"])
        department = Department.objects.create(branch=self.branch, department_name="CMS Unit")
        cms = Employee.objects.create(pk=181, first_name="Sayed Wazir", last_name="CMS",
                                      branch=self.branch, department=department, position="Director")
        CMSImportBaseline.objects.create(table="employees", record_id=cms.pk, field_digests={})
        self.post("connect", device=self.source.pk, source=True)
        preview = self.preview()
        self.assertEqual(preview["counts"]["ready"], 1, preview)
        link.refresh_from_db()
        self.assertEqual(link.employee_id, cms.pk)
        result = self.finish()
        self.assertEqual(result["counts"]["successful"], 1, result)
        cms.refresh_from_db()
        self.assertEqual((cms.department_id, cms.position), (department.pk, "Director"))
        self.assertFalse(DeviceEnrollment.objects.filter(employee=old).exists())
        self.assertEqual(DeviceEnrollment.objects.get(device=self.target, user_id="181").employee_id, cms.pk)

    def test_copy_and_synchronized_copy(self):
        self.assertContains(self.client.get(reverse("employee_transfer")), "Employee Transfer")
        roster = self.post("connect", device=self.source.pk, source=True)
        self.assertEqual(roster["rows"][0]["fingers"], 2)
        self.assertEqual(self.preview()["counts"]["ready"], 1)
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertIn(81, self.first.people)
        self.assertEqual(self.second.people[1].user_id, "181")
        self.assertEqual(self.second.slots, {(1, 4): b"synthetic-index", (1, 9): b"synthetic-thumb"})
        row = FingerprintTemplate.objects.get(slot=4)
        self.assertNotIn(b"synthetic", row.ciphertext)
        self.assertEqual(template_key()[0].decrypt(row.ciphertext[:12], row.ciphertext[12:],
                         template_context(row.enrollment_id, self.target.pk, 4)), b"synthetic-index")
        self.assertEqual(self.preview()["counts"]["synchronized"], 1)
        self.assertEqual(self.finish()["counts"]["synchronized"], 1)
        self.assertEqual(self.second.registrations, 1)
        self.assertContains(self.client.get(reverse("employee_transfer"), {"tab":"devices"}), self.job)
        self.assertEqual(self.client.get(reverse("transfer_details", args=[self.job])).status_code, 200)

    def test_shared_slots_including_zero_are_independent(self):
        self.add_employee(82)
        self.first.slots[82, 0] = b"second-thumb"
        data = self.post("connect", device=self.source.pk, source=True)
        self.assertTrue(data["connected"])
        self.assertEqual(data["warnings"], [])
        self.assertEqual([row["fingers"] for row in data["rows"]], [2, 2])
        self.assertEqual(self.preview()["counts"]["ready"], 2)
        self.assertEqual(self.finish()["counts"]["successful"], 2)
        self.assertEqual(self.second.slots[2, 9], b"second-thumb")

    def test_identical_duplicate_warns_and_is_copied_once(self):
        self.first.extra_fingers.append(Finger(81, 0, 1, self.first.slots[81, 0]))
        data = self.post("connect", device=self.source.pk, source=True)
        self.assertTrue(data["connected"])
        self.assertIn("Identical duplicate", data["warnings"][0])
        self.assertEqual(data["rows"][0]["fingers"], 2)
        self.assertEqual(data["rows"][0]["key"], self.keys[0])
        self.assertEqual(self.preview()["counts"]["fingerprints"], 2)
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(FingerprintTemplate.objects.count(), 2)

    def test_conflict_blocks_only_affected_user_even_with_direct_preview(self):
        self.add_employee(82)
        self.first.extra_fingers.append(Finger(81, 0, 1, b"synthetic-conflict"))
        data = self.post("connect", device=self.source.pk, source=True)
        self.assertTrue(data["connected"])
        self.assertIn("User ID 181, UID 81, slot 0: Conflicting", data["warnings"][0])
        self.assertIsNone(data["rows"][0]["key"])
        self.assertEqual(data["rows"][1]["key"], self.keys[1])
        self.assertEqual(self.preview("move")["counts"]["conflicts"], 1)
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(set(self.first.people), {81})

    def test_invalid_flag_empty_data_and_out_of_range_are_reported(self):
        self.first.extra_fingers.extend([
            Finger(81, 2, 0, b"synthetic-invalid"), Finger(81, 3, 1, b""), Finger(81, 10, 1, b"synthetic-outside"),
        ])
        data = self.post("connect", device=self.source.pk, source=True)
        self.assertTrue(data["connected"])
        self.assertIn("validity flag 0", data["warnings"][0])
        self.assertIn("Empty fingerprint", data["warnings"][1])
        self.assertIn("outside supported range", data["warnings"][2])
        self.assertIsNone(data["rows"][0]["key"])
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)

    def test_read_failure_keeps_employees_visible_without_allowing_writes(self):
        with patch.object(self.first, "get_templates", side_effect=TimeoutError("secret-device-error")):
            data = self.post("connect", device=self.source.pk, source=True)
            self.assertTrue(data["connected"])
            self.assertIn("Failed to read fingerprint", data["readError"])
            self.assertEqual(data["rows"][0]["pin"], "181")
            self.assertIsNone(data["rows"][0]["key"])
            self.assertIsNone(data["rows"][0]["fingers"])
            target = self.post("connect", device=self.target.pk)
            self.assertTrue(target["connected"])
            self.assertFalse(target["readError"])

    def test_transport_failure_is_distinct_from_roster_failure(self):
        with patch("attendance.fingerprint_device._connect_to_device", side_effect=TimeoutError):
            offline = self.post("connect", device=self.source.pk, source=True)
            self.assertFalse(offline["connected"])
        with patch.object(self.first, "get_users", side_effect=TimeoutError):
            failed = self.post("connect", device=self.source.pk, source=True)
            self.assertTrue(failed["connected"])
            self.assertIn("Failed to read employees", failed["readError"])
            self.assertTrue(self.post("connect", device=self.target.pk)["connected"])

    def test_unrelated_destination_warning_does_not_block_copy(self):
        self.second.people[81] = User(81, "Other", 0, user_id="901")
        self.second.extra_fingers.append(Finger(81, 0, 0, b"synthetic-invalid"))
        target = self.post("connect", device=self.target.pk)
        self.assertTrue(target["connected"])
        self.assertIn("User ID 901", target["warnings"][0])
        self.assertEqual(self.post("connect", device=self.source.pk, source=True)["warnings"], [])
        self.assertEqual(self.preview()["counts"]["ready"], 1)
        self.assertEqual(self.finish()["counts"]["successful"], 1)

    def test_destination_conflict_after_upload_prevents_move(self):
        upload = self.second.save_user_template

        def corrupt_readback(user, fingers):
            upload(user, fingers)
            self.second.extra_fingers.append(Finger(user.uid, 9, 1, b"synthetic-conflict"))

        self.preview("move")
        with patch.object(self.second, "save_user_template", side_effect=corrupt_readback):
            self.assertEqual(self.finish()["counts"]["failed"], 1)
        self.assertIn(81, self.first.people)
        self.assertFalse(self.first.removals)
        self.assertFalse(FingerprintTemplate.objects.exists())

    def test_partial_custom_mapping_allows_only_fully_mapped_employees(self):
        self.add_employee(82)
        del self.first.slots[82, 1]
        self.target.finger_slot_map = {"left_thumb": 0}
        self.target.save()
        result = self.preview("move")
        self.assertEqual(result["counts"]["unsupported"], 1)
        self.assertEqual(result["counts"]["ready"], 1)
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(self.second.slots, {(1, 0): b"synthetic-thumb"})
        self.assertEqual(set(self.first.people), {81})

    def test_move_preserves_employee_branch_history_and_attendance(self):
        history = AutoFetchDeviceStatus.objects.create(device=self.source, device_name_snapshot=self.source.name,
                                                       device_ip_snapshot=self.source.ip, records_fetched_count=5)
        self.preview("move")
        self.assertEqual(self.finish()["items"][0]["status"], "Moved successfully")
        self.assertFalse(self.first.people)
        self.assertEqual(self.first.logs, [(81, "2025-01-01")])
        history.refresh_from_db()
        self.assertEqual(history.records_fetched_count, 5)
        self.assertEqual(Employee.objects.get().branch, self.branch)
        self.assertEqual(DeviceEnrollment.objects.get().device, self.target)
        self.assertFalse(DeviceEnrollment.all_objects.get(device=self.source).active)
        self.assertEqual(self.post("connect", device=self.source.pk, source=True)["rows"], [])

    def test_all_filtered_multiple_copy_then_move(self):
        for uid in (82, 83):
            self.add_employee(uid)
        roster = self.post("connect", device=self.source.pk, source=True)
        self.keys = [row["key"] for row in roster["rows"]]
        self.preview()
        self.assertEqual(self.finish()["counts"]["successful"], 3)
        self.preview("move")
        self.assertEqual(self.finish()["counts"]["successful"], 3)
        self.assertEqual(self.second.registrations, 3)
        self.assertEqual(len(self.second.slots), 6)
        self.assertFalse(self.first.people)

    def test_conflicting_pin_and_card(self):
        self.second.people[5] = User(5, "Other", 0, user_id="0181")
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)
        self.second.people[5] = User(5, "Other", 0, user_id="99", card=777081)
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)
        self.assertFalse(self.second.registrations)

    def test_unsupported_algorithm_and_custom_slot(self):
        for version in (0, 9):
            self.second.version = version
            self.assertEqual(self.preview("move")["counts"]["unsupported"], 1)
        self.second.version = 10
        self.target.finger_slot_map = {}
        self.target.save()
        self.assertEqual(self.preview("move")["counts"]["unsupported"], 1)
        self.assertIn(81, self.first.people)

    def test_partial_fingerprints_retry(self):
        self.preview("move")
        self.second.partial = True
        self.assertEqual(self.finish()["counts"]["failed"], 1)
        self.assertIn(81, self.first.people)
        self.assertFalse(FingerprintTemplate.objects.exists())
        self.second.partial = False
        self.assertEqual(self.finish("retry")["counts"]["successful"], 1)
        self.assertEqual(self.second.registrations, 1)

    def test_pending_removal_rechecks_identity(self):
        self.preview("move")
        self.first.refuse = True
        self.assertEqual(self.finish()["items"][0]["status"], "Source removal pending")
        self.assertEqual(DeviceEnrollment.objects.count(), 2)
        self.first.refuse = False
        self.second.serial = "replacement"
        self.assertEqual(self.finish("retry")["counts"]["failed"], 1)
        self.assertIn(81, self.first.people)
        self.second.serial = "destination"
        self.assertEqual(self.finish("retry")["counts"]["successful"], 1)
        self.assertEqual((self.second.registrations, self.second.uploads), (1, 1))

    def test_lost_removal_response(self):
        self.preview("move")
        self.first.lost_reply = True
        self.assertEqual(self.finish()["counts"]["failed"], 1)
        self.assertEqual(self.finish("retry")["counts"]["successful"], 1)
        self.assertEqual(self.first.removals, 1)

    def test_network_failure_independent_results_and_retry(self):
        self.add_employee(82)
        self.preview("move")
        result = self.post("confirm", operation="move", id=self.job)
        self.second.offline = True
        self.post("next", id=self.job, item=result["current"])
        self.second.offline = False
        result = self.post("status", id=self.job)
        result = self.post("next", id=self.job, item=result["current"])
        self.assertEqual(result["counts"]["successful"], 1)
        self.assertEqual(result["counts"]["failed"], 1)
        self.assertEqual(self.finish("retry")["counts"]["successful"], 2)
        self.assertEqual(self.second.registrations, 2)

    def test_cancel_duplicate_and_resume(self):
        self.add_employee(82)
        self.preview()
        result = self.post("confirm", operation="copy", id=self.job)
        for attempt in range(2):
            self.post("next", id=self.job, item=result["current"])
        result = self.post("cancel", id=self.job)
        self.assertEqual(result["status"], "Cancelled")
        self.assertEqual(result["counts"]["successful"], 1)
        self.assertEqual(self.second.registrations, 1)

    def test_permissions_and_last_administrator(self):
        self.first.people[81].privilege = 14
        self.assertEqual(self.preview("move")["counts"]["conflicts"], 1)
        reader = get_user_model().objects.create_user(username="reader")
        self.client.force_login(reader)
        self.assertEqual(self.client.get(reverse("employee_transfer")).status_code, 403)
        reader.user_permissions.set(Permission.objects.filter(content_type__app_label="attendance",
            codename__in=["view_employeetransfer", "view_employee", "view_device", "view_deviceenrollment",
                          "change_device", "copy_employees"]))
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)
        response = self.client.post(self.api, {"action": "preview", "operation": "move"}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.second.registrations)

    def test_same_physical_device(self):
        self.second.serial = self.first.serial
        response = self.client.post(self.api, {"action": "preview", "operation": "copy", "source": self.source.pk,
                                    "destination": self.target.pk, "keys": self.keys}, content_type="application/json")
        self.assertEqual(response.status_code, 409)
        self.assertFalse(EmployeeTransfer.objects.exists())

    def test_existing_pin_unrelated_to_employee_and_occupied_uid(self):
        self.second.people[1] = User(1, "Other", 0, user_id="181")
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)
        self.second.people[1].user_id = "100"
        self.preview()
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(self.second.people[1].user_id, "100")
        self.assertEqual(self.second.people[2].user_id, "181")

    def test_single_finger_and_selection_capacity(self):
        del self.first.slots[81, 0]
        self.add_employee(82)
        self.second.fingers_cap = 1
        result = self.preview()
        self.assertEqual(result["counts"]["unsupported"], 1)
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(self.second.slots, {(1, 4): b"synthetic-index"})

    def test_wrong_encryption_key_blocks_subsequent_move(self):
        self.preview()
        self.finish()
        with patch.dict(os.environ, ATTENDANCE_FINGERPRINT_KEY=base64.b64encode(os.urandom(32)).decode()):
            self.assertEqual(self.preview("move")["counts"]["unsupported"], 1)
        self.assertIn(81, self.first.people)

    def test_source_changed_after_preview(self):
        self.preview("move")
        self.first.slots[81, 1] = b"changed-template"
        self.assertEqual(self.finish()["counts"]["conflicts"], 1)
        self.assertFalse(self.second.registrations)
        self.assertIn(81, self.first.people)

    def test_destination_changed_before_removal_retry(self):
        self.first.refuse = True
        self.preview("move")
        self.finish()
        self.first.refuse = False
        self.second.people[1].card = 0
        self.assertEqual(self.finish("retry")["items"][0]["status"], "Source removal pending")
        self.assertIn(81, self.first.people)
        self.assertEqual(self.second.registrations, 1)

    def test_only_live_mapped_users_can_be_selected(self):
        self.first.people.clear()
        self.first.slots.clear()
        self.first.people[21] = User(21, "Terminal only", 0, user_id="113")
        rows = self.post("connect", device=self.source.pk, source=True)["rows"]
        self.assertEqual(len(rows), 2)
        self.assertFalse(any(row["key"] for row in rows))
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)

    def test_conflicting_batches_and_duplicate_confirmation(self):
        self.preview()
        first = self.job
        self.preview()
        self.post("confirm", operation="copy", id=first)
        for job in (self.job, first):
            response = self.client.post(self.api, {"action": "confirm", "operation": "copy", "id": job},
                                        content_type="application/json")
            self.assertEqual(response.status_code, 409)
        self.post("cancel", id=first)
        self.assertEqual(self.finish()["counts"]["successful"], 1)

    def test_preview_does_not_block_unassigned_device_deletion(self):
        self.preview()
        self.target.delete()
        self.assertFalse(EmployeeTransfer.objects.exists())

    def test_device_access_checked_on_both_sides(self):
        self.preview("move")
        with patch("attendance.transfer_views.can_manage", side_effect=lambda user, device: device == self.source):
            response = self.client.post(self.api, {"action": "confirm", "id": self.job, "operation": "move"},
                                        content_type="application/json")
            self.assertEqual(response.status_code, 403)
        self.assertFalse(self.second.registrations)

    def test_round_trip_reads_verified_local_templates_and_keeps_old_mapping(self):
        self.preview("move")
        self.finish()
        new_row = DeviceEnrollment.objects.get()
        self.operation = "move"
        self.job = self.post("preview", source=self.target.pk, destination=self.source.pk, operation="move",
                             keys=[new_row.pk], identities=[digest("DESTINATION"), digest("SOURCE")])["id"]
        self.assertEqual(self.finish()["counts"]["successful"], 1)
        self.assertEqual(DeviceEnrollment.objects.get().device, self.source)
        self.assertEqual(DeviceEnrollment.all_objects.filter(active=False).count(), 2)
        self.assertEqual(FingerprintTemplate.objects.count(), 4)
        self.assertEqual(self.first.slots[1, 1], b"synthetic-index")
