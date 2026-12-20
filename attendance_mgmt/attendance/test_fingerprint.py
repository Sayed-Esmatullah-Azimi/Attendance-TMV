import base64
import io
import os
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse

from . import fingerprint_config as config, fingerprint_service as service
from .fingerprint_device import CaptureCancelled, PyzkFingerprintAdapter, RosterUser, UnsupportedCapture, exclusive_device
from .models import (
    Branch, Department, Device, DeviceEnrollment, Employee, FingerprintCapture, FingerprintTemplate,
    GlobalFingerSlotConfiguration,
)


RAW_TEST_TEMPLATE = b"synthetic template bytes used only by the fake adapter"


class FakeTerminal:
    def __init__(self):
        self.users = {}
        self.templates = {}
        self.calls = []
        self.offline = False
        self.capture_behavior = None

    def roster(self):
        self.calls.append("roster")
        return list(self.users.values())

    def can_create(self, pin, name):
        return True

    def register(self, uid, pin, name):
        self.calls.append(("register", uid, pin, name))
        self.users[uid] = RosterUser(uid, pin, name)

    def template(self, uid, slot):
        self.calls.append(("read", uid, slot))
        return self.templates.get((uid, slot))

    def slot_templates(self, uid):
        return {slot: raw for (owner, slot), raw in self.templates.items() if owner == uid}

    def capture(self, uid, pin, slot, cancelled, on_started):
        self.calls.append(("capture", uid, pin, slot))
        on_started()
        if self.capture_behavior:
            self.capture_behavior(cancelled)
        self.templates[uid, slot] = RAW_TEST_TEMPLATE
        return True

    def close(self):
        self.calls.append("close")

    def restore_verification(self):
        self.calls.append("restore")
        return True


class FingerprintWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.operator = get_user_model().objects.create_superuser(username="test-fingerprint-operator")
        cls.reader = get_user_model().objects.create_user(username="test-fingerprint-reader")
        cls.branch = Branch.objects.create(type="school", branch_name="Fixture branch")
        cls.department = Department.objects.create(department_name="Fixture department", branch=cls.branch)
        cls.a = Device.objects.create(name="Terminal A", ip="192.0.2.1", password="0", branch=cls.branch)
        cls.b = Device.objects.create(name="Terminal B", ip="192.0.2.2", password="0", branch=cls.branch)

    def setUp(self):
        self.client.force_login(self.operator)
        self.terminals = {self.a.pk: FakeTerminal(), self.b.pk: FakeTerminal()}
        self.mapping = {name: slot for slot, name in enumerate(service.FINGERS)}
        self.finger = "right_index"
        self.slot = self.mapping[self.finger]
        GlobalFingerSlotConfiguration.objects.create(slots=self.mapping)
        Device.objects.filter(pk=self.b.pk).update(use_global_finger_slots=False, finger_slot_map=self.mapping)
        env = {
            "ATTENDANCE_FINGERPRINT_KEY": base64.urlsafe_b64encode(b"k" * 32).decode(),
        }
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(patch.object(service, "PyzkFingerprintAdapter", side_effect=self.connect))

    def connect(self, device):
        terminal = self.terminals[device.pk]
        terminal.calls.append("connect")
        if terminal.offline:
            raise TimeoutError
        return terminal

    def save_and_enroll(self, employee=None, device=None):
        device = device or self.b
        url = reverse("edit_employee", args=[employee.pk]) if employee else reverse("add_employee")
        page = self.client.get(url)
        self.assertContains(page, "Save and enroll fingerprint")
        data = {
            "branch": self.branch.pk, "department": self.department.pk, "name": "Synthetic Employee",
            "user_id": "0012", "role": "user", "verification_mode": "fingerprint",
            "fingerprint_device": device.pk, "fingerprint_form": page.context["fingerprint_form_token"],
            "action": "save_enroll",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        repeated = self.client.post(url, data)
        self.assertEqual(repeated.url, response.url)
        run = FingerprintCapture.objects.get()
        self.assertRedirects(response, reverse("fingerprint_capture", args=[run.pk]))
        return run

    def action(self, run, action, **kwargs):
        response = self.client.post(reverse("fingerprint_capture", args=[run.pk]), {
            "action": action, "finger": self.finger, **kwargs,
        })
        self.assertNotIn(RAW_TEST_TEMPLATE, response.content)
        return response.json()

    def test_connect_retry_and_exact_selected_terminal(self):
        terminal = self.terminals[self.b.pk]
        url = reverse("fingerprint_connection", args=[self.b.pk])
        terminal.offline = True
        self.assertFalse(self.client.post(url, {"branch": self.branch.pk}).json()["connected"])
        terminal.offline = False
        result = self.client.post(url, {"branch": self.branch.pk}).json()
        self.assertTrue(result["connected"])
        self.assertTrue(result["checked_at"])
        run = self.save_and_enroll()
        employee = run.enrollment.employee
        DeviceEnrollment.objects.create(employee=employee, device=self.a, user_id="0012")
        self.assertEqual(Employee.objects.count(), 1)
        self.assertEqual(run.enrollment.device, self.b)
        result = self.action(run, "start")
        self.assertTrue(result["registered"] and result["verified"] and result["saved"])
        saved = FingerprintTemplate.objects.get()
        self.assertEqual((saved.enrollment_id, saved.slot, saved.finger), (run.enrollment_id, self.slot, self.finger))
        payload = bytes(saved.ciphertext)
        self.assertNotIn(RAW_TEST_TEMPLATE, payload)
        cipher, _ = service.template_key()
        context = f"{run.enrollment_id}:{self.b.pk}:{self.slot}".encode()
        self.assertEqual(cipher.decrypt(payload[:12], payload[12:], context), RAW_TEST_TEMPLATE)
        self.assertEqual(terminal.users[1].pin, "0012")
        self.assertIn(("capture", 1, "0012", self.slot), terminal.calls)
        self.assertIn(("read", 1, self.slot), terminal.calls)
        self.assertEqual(self.terminals[self.a.pk].calls, [])
        calls = list(terminal.calls)
        self.assertTrue(self.action(run, "start")["saved"])
        self.assertEqual(terminal.calls, calls)
        employee_page = self.client.get(reverse("employee_details", args=[employee.pk]))
        self.assertContains(employee_page, "Right index")
        self.assertNotContains(employee_page, RAW_TEST_TEMPLATE.decode())

    def test_registration_records_verified_device_origin_after_two_reads(self):
        terminal = self.terminals[self.b.pk]
        terminal.connection = Mock(get_serialnumber=Mock(return_value="test-source"),
                                   get_fp_version=Mock(return_value=10))
        run = self.save_and_enroll()
        result = self.action(run, "start")
        self.assertTrue(result["saved"], result)
        fp = FingerprintTemplate.objects.get()
        self.assertEqual((fp.valid, fp.source_pin, fp.source_uid, fp.source_serial, fp.algorithm),
                         (True, "0012", 1, "test-source", 10))
        self.assertIsNotNone(fp.verified_at)

    def test_department_picker_does_not_require_employee_or_enrollment(self):
        other_branch = Branch.objects.create(type="school", branch_name="Second branch")
        self.b.branch = other_branch
        self.b.save(update_fields=["branch"])
        Device.objects.create(name="Missing branch", ip="192.0.2.3", password="0")
        self.terminals[self.a.pk].offline = True
        add_url = reverse("add_department_employee", args=[self.department.pk])
        page = self.client.get(add_url)
        self.assertEqual(
            [(item["id"], item["label"]) for item in page.context["capture_picker"]["devices"]],
            [(str(self.a.pk), "Terminal A (Fixture branch)")],
        )
        self.assertContains(page, "Terminal A (Fixture branch)")
        self.assertFalse(Employee.objects.exists())
        self.assertEqual(self.terminals[self.a.pk].calls, [])

        url = reverse("fingerprint_devices")
        options = self.client.post(url, {"branch": other_branch.pk}).json()
        self.assertEqual([item["id"] for item in options["devices"]], [str(self.b.pk)])
        empty_branch = Branch.objects.create(type="school", branch_name="Empty branch")
        self.assertEqual(self.client.post(url, {"branch": empty_branch.pk}).json()["empty"],
                         "No device assigned to this branch")
        employee = Employee.objects.create(first_name="Synthetic", last_name="Picker", branch=self.branch)
        DeviceEnrollment.objects.create(employee=employee, device=self.b, user_id="0012")
        edit_page = self.client.get(reverse("edit_employee", args=[employee.pk]))
        self.assertEqual([item["id"] for item in edit_page.context["capture_picker"]["devices"]],
                         [str(self.a.pk), str(self.b.pk)])
        self.assertEqual(self.client.post(reverse("fingerprint_connection", args=[self.b.pk]),
                                          {"branch": self.branch.pk}).status_code, 403)
        self.assertTrue(self.client.post(reverse("fingerprint_connection", args=[self.b.pk]), {
            "branch": self.branch.pk, "employee": employee.pk,
        }).json()["connected"])

    def test_empty_picker_and_dialog_permission_controls(self):
        run = self.save_and_enroll()
        dialog = self.client.get(reverse("fingerprint_capture", args=[run.pk]))
        self.assertContains(dialog, 'role="radio"', count=10)
        self.assertNotContains(dialog, "Duress Fingerprint")
        self.assertContains(dialog, "Start")
        DeviceEnrollment.objects.all().delete()
        Device.objects.all().delete()
        options = self.client.post(reverse("fingerprint_devices"), {"branch": self.branch.pk}).json()
        self.assertEqual(options["empty"], "No devices configured")
        self.client.force_login(self.reader)
        self.assertEqual(self.client.post(reverse("fingerprint_devices"), {"branch": self.branch.pk}).status_code, 403)

    def test_conflicting_or_normalized_roster_does_not_write(self):
        run = self.save_and_enroll()
        terminal = self.terminals[self.b.pk]
        for pin in ("0012", "12"):
            terminal.users[5] = RosterUser(5, pin, "Different owner")
            with self.subTest(pin=pin):
                result = self.action(run, "start", confirm_owner="on")
                self.assertFalse(result["registered"])
                self.assertEqual(result["state"], "error")
                self.assertFalse(any(isinstance(call, tuple) for call in terminal.calls))
        self.assertFalse(FingerprintTemplate.objects.exists())

    def test_occupied_slot_requires_replacement_then_manual_read(self):
        employee = Employee.objects.create(first_name="Synthetic", last_name="Employee", branch=self.branch,
                                           department=self.department)
        assignment = DeviceEnrollment.objects.create(employee=employee, device=self.b, user_id="0012", uid=7)
        run = self.save_and_enroll(employee=employee)
        terminal = self.terminals[self.b.pk]
        terminal.users[7] = RosterUser(7, "0012", "Synthetic Employee")
        terminal.templates[7, self.slot] = b"old fixture"
        terminal.templates[7, 2] = b"another finger"
        self.assertEqual(self.action(run, "start")["state"], "error")
        occupied = self.action(run, "start", confirm_owner="on")
        self.assertTrue(occupied["replacement_required"])
        self.assertFalse(self.action(run, "read")["saved"])
        prepared = self.action(run, "manual", replace="on")
        self.assertEqual(prepared["state"], "manual")
        self.assertFalse(self.action(run, "read")["verified"])
        terminal.templates[7, self.slot] = RAW_TEST_TEMPLATE
        self.assertTrue(self.action(run, "read")["saved"])
        self.assertEqual(terminal.templates[7, 2], b"another finger")
        self.assertEqual(set(terminal.users), {7})
        self.assertEqual(FingerprintTemplate.objects.get().enrollment_id, assignment.pk)
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "register" for call in terminal.calls))

    def test_local_save_retry_reads_without_rescan(self):
        run = self.save_and_enroll()
        terminal = self.terminals[self.b.pk]
        with patch.object(service, "store_template", side_effect=DatabaseError):
            result = self.action(run, "start")
        self.assertEqual(result["state"], "pending")
        self.assertTrue(result["registered"] and result["verified"])
        self.assertFalse(result["saved"] or FingerprintTemplate.objects.exists())
        self.assertTrue(self.action(run, "read")["saved"])
        self.assertEqual(sum(isinstance(call, tuple) and call[0] == "capture" for call in terminal.calls), 1)
        self.assertEqual(sum(isinstance(call, tuple) and call[0] == "register" for call in terminal.calls), 1)

    def test_missing_device_slot_map_blocks_device_io_then_explicit_manual_works(self):
        run = self.save_and_enroll()
        terminal = self.terminals[self.b.pk]
        Device.objects.filter(pk=self.b.pk).update(finger_slot_map={})
        self.assertEqual(self.action(run, "start")["state"], "error")
        self.assertEqual(terminal.calls, [])
        Device.objects.filter(pk=self.b.pk).update(remote_enrollment_enabled=False, finger_slot_map=self.mapping)
        result = self.action(run, "start")
        self.assertIn("Remote enrollment is disabled", result["message"])
        self.assertFalse(result["remote_enrollment_enabled"])
        self.assertEqual(terminal.calls, [])
        page = self.client.get(reverse("fingerprint_capture", args=[run.pk]))
        self.assertContains(page, 'data-remote-enrollment-enabled="false"')
        self.assertContains(page, service.REMOTE_ENROLLMENT_DISABLED)
        self.assertContains(page, "Use terminal sensor manually")
        report = io.StringIO()
        call_command("check_fingerprint_slots", device_id=self.b.pk, stdout=report)
        self.assertIn("Remote fingerprint enrollment: Disabled", report.getvalue())
        self.assertEqual(self.action(run, "manual")["state"], "manual")
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "capture" for call in terminal.calls))
        terminal.templates[1, self.slot] = RAW_TEST_TEMPLATE
        self.assertTrue(self.action(run, "read")["saved"])

    def test_admin_can_toggle_remote_enrollment_independently_after_dialog_opens(self):
        add_url = reverse("admin:attendance_device_add")
        add_page = self.client.get(add_url)
        self.assertContains(add_page, "Enable Remote Fingerprint Enrollment")
        checkbox = add_page.context["adminform"].form["remote_enrollment_enabled"]
        self.assertTrue(checkbox.value())
        self.assertIn("checked", str(checkbox))
        self.assertTrue(self.b.remote_enrollment_enabled)

        run_b = self.save_and_enroll()
        link_a = DeviceEnrollment.objects.create(
            employee=run_b.enrollment.employee, device=self.a, user_id=run_b.pin,
        )
        run_a = FingerprintCapture.objects.create(operator=self.operator, enrollment=link_a, pin=run_b.pin)
        capture_url = reverse("fingerprint_capture", args=[run_b.pk])
        self.assertContains(self.client.get(capture_url), 'data-remote-enrollment-enabled="true"')

        change_url = reverse("admin:attendance_device_change", args=[self.b.pk])
        values = {"name": self.b.name, "ip": self.b.ip, "password": self.b.password, "branch": self.branch.pk}
        self.reader.is_staff = True
        self.reader.save(update_fields=["is_staff"])
        self.client.force_login(self.reader)
        self.assertEqual(self.client.post(change_url, values).status_code, 403)
        self.assertTrue(Device.objects.get(pk=self.b.pk).remote_enrollment_enabled)
        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(change_url, values).status_code, 302)
        self.assertFalse(Device.objects.get(pk=self.b.pk).remote_enrollment_enabled)
        self.assertFalse(self.action(run_b, "start")["remote_enrollment_enabled"])
        self.assertEqual(self.terminals[self.b.pk].calls, [])
        inherited = self.action(run_a, "start")
        self.assertTrue(inherited["saved"])
        self.assertEqual(inherited["mapping_mode"], "Global")

        self.assertEqual(self.client.post(change_url, {**values, "remote_enrollment_enabled": "on"}).status_code, 302)
        self.assertTrue(self.client.get(capture_url, {"status": 1}).json()["remote_enrollment_enabled"])
        custom = self.action(run_b, "start")
        self.assertTrue(custom["saved"])
        self.assertEqual(custom["mapping_mode"], "Custom")
        self.assertEqual(set(FingerprintTemplate.objects.values_list("enrollment__device_id", flat=True)),
                         {self.a.pk, self.b.pk})

    def test_start_reports_database_mapping_problems_without_contacting_terminal(self):
        run = self.save_and_enroll()
        invalid_number = dict(self.mapping, left_thumb=True)
        duplicate = dict(self.mapping, left_thumb=self.mapping["right_index"])
        missing_finger = {key: slot for key, slot in self.mapping.items() if key != self.finger}
        for slots, reason in (
            ({}, "No verified slot for Right index"),
            (duplicate, "Duplicate slot"),
            (invalid_number, "integer slot from 0 through 9"),
            (missing_finger, "No verified slot for Right index"),
        ):
            with self.subTest(reason=reason):
                Device.objects.filter(pk=self.b.pk).update(finger_slot_map=slots)
                result = self.action(run, "start")
                self.assertIn(reason, result["message"])
        self.assertEqual(self.terminals[self.b.pk].calls, [])
        self.assertIsNone(FingerprintCapture.objects.get(pk=run.pk).slot)

    def test_admin_mapping_validation_and_resume_same_capture(self):
        run = self.save_and_enroll()
        capture_url = reverse("fingerprint_capture", args=[run.pk])
        setup_url = reverse("admin:attendance_device_finger_slots", args=[self.b.pk])
        options = f"?capture={run.pk}&finger={self.finger}"
        Device.objects.filter(pk=self.b.pk).update(finger_slot_map={})
        page = self.client.get(capture_url)
        self.assertContains(page, 'data-mapping-ready="false"')
        self.assertContains(page, setup_url)
        self.assertContains(page, "Custom configuration")
        self.assertContains(self.client.get(reverse("admin:attendance_device_change", args=[self.b.pk])),
                            "Manage Custom Configuration")
        duplicate = dict(self.mapping, left_thumb=self.mapping["right_index"])
        rejected = self.client.post(setup_url + options, {"action": "save", **duplicate})
        self.assertContains(rejected, "Duplicate slot")
        self.b.refresh_from_db()
        self.assertFalse(self.b.finger_slot_map)
        saved = self.client.post(setup_url + options, {"action": "save", self.finger: self.slot})
        self.assertRedirects(saved, capture_url + f"?finger={self.finger}")
        resumed = self.client.get(saved.url)
        self.assertContains(resumed, 'data-mapping-ready="true"')
        self.assertEqual(resumed.context["selected_finger"], self.finger)
        self.assertEqual(resumed.context["run"].enrollment_id, run.enrollment_id)
        self.b.refresh_from_db()
        self.assertEqual(self.b.finger_slot_map, {self.finger: self.slot})
        GlobalFingerSlotConfiguration.objects.update(slots={self.finger: (self.slot + 1) % 10})
        result = self.action(run, "start")
        self.assertTrue(result["registered"] and result["saved"])
        self.assertIn(("capture", 1, "0012", self.slot), self.terminals[self.b.pk].calls)
        self.assertEqual(Employee.objects.count(), 1)
        self.assertEqual(DeviceEnrollment.objects.count(), 1)
        self.assertEqual(self.terminals[self.a.pk].calls, [])

    def test_admin_prefills_saved_custom_map_and_checks_device_change_permission(self):
        setup_url = reverse("admin:attendance_device_finger_slots", args=[self.b.pk])
        self.assertEqual(self.client.get(setup_url).context["form"].initial, self.mapping)
        self.reader.is_staff = True
        self.reader.save(update_fields=["is_staff"])
        self.client.force_login(self.reader)
        self.assertEqual(self.client.get(setup_url).status_code, 403)
        self.assertEqual(self.client.post(setup_url, self.mapping).status_code, 403)

    def test_global_change_during_manual_enrollment_keeps_reserved_slot(self):
        run = self.save_and_enroll(device=self.a)
        prepared = self.action(run, "manual")
        self.assertEqual((prepared["state"], prepared["slot"]), ("manual", self.slot))
        GlobalFingerSlotConfiguration.objects.update(slots={self.finger: 0})
        self.terminals[self.a.pk].templates[1, self.slot] = RAW_TEST_TEMPLATE
        self.assertTrue(self.action(run, "read")["saved"])
        self.assertEqual(FingerprintTemplate.objects.get().slot, self.slot)
        self.assertIn(("read", 1, self.slot), self.terminals[self.a.pk].calls)

    def test_enrollment_operator_can_use_global_mapping_without_editing_permissions(self):
        run = self.save_and_enroll(device=self.a)
        self.reader.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="attendance", codename__in=("view_employee", "view_deviceenrollment", "enroll_fingerprint"),
        ))
        FingerprintCapture.objects.filter(pk=run.pk).update(operator=self.reader)
        self.client.force_login(self.reader)
        page = self.client.get(reverse("fingerprint_capture", args=[run.pk]))
        self.assertContains(page, "Global configuration")
        self.assertNotContains(page, "data-slot-setup")
        self.assertTrue(self.action(run, "start")["saved"])

    def test_new_attempt_cannot_reassign_an_existing_slot_to_another_finger(self):
        first = self.save_and_enroll(device=self.a)
        self.assertTrue(self.action(first, "start")["saved"])
        template = FingerprintTemplate.objects.get()
        ciphertext = bytes(template.ciphertext)
        GlobalFingerSlotConfiguration.objects.update(slots={"left_thumb": self.slot})
        second = FingerprintCapture.objects.create(operator=self.operator, enrollment=first.enrollment, pin=first.pin)
        self.terminals[self.a.pk].calls.clear()
        response = self.action(second, "start", finger="left_thumb", replace="on")
        self.assertEqual(response["message"], service.SLOT_CONFLICT)
        self.assertFalse(response["saved"])
        self.assertEqual(self.terminals[self.a.pk].calls, [])
        template.refresh_from_db()
        self.assertEqual((template.finger, template.slot, bytes(template.ciphertext)), (self.finger, self.slot, ciphertext))

    def test_start_reports_each_configuration_failure_before_touching_the_terminal(self):
        run = self.save_and_enroll()
        for value, message in (
            (None, "ATTENDANCE_FINGERPRINT_KEY is missing"),
            ("", "ATTENDANCE_FINGERPRINT_KEY is empty"),
            ("invalid!not-base64", "ATTENDANCE_FINGERPRINT_KEY is not valid Base64"),
            ("YQ==", "ATTENDANCE_FINGERPRINT_KEY must decode to exactly 32 bytes"),
        ):
            with self.subTest(message=message), patch.dict(os.environ), patch.object(
                config, "windows_user_key", return_value=None,
            ):
                if value is None:
                    os.environ.pop(config.KEY_NAME, None)
                else:
                    os.environ[config.KEY_NAME] = value
                result = self.action(run, "start")
                self.assertEqual(result["state"], "error")
                self.assertIn(message, result["message"])
                if value:
                    self.assertNotIn(value, result["message"])
        with patch.object(config, "encryption_dependency", side_effect=ImportError("private library message")):
            result = self.action(run, "start")
            self.assertIn("unavailable in Django’s Python", result["message"])
            self.assertNotIn("private library message", result["message"])
        self.assertEqual(self.terminals[self.b.pk].calls, [])
        self.assertFalse(FingerprintTemplate.objects.exists())

    def test_start_and_diagnostic_read_the_saved_windows_key_when_not_inherited(self):
        run = self.save_and_enroll()
        secret = os.environ[config.KEY_NAME]
        report = io.StringIO()
        with patch.dict(os.environ), patch.object(config, "windows_user_key", return_value=secret):
            os.environ.pop(config.KEY_NAME)
            call_command("check_fingerprint_config", stdout=report)
            self.assertTrue(self.action(run, "start")["saved"])
        self.assertIn("Windows current-user environment", report.getvalue())
        self.assertIn("Valid (32 bytes)", report.getvalue())
        self.assertNotIn(secret, report.getvalue())

    def test_existing_ciphertext_requires_the_original_key(self):
        run = self.save_and_enroll()
        service.update(run, finger=self.finger, slot=self.slot, verified=True)
        cipher, _ = service.template_key()
        service.store_template(run, RAW_TEST_TEMPLATE, cipher)
        saved = FingerprintTemplate.objects.get()
        ciphertext = bytes(saved.ciphertext)
        service.update(run, state=service.State.READY, verified=False)
        with patch.dict(os.environ), patch.object(config, "windows_user_key", return_value=None):
            os.environ.pop(config.KEY_NAME)
            result = self.action(run, "start")
            self.assertIn("Restore the original key from your secure backup", result["message"])
        other_key = base64.urlsafe_b64encode(b"z" * 32).decode()
        with patch.dict(os.environ, {config.KEY_NAME: other_key}):
            result = self.action(run, "start")
            self.assertIn("Restore the original key", result["message"])
            with self.assertRaises(CommandError) as error:
                call_command("check_fingerprint_config", stdout=io.StringIO())
            self.assertNotIn(other_key, str(error.exception))
        saved.refresh_from_db()
        self.assertEqual(bytes(saved.ciphertext), ciphertext)
        self.assertEqual(self.terminals[self.b.pk].calls, [])
        report = io.StringIO()
        call_command("check_fingerprint_config", stdout=report)
        self.assertIn("Key verified against one saved template", report.getvalue())

    def test_slot_inspection_reports_only_exact_uid_and_slot_numbers(self):
        terminal = self.terminals[self.b.pk]
        terminal.users[7] = RosterUser(7, "0012", "Synthetic Employee")
        terminal.templates[7, self.slot] = RAW_TEST_TEMPLATE
        terminal.templates[8, 0] = b"unrelated fixture"
        output = io.StringIO()
        with patch("attendance.management.commands.fingerprint_slots.PyzkFingerprintAdapter", side_effect=self.connect):
            call_command("fingerprint_slots", device_id=self.b.pk, user_id="0012", stdout=output)
        self.assertEqual(output.getvalue(), f"Internal UID: 7\nOccupied slots: {self.slot}\n")
        self.assertFalse(FingerprintTemplate.objects.exists())

    def test_timeout_cancellation_exclusive_lock_and_permissions(self):
        run = self.save_and_enroll()
        terminal = self.terminals[self.b.pk]
        with exclusive_device(self.b.pk):
            self.assertEqual(self.action(run, "start")["label"], "Device busy")
        self.assertEqual(terminal.calls, [])

        def timeout(check_cancelled):
            raise TimeoutError

        terminal.capture_behavior = timeout
        result = self.action(run, "start")
        self.assertEqual(result["state"], "timeout")
        self.assertEqual(terminal.calls[-1], "close")
        self.assertEqual(Employee.objects.count(), 1)

        def cancel(check_cancelled):
            self.action(run, "cancel")
            self.assertTrue(check_cancelled())
            raise CaptureCancelled

        terminal.capture_behavior = cancel
        result = self.action(run, "start")
        self.assertEqual(result["state"], "cancelled")
        self.assertFalse(FingerprintTemplate.objects.exists())
        self.assertEqual(terminal.calls[-1], "close")
        self.client.force_login(self.reader)
        self.assertEqual(self.client.post(reverse("fingerprint_capture", args=[run.pk]),
                                          {"action": "read"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("fingerprint_connection", args=[self.b.pk]),
                                          {"branch": self.branch.pk}).status_code, 403)

    def test_orphaned_attempt_keeps_reservation_until_terminal_confirms_recovery(self):
        owner = self.save_and_enroll()
        FingerprintCapture.objects.filter(pk=owner.pk).update(
            state=service.State.WAITING, finger=self.finger, slot=self.slot, slot_approved=True,
        )
        second_employee = Employee.objects.create(first_name="Second fixture")
        link = DeviceEnrollment.objects.create(employee=second_employee, device=self.b, user_id="2026")
        draft = FingerprintCapture.objects.create(enrollment=link, operator=self.operator, pin="2026")
        terminal = self.terminals[self.b.pk]
        with patch.object(terminal, "restore_verification", return_value=False):
            self.assertEqual(self.action(owner, "cancel")["message"], service.RECOVERY_REQUIRED)
            self.assertEqual(self.action(draft, "start")["label"], "Device busy")
        owner.refresh_from_db()
        self.assertEqual(owner.state, service.State.WAITING)
        self.assertEqual(self.action(owner, "cancel")["state"], "cancelled")
        self.assertEqual(self.action(draft, "start")["state"], "saved")

    def test_other_operator_needs_device_permission_to_review_blocking_attempt(self):
        owner = self.save_and_enroll()
        FingerprintCapture.objects.filter(pk=owner.pk).update(state=service.State.MANUAL)
        self.reader.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="attendance",
            codename__in=("view_employee", "view_deviceenrollment", "enroll_fingerprint"),
        ))
        draft = FingerprintCapture.objects.create(enrollment=owner.enrollment, operator=self.reader, pin=owner.pin)
        self.client.force_login(self.reader)
        result = self.action(draft, "start")
        self.assertEqual(result["label"], "Device busy")
        self.assertIsNone(result["blocker"])
        self.assertEqual(self.client.post(reverse("fingerprint_capture", args=[owner.pk]),
                                          {"action": "cancel"}).status_code, 404)

    def test_remote_rejection_is_explicit_and_does_not_reserve_manual_enrollment(self):
        run = self.save_and_enroll()
        terminal = self.terminals[self.b.pk]
        reason = "The terminal rejected pyzk's STARTENROLL command."
        with patch.object(terminal, "capture", side_effect=UnsupportedCapture(reason)):
            result = self.action(run, "start")
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["message"], reason)
        self.assertFalse(service.terminal_attempts(self.b.pk).exists())

    def test_pyzk_adapter_enables_sensor_and_waits_for_start_acknowledgement(self):
        connection = Mock()
        connection.tcp = True
        socket = connection._ZK__sock
        connection.enable_device.return_value = True
        started = Mock()

        def enroll(**values):
            started.assert_not_called()
            connection._ZK__sock.settimeout(60)
            started.assert_called_once_with()
            return True

        connection.enroll_user.side_effect = enroll
        with patch("attendance.fingerprint_device._connect_to_device", return_value=connection):
            adapter = PyzkFingerprintAdapter(self.b)
        self.assertTrue(adapter.capture(19, "2026", 3, lambda: False, on_started=started))
        connection.enable_device.assert_called_once_with()
        connection.enroll_user.assert_called_once_with(uid=19, user_id="2026", temp_id=3)
        connection.cancel_capture.assert_called_once_with()
        connection.verify_user.assert_called_once_with()
        self.assertIs(connection._ZK__sock, socket)
