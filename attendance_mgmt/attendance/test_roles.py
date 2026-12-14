from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.urls import reverse
from zk.user import User

from . import roles
from .fingerprint_service import EnrollmentProblem, verified_user
from .fingerprint_device import PyzkFingerprintAdapter
from .models import (
    Department, DeviceEnrollment, Employee, FingerprintCapture, TerminalOperator, TerminalProfile, TerminalRoleEvent,
)
from .test_transfer import TerminalCase


class RoleTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.row = DeviceEnrollment.objects.get()
        self.employee = self.row.employee
        self.unit = Department.objects.create(branch=self.branch, department_name="Teaching")
        self.employee.department = self.unit
        self.employee.save()
        self.local = TerminalProfile.objects.create(employee=self.employee, user_id=self.row.user_id)
        self.url = reverse("sync_employee_role", args=[self.employee.pk])
        self.edit = reverse("edit_employee", args=[self.employee.pk])
        self.details = reverse("employee_details", args=[self.employee.pk])
        self.reader = get_user_model().objects.create_user(username="reader")

    def set_role(self, role):
        self.local.role = role
        self.local.save()

    def grant(self, *codes):
        self.reader.user_permissions.add(*Permission.objects.filter(content_type__app_label="attendance",
                                                                    codename__in=codes))
        self.client.force_login(self.reader)

    def sync(self, *rows):
        response = self.client.post(self.url, {"role": self.local.role, "enrollments": rows or [self.row.pk]})
        self.assertRedirects(response, self.details)
        return TerminalRoleEvent.objects.first()

    def edit_role(self, role, **extra):
        return self.client.post(self.edit, {"role": role, "name": str(self.employee), "user_id": "181",
                                "verification_mode": "fingerprint", "branch": self.branch.pk,
                                "department": self.unit.pk, **extra})

    def test_default_and_mapping(self):
        self.assertEqual(self.local.role, "user")
        self.assertEqual(self.client.get(reverse("add_employee")).context["form"]["role"].value(), "user")
        self.assertEqual(roles.PRIVILEGE, {"invalid": None, "user": 0, "enroller": 0, "manager": 0, "supervisor": 14})
        self.assertEqual(self.sync().result, "Synchronized")
        self.assertContains(self.client.get(self.details), "User (0)")

    def test_local_roles_never_promote(self):
        for role in ("manager", "enroller"):
            self.set_role(role)
            self.assertEqual(self.sync().result, "Local Only")
            self.assertEqual(self.first.people[81].privilege, 0)
        self.assertFalse(self.first.registrations)

    def test_invalid_blocks_credentials_capture_and_transfer(self):
        self.set_role("invalid")
        with patch("attendance.fingerprint_device._connect_to_device") as connect:
            self.assertEqual(self.sync().result, "Unsupported")
            self.assertEqual(self.edit_role("invalid", card_number="123").status_code, 200)
            run = FingerprintCapture.objects.create(operator=self.operator, enrollment=self.row, pin="181")
            response = self.client.post(reverse("fingerprint_capture", args=[run.pk]), {"action": "start"})
            self.assertIn("cannot disable physical attendance", response.json()["message"])
            connect.assert_not_called()
        self.assertEqual(self.preview("move")["counts"]["unsupported"], 1)
        self.assertIn(81, self.first.people)
        self.local.refresh_from_db()
        self.assertEqual(self.local.card_number, "")

    def test_unauthorized_escalation_and_sync(self):
        self.grant("view_employee", "change_employee", "view_deviceenrollment", "manage_terminal_roles")
        response = self.edit_role("supervisor")
        self.assertTrue(response.context["form"].errors.get("role"))
        self.assertEqual(self.client.post(self.url, {"role": "user", "enrollments": [self.row.pk]}).status_code, 403)
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "user")
        self.assertFalse(self.first.registrations)

    def test_edit_and_sync_preserve_credentials_and_record_history(self):
        self.assertRedirects(self.edit_role("supervisor"), self.details)
        self.local.refresh_from_db()
        change = TerminalRoleEvent.objects.get()
        self.assertEqual((change.previous_role, change.role, change.result), ("user", "supervisor", "Pending"))
        before = self.first.people[81]
        slots = self.first.slots.copy()
        event = self.sync()
        self.assertEqual((event.previous_privilege, event.privilege, event.result), (0, 14, "Synchronized"))
        self.assertEqual(event.operator, self.operator)
        self.assertEqual(self.first.slots, slots)
        after = self.first.people[81]
        for field in ("user_id", "uid", "card", "password", "group_id", "name"):
            self.assertEqual(getattr(before, field), getattr(after, field))
        self.assertNotIn(before.password, str(event.__dict__))
        self.assertContains(self.client.get(self.details), "Administrator (14)")
        self.assertEqual(self.sync().result, "Synchronized")
        self.assertEqual(self.first.registrations, 1)

    def test_unknown_privilege_and_unreadable_credential_fail_closed(self):
        self.first.people[81].privilege = 6
        self.assertEqual(self.sync().result, "Unsupported")
        self.first.people[81].privilege = 0
        self.first.people[81].password = "****"
        self.set_role("supervisor")
        self.assertEqual(self.sync().result, "Unsupported")
        self.assertFalse(self.first.registrations)

    def test_last_admin_and_authorized_downgrade(self):
        self.first.people[81].privilege = 14
        conflict = self.sync()
        self.assertIn("last terminal administrator", conflict.message)
        self.assertEqual(self.first.people[81].privilege, 14)
        self.first.people[90] = User(90, "Other admin", 14, user_id="432")
        self.client.post(self.url, {"role": "user", "enrollments": self.row.pk,
                                    "decision": "django", "event": conflict.pk})
        self.assertEqual(self.row.role_events.first().result, "Synchronized")
        self.assertEqual(self.first.people[81].privilege, 0)

    def test_mismatch_and_multiple_terminal_retry(self):
        self.set_role("supervisor")
        self.second.people[5] = User(5, str(self.employee), 0, user_id="181")
        other = DeviceEnrollment.objects.create(device=self.target, employee=self.employee, uid=5, user_id="181")
        self.second.offline = True
        with patch.object(self.first, "set_user"):
            self.sync(self.row.pk, other.pk)
        self.assertEqual(self.row.role_events.get().result, "Failed")
        self.assertEqual(other.role_events.get().result, "Offline")
        self.second.offline = False
        conflict = self.sync(other.pk)
        self.assertEqual(conflict.result, "Conflict")
        self.client.post(self.url, {"role": "supervisor", "enrollments": other.pk,
                                    "decision": "django", "event": conflict.pk})
        self.assertEqual(other.role_events.first().result, "Synchronized")
        self.assertEqual(self.second.people[5].privilege, 14)
        self.assertEqual(self.first.people[81].privilege, 0)

    def test_local_role_cannot_downgrade_or_transfer_an_existing_device_admin(self):
        self.set_role("manager")
        self.first.people[81].privilege = 14
        self.assertEqual(self.sync().result, "Conflict")
        self.assertEqual(self.preview()["counts"]["conflicts"], 1)
        self.assertEqual(self.first.people[81].privilege, 14)

    def test_manager_cannot_sync_outside_their_branch(self):
        self.set_role("manager")
        TerminalOperator.objects.create(operator=self.reader, profile=self.local)
        self.grant("view_employee", "view_deviceenrollment", "change_device", "sync_terminal_roles")
        employee = Employee.objects.create(first_name="Target", branch=self.branch, department=self.unit)
        other = DeviceEnrollment.objects.create(device=self.target, employee=employee, uid=5, user_id="182")
        response = self.client.post(reverse("sync_employee_role", args=[employee.pk]),
                                    {"role": "user", "enrollments": [other.pk]})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.second.registrations)

    def test_registration_reads_back_privilege(self):
        self.set_role("supervisor")
        self.first.people.clear()
        self.first.slots.clear()
        self.row.uid = None
        self.row.save()
        run = FingerprintCapture.objects.create(enrollment=self.row, operator=self.operator, pin="181")
        adapter = PyzkFingerprintAdapter(self.source)
        uid = verified_user(run, adapter, True)
        self.assertEqual(self.first.people[uid].privilege, 14)
        self.assertEqual(self.row.role_events.get().privilege, 14)
        self.first.people[uid].privilege = 0
        run.refresh_from_db()
        with self.assertRaisesRegex(EnrollmentProblem, "Privilege Mismatch"):
            verified_user(run, adapter, True)

    def test_card_registration_and_duplicate_guard(self):
        self.local.verification_mode = "card"
        self.local.card_number = "00042"
        self.local.save()
        self.first.people = {90: User(90, "Other", 0, user_id="300", card=42)}
        self.first.slots.clear()
        self.row.uid = None
        self.row.save()
        run = FingerprintCapture.objects.create(enrollment=self.row, operator=self.operator, pin="181")
        adapter = PyzkFingerprintAdapter(self.source)
        with self.assertRaisesRegex(EnrollmentProblem, "already registered"):
            verified_user(run, adapter, True)
        self.assertEqual(self.first.registrations, 0)
        self.first.people.clear()
        uid = verified_user(run, adapter, True)
        self.assertEqual(self.first.people[uid].card, 42)

    def test_enroller_scope_and_manager_log_scope(self):
        self.set_role("enroller")
        TerminalOperator.objects.create(operator=self.reader, profile=self.local)
        self.grant("view_employee", "change_employee", "add_employee", "view_autofetchdevicelog", "change_device")
        target = Employee.objects.create(first_name="Normal", branch=self.branch, department=self.unit)
        profile = TerminalProfile.objects.create(employee=target, user_id="121")
        self.assertEqual(self.client.get(reverse("edit_employee", args=[target.pk])).status_code, 200)
        profile.role = "supervisor"
        profile.save()
        self.assertEqual(self.client.get(reverse("edit_employee", args=[target.pk])).status_code, 403)
        self.assertEqual(self.client.get("/polls/").status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:attendance_device_changelist")).status_code, 403)
        self.set_role("manager")
        response = self.client.get("/polls/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["devices"]), [self.source])

    def test_disabled_backup_administrator_cannot_enable_demotion(self):
        self.first.people[81].privilege = 14
        self.add_employee(82)
        self.first.people[82].privilege = 14
        other = DeviceEnrollment.objects.get(uid=82)
        TerminalProfile.objects.create(employee=other.employee, role="invalid", user_id="182")
        self.assertIn("last terminal administrator", self.sync().message)
        self.assertEqual(self.first.people[81].privilege, 14)

    def test_supervisor_copy_and_move(self):
        self.first.people[81].privilege = 14
        self.set_role("supervisor")
        self.first.people[90] = User(90, "Other admin", 14, user_id="432")
        for operation in ("copy", "move"):
            self.preview(operation)
            self.assertEqual(self.finish()["counts"]["successful"], 1)
            self.assertEqual(self.second.people[1].privilege, 14)
        self.assertNotIn(81, self.first.people)
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "supervisor")

    def test_move_prevents_privilege_downgrade(self):
        self.first.people[81].privilege = 14
        self.first.people[90] = User(90, "Other admin", 14, user_id="432")
        self.set_role("supervisor")
        self.preview("move")
        write = self.second.set_user

        def wrong_privilege(**values):
            values["privilege"] = 0
            write(**values)

        with patch.object(self.second, "set_user", side_effect=wrong_privilege):
            self.assertEqual(self.finish()["counts"]["failed"], 1)
        self.assertIn(81, self.first.people)
        self.assertFalse(self.first.removals)

    def test_linked_user_is_restricted_and_not_granted_django_rights(self):
        TerminalOperator.objects.create(operator=self.reader, profile=self.local)
        self.grant("view_employee", "change_employee", "change_device", "view_deviceenrollment")
        for role in ("invalid", "user"):
            self.set_role(role)
            self.assertEqual(self.client.get(self.details).status_code, 403)
        self.set_role("manager")
        outsider = Employee.objects.create(first_name="Other", branch=self.target.branch, department=self.unit)
        self.assertEqual(self.client.get(reverse("employee_details", args=[outsider.pk])).status_code, 403)
        self.assertEqual(self.client.get(self.details).status_code, 200)
        self.assertEqual(self.edit_role("supervisor").status_code, 403)
        self.assertEqual(self.client.get(reverse("employee_transfer")).status_code, 403)
        self.set_role("supervisor")
        self.assertEqual(self.client.get(reverse("employee_transfer")).status_code, 403)
        self.reader.refresh_from_db()
        self.assertFalse(self.reader.is_staff or self.reader.is_superuser)

    def test_legacy_spelling(self):
        self.set_role("Suppervisor")
        migration = import_module("attendance.migrations.0017_terminal_roles")
        migration.normalize_supervisor(apps, connection.schema_editor())
        self.local.refresh_from_db()
        self.assertEqual(self.local.get_role_display(), "Supervisor")
        self.assertEqual(self.local.user_id, "181")
