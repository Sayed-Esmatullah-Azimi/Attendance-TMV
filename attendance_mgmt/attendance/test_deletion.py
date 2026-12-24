from unittest.mock import patch
from datetime import time

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .deletion import delete_local_record
from .models import (
    AutoFetchDeviceLog, AutoFetchLog, AutoFetchSchedule, Branch, BranchAssignment,
    Department, Device, DeviceEnrollment, Employee,
    EmployeeExchange, EmployeeTransfer, FingerprintCapture, FingerprintTemplate,
    TerminalRoleEvent,
)


class UnifiedDeletionTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="delete-admin")
        self.client.force_login(self.admin)
        self.branch = Branch.objects.create(branch_name="Delete branch")
        self.parent = Department.objects.create(department_name="Parent", branch=self.branch)
        self.child = Department.objects.create(department_name="Child", branch=self.branch,
                                               parent_department=self.parent)
        self.employee = Employee.objects.create(first_name="Delete", last_name="Person",
                                                branch=self.branch, department=self.child)
        self.device = Device.objects.create(name="Delete device", ip="192.0.2.50", password="0",
                                            branch=self.branch)

    def test_department_deletion_moves_children_and_members_without_orphan_group(self):
        peer = Employee.objects.create(first_name="Peer", branch=self.branch, department=self.parent)
        url = reverse("delete_department", args=[self.parent.pk])
        self.assertEqual(self.client.get(url).json()["counts"]["subdepartments moved"], 1)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.child.refresh_from_db()
        peer.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertIsNone(self.child.parent_department_id)
        self.assertIsNone(peer.department_id)
        self.assertEqual(self.employee.department_id, self.child.pk)
        self.assertNotContains(self.client.get(reverse("departments")), "Missing or mismatched department")

    def test_branch_deletion_detaches_independent_records_and_removes_membership(self):
        BranchAssignment.objects.get_or_create(employee=self.employee, device=self.device)
        self.assertEqual(self.client.post(reverse("delete_branch", args=[self.branch.pk])).status_code, 302)
        for record in (self.parent, self.child, self.employee, self.device):
            record.refresh_from_db()
            self.assertIsNone(record.branch_id)
        self.assertFalse(BranchAssignment.objects.exists())

    def test_employee_deletion_keeps_device_and_role_history(self):
        link = DeviceEnrollment.objects.create(employee=self.employee, device=self.device, user_id="50")
        BranchAssignment.objects.get_or_create(employee=self.employee, device=self.device)
        FingerprintTemplate.objects.create(enrollment=link, slot=0, finger="left_thumb",
                                           captured_at=timezone.now(), ciphertext=b"fingerprint")
        FingerprintCapture.objects.create(enrollment=link, operator=self.admin, pin="50")
        event = TerminalRoleEvent.objects.create(employee_id=self.employee.pk, device_id=self.device.pk,
                                                 role="user", result="Saved")
        self.assertEqual(self.client.post(reverse("delete_employee", args=[self.employee.pk])).status_code, 302)
        self.assertTrue(Device.objects.filter(pk=self.device.pk).exists())
        self.assertFalse(DeviceEnrollment.all_objects.exists())
        self.assertFalse(FingerprintTemplate.objects.exists())
        self.assertFalse(FingerprintCapture.objects.exists())
        self.assertFalse(BranchAssignment.objects.exists())
        self.assertTrue(TerminalRoleEvent.objects.filter(pk=event.pk).exists())

    def test_device_deletion_keeps_employee_and_started_transfer_history(self):
        link = DeviceEnrollment.objects.create(employee=self.employee, device=self.device, user_id="50")
        FingerprintTemplate.objects.create(enrollment=link, slot=0, finger="left_thumb",
                                           captured_at=timezone.now(), ciphertext=b"fingerprint")
        exchange = EmployeeExchange.objects.create(operator=self.admin, source=self.device)
        history = EmployeeTransfer.objects.create(source=self.device, destination=self.device,
                                                  operator=self.admin, operation="copy", identities="x",
                                                  started=timezone.now())
        self.assertEqual(self.client.post(reverse("delete_device", args=[self.device.pk])).status_code, 302)
        self.assertTrue(Employee.objects.filter(pk=self.employee.pk).exists())
        self.assertFalse(DeviceEnrollment.all_objects.exists())
        self.assertFalse(FingerprintTemplate.objects.exists())
        exchange.refresh_from_db()
        history.refresh_from_db()
        self.assertIsNone(exchange.source_id)
        self.assertIsNone(history.source_id)
        self.assertIsNone(history.destination_id)
        self.assertEqual(self.client.get(reverse("transfer_details", args=[history.pk])).status_code, 200)

    def test_assignment_deletion_removes_its_owned_fingerprint(self):
        link = DeviceEnrollment.objects.create(employee=self.employee, device=self.device, user_id="50")
        FingerprintTemplate.objects.create(enrollment=link, slot=0, finger="left_thumb",
                                           captured_at=timezone.now(), ciphertext=b"fingerprint")
        url = reverse("remove_enrollment", args=[self.employee.pk, link.pk])
        self.assertEqual(self.client.get(url).json()["counts"]["fingerprints removed"], 1)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(FingerprintTemplate.objects.exists())
        self.assertTrue(Employee.objects.filter(pk=self.employee.pk).exists())
        self.assertTrue(Device.objects.filter(pk=self.device.pk).exists())

    def test_fingerprint_delete_removes_only_selected_local_template(self):
        link = DeviceEnrollment.objects.create(employee=self.employee, device=self.device, user_id="50")
        selected = FingerprintTemplate.objects.create(enrollment=link, slot=0, finger="left_thumb",
                                                      captured_at=timezone.now(), ciphertext=b"first")
        other = FingerprintTemplate.objects.create(enrollment=link, slot=1, finger="left_index",
                                                   captured_at=timezone.now(), ciphertext=b"second")
        url = reverse("delete_fingerprint_record", args=[self.employee.pk, selected.pk])
        self.assertIn("Left thumb", self.client.get(url).json()["label"])
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(FingerprintTemplate.objects.filter(pk=selected.pk).exists())
        self.assertTrue(FingerprintTemplate.objects.filter(pk=other.pk).exists())
        self.assertTrue(DeviceEnrollment.all_objects.filter(pk=link.pk).exists())

    def test_schedule_deletion_retains_attendance_fetch_history(self):
        schedule = AutoFetchSchedule.objects.create(name="Old schedule", start_time=time(8), end_time=time(9))
        run = AutoFetchLog.objects.create(schedule=schedule, started_at=timezone.now(), status="success")
        device_log = AutoFetchDeviceLog.objects.create(
            run_log=run, schedule=schedule, device=self.device, device_name_snapshot=self.device.name,
            device_ip_snapshot=self.device.ip, action_type="fetch", started_at=timezone.now(), status="success",
        )
        delete_local_record(schedule)
        run.refresh_from_db()
        device_log.refresh_from_db()
        self.assertIsNone(run.schedule_id)
        self.assertIsNone(device_log.schedule_id)
        self.assertEqual(device_log.device_id, self.device.pk)

    def test_failure_rolls_back_membership_removal(self):
        BranchAssignment.objects.get_or_create(employee=self.employee, device=self.device)
        with patch.object(Branch, "delete", side_effect=DatabaseError("failure")):
            with self.assertRaises(DatabaseError):
                delete_local_record(self.branch)
        self.assertTrue(Branch.objects.filter(pk=self.branch.pk).exists())
        self.assertEqual(BranchAssignment.objects.count(), 1)

    def test_admin_user_delete_uses_shared_endpoint_and_preserves_capture(self):
        operator = get_user_model().objects.create_user(username="former-operator", is_staff=True)
        link = DeviceEnrollment.objects.create(employee=self.employee, device=self.device, user_id="50")
        capture = FingerprintCapture.objects.create(enrollment=link, operator=operator, pin="50")
        url = reverse("admin:auth_user_delete", args=[operator.pk])
        self.assertEqual(self.client.get(url).json()["label"], operator.username)
        self.assertEqual(self.client.post(url).status_code, 302)
        capture.refresh_from_db()
        self.assertIsNone(capture.operator_id)

    def test_admin_bulk_delete_uses_shared_service(self):
        group = Group.objects.create(name="Temporary group")
        url = reverse("admin:auth_group_changelist")
        response = self.client.post(url, {"action": "delete_selected", "_selected_action": [group.pk],
                                          "index": "0"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Group.objects.filter(pk=group.pk).exists())
