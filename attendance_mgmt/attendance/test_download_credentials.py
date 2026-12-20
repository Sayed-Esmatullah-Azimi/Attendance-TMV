from itertools import product
from unittest.mock import patch

from django.urls import reverse
from zk.user import User

from . import download_picker, exchange_service
from .exchange_archive import unpack
from .fingerprint_service import template_key
from .models import Department, DeviceEnrollment, Employee, EmployeeExchange, FingerprintTemplate, TerminalArchive
from .test_transfer import TerminalCase


class CredentialDownloadTests(TerminalCase):
    def setUp(self):
        super().setUp()
        self.department = Department.objects.create(branch=self.branch, department_name="Credential fixtures")
        DeviceEnrollment.objects.all().delete()
        Employee.objects.all().delete()
        self.first.people.clear()
        self.first.slots.clear()
        self.enterContext(patch.object(exchange_service, "launch", side_effect=lambda job: exchange_service.run(job.pk)))
        self.backup = self.enterContext(patch.object(exchange_service, "backup_database", return_value="isolated.sqlite3"))

    def download(self):
        url = reverse("download_employees", args=[self.source.pk])
        roster = self.client.post(url, {"action": "employees"})
        self.assertEqual(roster.status_code, 200)
        data = roster.json()
        ticket = data["ticket"]
        self.addCleanup(download_picker.release, download_picker.validate(ticket, self.operator, self.source)["nonce"])
        self.assertNotContains(roster, "fixture-secret")
        response = self.client.post(url, dict(action="start", ticket=ticket,
                                              branch=self.branch.pk, department=self.department.pk, review="1"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotContains(response, "fixture-secret")
        return response.json()

    def test_all_eight_combinations_repeat_and_render(self):
        for uid, (finger, card, password) in enumerate(product((False, True), repeat=3), 10):
            self.first.people[uid] = User(uid, f"Fixture {uid}", 0, "fixture-secret"[:8] if password else "",
                                          "", str(uid), 89000 + uid if card else 0)
            if finger:
                self.first.slots[uid, 0] = f"synthetic-{uid}".encode()
        result = self.download()
        self.assertEqual([result[k] for k in ("created", "fingerprints", "cards_saved", "password_backups", "failed")],
                         [8, 4, 4, 4, 0], result)
        self.assertEqual((Employee.objects.count(), TerminalArchive.objects.count()), (8, 8))
        for archive in TerminalArchive.objects.select_related("enrollment"):
            source = self.first.people[archive.enrollment.uid]
            self.assertNotIn(source.password.encode() or b"fixture-secret", bytes(archive.sealed))
            saved = unpack(archive, template_key()[0])
            self.assertEqual((saved.card, saved.password, saved.privilege),
                             (source.card, source.password, source.privilege))
        previous = list(FingerprintTemplate.objects.order_by("pk").values_list("ciphertext", flat=True))
        repeat = self.download()
        self.assertEqual([repeat[k] for k in ("unchanged", "cards_saved", "password_backups", "fingerprints")],
                         [8, 0, 0, 0], repeat)
        self.assertEqual(previous, list(FingerprintTemplate.objects.order_by("pk").values_list("ciphertext", flat=True)))
        link = DeviceEnrollment.objects.get(uid=17)
        other = DeviceEnrollment.objects.create(device=self.target, employee=link.employee,
                                               user_id=link.user_id, uid=35, verified_pin=link.user_id,
                                               verified_uid=35, verified_name=link.verified_name)
        page = self.client.get(reverse("employee_details", args=[link.employee_id]))
        for label in ("Authentication Methods", "Secure backup available", "••••9017", other.device.name):
            self.assertContains(page, label)
        self.assertNotContains(page, "fixture-")
        self.assertNotContains(page, "89017")
        self.assertContains(self.client.get(reverse("employees")), "Authentication")
        self.backup.assert_not_called()

    def test_masked_duplicate_and_offline_source_transfer(self):
        self.first.people[21] = User(21, "Fixture owner", 0, "short123", "", "21", 91234)
        self.first.people[22] = User(22, "Fixture duplicate", 0, "****", "", "22", 91234)
        result = self.download()
        self.assertEqual((result["created"], result["cards_saved"], result["password_backups"]), (2, 0, 1), result)
        self.assertEqual(result["credentials_unavailable"], 3, result)
        self.first.people[22].card = 0
        self.first.slots[21, 0] = b"fixture-fingerprint"
        self.download()
        link = DeviceEnrollment.objects.get(uid=21)
        self.first.offline = True
        api = reverse("exchange_api")
        result = self.client.post(api, dict(action="check", branch=self.branch.pk, department=self.department.pk,
                                           keys=[link.employee_id], devices=[self.target.pk]), content_type="application/json").json()
        result = self.client.post(api, dict(action="confirm", job=result["id"], confirmed=True),
                                  content_type="application/json").json()
        self.assertEqual(result["counts"], {"Transferred": 1}, result)
        actual = next(iter(self.second.people.values()))
        self.assertEqual((actual.card, actual.password, actual.privilege), (91234, "short123", 0))
        self.assertEqual(self.second.slots[(actual.uid, 9)], b"fixture-fingerprint")
        destination = TerminalArchive.objects.get(enrollment__device=self.target, enrollment__employee=link.employee)
        self.assertEqual(unpack(destination, template_key()[0]).card, 91234)
        self.assertNotIn("short123", str(result))
        self.assertNotIn("91234", str(result))

    def test_destination_can_register_when_optional_card_is_ignored(self):
        self.first.people[42] = User(42, "Fixture optional", 0, "pass123", "", "42", 99111)
        self.download()
        link = DeviceEnrollment.objects.get(uid=42)
        register = self.second.set_user
        def ignores_card(**values):
            values["card"] = 0
            register(**values)
        self.second.set_user = ignores_card
        api = reverse("exchange_api")
        plan = self.client.post(api, dict(action="check", branch=self.branch.pk, department=self.department.pk,
                                         keys=[link.employee_id], devices=[self.target.pk]), content_type="application/json").json()
        result = self.client.post(api, dict(action="confirm", job=plan["id"], confirmed=True),
                                  content_type="application/json").json()
        self.assertEqual(result["counts"], {"Transferred": 1}, result)
        entry = EmployeeExchange.objects.get(pk=result["id"]).entries.get()
        self.assertFalse(entry.detail["card_verified"])
        self.assertTrue(entry.detail["password_verified"])
        self.assertIn("Card did not match", entry.message)
