from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from zk.user import User

from .fingerprint_device import PyzkFingerprintAdapter, exclusive_device
from .fingerprint_service import verified_user
from .models import (
    Department, DeviceEnrollment, FingerprintCapture, RoleSyncSettings, TerminalOperator, TerminalProfile,
    TerminalRoleEvent,
)
from .role_sync import credentials, poll
from .test_transfer import TerminalCase


class ReconciliationTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.row = DeviceEnrollment.objects.get()
        self.employee = self.row.employee
        self.employee.department = Department.objects.create(branch=self.branch, department_name="Teaching")
        self.employee.save()
        self.local = TerminalProfile.objects.create(employee=self.employee, user_id="181")
        self.url = reverse("sync_employee_role", args=[self.employee.pk])

    def assign_peer(self):
        self.second.people[5] = User(5, str(self.employee), 0, user_id="181")
        return DeviceEnrollment.objects.create(employee=self.employee, device=self.target, uid=5, user_id="181")

    def change(self, role):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("edit_employee", args=[self.employee.pk]), {
                "role": role, "name": str(self.employee), "user_id": "181", "verification_mode": "fingerprint",
                "branch": self.branch.pk, "department": self.employee.department_id,
            })
            self.assertEqual(response.status_code, 302)
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, role)

    def decide(self, action, **extra):
        return self.client.post(self.url, {
            "role": self.local.role, "enrollments": self.row.pk,
            "event": self.row.role_events.first().pk, "decision": action, **extra,
        }).status_code

    def test_after_commit_independent_retry_and_preservation(self):
        peer = self.assign_peer()
        call_command("sync_terminal_roles", "--once")
        before = credentials(self.first.people[81]), self.first.slots.copy(), self.first.logs.copy()
        self.second.offline = True
        self.change("supervisor")
        self.assertEqual(self.first.people[81].privilege, 14)
        self.assertEqual(self.row.role_events.first().operator, self.operator)
        self.assertEqual(peer.role_events.first().result, "Offline")
        self.assertEqual(before, (credentials(self.first.people[81]), self.first.slots, self.first.logs))
        self.second.offline = False
        poll()
        self.assertEqual(self.second.people[5].privilege, 14)
        count = TerminalRoleEvent.objects.count()
        poll()
        self.assertEqual(TerminalRoleEvent.objects.count(), count)
        self.assertEqual((self.first.registrations, self.second.registrations), (1, 1))

    def test_approved_device_import_stays_local(self):
        peer = self.assign_peer()
        poll()
        self.assertEqual(self.decide("trust"), 302)
        self.first.people[81].privilege = 14
        poll()
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "supervisor")
        event = self.row.role_events.first()
        self.assertEqual((event.source, event.operator, event.approved_by), ("Device", None, self.operator))
        self.assertEqual((event.previous_privilege, event.privilege), (0, 14))
        self.assertEqual(peer.role_events.first().result, "Conflict")
        self.assertEqual(self.second.registrations, 0)
        self.assertFalse(TerminalOperator.objects.exists())
        self.first.people[81].privilege = 0
        poll()
        self.assertEqual(self.row.role_events.first().result, "Synchronized")
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "user")

    def test_explicit_propagation_only(self):
        self.assign_peer()
        poll()
        self.first.people[81].privilege = 14
        poll()
        self.assertEqual(self.row.role_events.first().result, "Conflict")
        self.assertEqual(self.second.registrations, 0)
        self.assertEqual(self.decide("device", propagate="yes"), 302)
        self.assertEqual(self.second.people[5].privilege, 14)
        self.assertEqual(self.first.registrations, 0)

    def test_divergence_stale_review_and_resolution(self):
        poll()
        self.first.people[81].privilege = 14
        self.local.role = "manager"
        self.local.save()
        poll()
        self.assertEqual(self.row.role_events.first().result, "Conflict")
        self.first.people[81].privilege = 0
        self.assertEqual(self.decide("device"), 403)
        self.first.people[81].privilege = 14
        self.first.people[82] = User(82, "Backup", 14, user_id="182")
        self.assertEqual(self.decide("django"), 302)
        self.assertEqual(self.first.people[81].privilege, 0)
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "manager")

    def test_same_change_no_write(self):
        poll()
        self.first.people[81].privilege = 14
        self.change("supervisor")
        self.assertEqual(self.row.role_events.first().result, "Synchronized")
        self.assertFalse(self.first.registrations)

    def test_unsupported_and_missing(self):
        poll()
        self.first.people[81].privilege = 6
        poll()
        self.assertEqual(self.row.role_events.first().result, "Unsupported")
        del self.first.people[81]
        poll()
        self.assertEqual(self.row.role_events.first().result, "Failed")
        self.assertTrue(DeviceEnrollment.objects.filter(pk=self.row.pk).exists())
        self.assertEqual((self.first.registrations, self.first.removals), (0, 0))

    def test_revoked_permission_blocks_retry(self):
        poll()
        self.first.offline = True
        self.change("supervisor")
        self.operator.is_active = False
        self.operator.save()
        self.first.offline = False
        poll()
        self.assertEqual(self.first.registrations, 0)

    def test_busy_poll_does_not_replace_conflict(self):
        poll()
        self.first.people[81].privilege = 14
        poll()
        event = self.row.role_events.first()
        with exclusive_device(self.source.pk):
            poll()
        self.assertEqual(self.row.role_events.first(), event)

    def test_linked_account_and_revoked_import(self):
        poll()
        self.assertEqual(self.decide("trust"), 302)
        self.assertEqual(self.decide("revoke"), 302)
        self.first.people[81].privilege = 14
        poll()
        self.assertEqual(self.row.role_events.first().result, "Conflict")
        self.first.people[81].privilege = 0
        poll()
        self.assertEqual(self.decide("trust"), 302)
        account = get_user_model().objects.create_user(username="restricted")
        TerminalOperator.objects.create(profile=self.local, operator=account)
        self.first.people[81].privilege = 14
        poll()
        self.assertEqual(self.decide("device"), 403)
        self.local.refresh_from_db()
        account.refresh_from_db()
        self.assertEqual(self.local.role, "user")
        self.assertFalse(account.is_staff or account.is_superuser)

    def test_replacement_device_cannot_inherit_approval(self):
        poll()
        self.assertEqual(self.decide("trust"), 302)
        self.first.serial = "replacement"
        self.first.people[81].privilege = 14
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "user")
        self.assertEqual(self.row.role_events.first().result, "Failed")
        self.assertEqual(self.first.registrations, 0)

    def test_initial_disagreement_requires_review_even_with_backup(self):
        self.first.people[81].privilege = 14
        self.first.people[82] = User(82, "Backup", 14, user_id="182")
        self.client.post(self.url, {"role": "user", "enrollments": self.row.pk})
        poll()
        poll()
        self.assertEqual(self.row.role_events.get().result, "Conflict")
        self.assertEqual(self.first.registrations, 0)

    def test_detail_status_and_revision(self):
        poll()
        details = reverse("employee_details", args=[self.employee.pk])
        device = reverse("device_details", args=[self.source.pk])
        revision = self.client.get(details, {"role_revision": 1}).json()
        with exclusive_device(f"role-sync-{self.source.pk}"):
            self.assertContains(self.client.get(device), "Synchronizing")
        self.first.people[81].privilege = 14
        poll()
        self.assertNotEqual(revision, self.client.get(details, {"role_revision": 1}).json())
        self.assertContains(self.client.get(details), "Resolve conflict")
        self.assertContains(self.client.get(device), "Conflict")

    def test_default_baseline_and_automatic_downgrade(self):
        config = RoleSyncSettings.current()
        self.assertTrue(config.enabled and config.inbound and config.outbound and config.retry)
        self.assertEqual(config.interval, 60)
        self.local.role = "supervisor"
        self.local.save()
        self.first.people[81].privilege = 14
        poll()
        self.assertTrue(self.row.role_events.get().terminal)
        self.first.people[81].privilege = 0
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "user")
        self.assertEqual(self.row.role_events.first().source, "Device")
        self.assertEqual(self.first.registrations, 0)
        self.first.people[81].privilege = 14
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "user")
        self.assertEqual(self.row.role_events.first().result, "Conflict")

    def test_fresh_registration_establishes_baseline(self):
        self.add_employee(82)
        row = DeviceEnrollment.objects.get(uid=82)
        profile = TerminalProfile.objects.create(employee=row.employee, user_id=row.user_id, role="supervisor")
        del self.first.people[82]
        row.uid = None
        row.save()
        run = FingerprintCapture.objects.create(enrollment=row, operator=self.operator, pin=row.user_id)
        uid = verified_user(run, PyzkFingerprintAdapter(self.source), True)
        self.assertTrue(row.role_events.get().terminal)
        self.first.people[uid].privilege = 0
        poll()
        profile.refresh_from_db()
        self.assertEqual(profile.role, "user")

    def test_one_click_all_assignments(self):
        peer = self.assign_peer()
        page = self.client.get(reverse("employee_details", args=[self.employee.pk]))
        self.assertContains(page, "Sync Now")
        self.assertNotContains(page, "Allow device import")
        self.assertNotContains(page, 'type="checkbox" name="enrollments"')
        response = self.client.post(self.url, {"role": "user"})
        self.assertEqual(response.status_code, 302)
        for row in (peer, self.row):
            self.assertEqual(row.role_events.get().result, "Synchronized")

    def test_disabled_directions_and_master(self):
        config = RoleSyncSettings.current()
        config.enabled = False
        config.save()
        self.change("supervisor")
        poll()
        self.assertEqual(self.row.role_events.get().result, "Pending")
        config.enabled = True
        config.outbound = False
        config.save()
        poll()
        self.assertEqual(self.first.registrations, 0)
        config.outbound = True
        config.inbound = False
        config.save()
        poll()
        self.assertEqual(self.first.people[81].privilege, 14)
        self.first.people[81].privilege = 0
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "supervisor")
        config.inbound = True
        config.save()
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "user")

    def test_retry_opt_out_and_recovery(self):
        poll()
        self.first.offline = True
        self.change("supervisor")
        RoleSyncSettings.objects.update(retry=False)
        self.first.offline = False
        with patch.object(self.first, "get_users", wraps=self.first.get_users) as roster:
            poll()
            roster.assert_not_called()
        RoleSyncSettings.objects.update(retry=True)
        poll()
        self.assertEqual(self.first.people[81].privilege, 14)
        self.row.role_import_disabled = True
        self.row.save()
        self.first.people[81].privilege = 0
        poll()
        self.local.refresh_from_db()
        self.assertEqual(self.local.role, "supervisor")

    def test_worker_lock_admin_interval_and_readback(self):
        config = RoleSyncSettings.current()
        url = reverse("admin:attendance_rolesyncsettings_change", args=[config.pk])
        self.assertContains(self.client.get(url), "Background worker status")
        response = self.client.post(url, {"enabled": "on", "inbound": "on", "outbound": "on",
                                          "retry": "on", "interval": 19})
        self.assertEqual(response.status_code, 302)
        config.refresh_from_db()
        self.assertEqual(config.interval, 19)
        with exclusive_device("role-worker"):
            call_command("sync_terminal_roles", "--once")
        self.assertFalse(self.row.role_events.exists())
        self.first.offline = True
        call_command("sync_terminal_roles", "--once")
        config.refresh_from_db()
        self.assertIsNone(config.last_success)
        self.first.offline = False
        with patch("attendance.management.commands.sync_terminal_roles.time.sleep", side_effect=KeyboardInterrupt) as pause:
            with self.assertRaises(KeyboardInterrupt):
                call_command("sync_terminal_roles")
            self.assertAlmostEqual(pause.call_args.args[0], 19, delta=1)
        config.refresh_from_db()
        self.assertIsNotNone(config.last_success)
        self.assertEqual(config.worker_state, "Stopped")
