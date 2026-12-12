import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .fingerprint_admin import GLOBAL_CONFIG_URL
from .fingerprint_slots import FINGERS, slot_mapping
from .models import Device, DeviceEnrollment, Employee, FingerprintTemplate, GlobalFingerSlotConfiguration


class FingerSlotConfigurationTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="slot-admin")
        self.client.force_login(self.admin)
        self.url = reverse(GLOBAL_CONFIG_URL)
        self.inheriting = Device.objects.create(name="Inheriting terminal", ip="192.0.2.1", password="0")
        self.verified = Device.objects.create(
            name="Verified terminal", ip="192.0.2.2", password="0", use_global_finger_slots=False,
            finger_slot_map={finger: slot for slot, finger in enumerate(FINGERS)},
        )

    def save_global(self, slots, **confirmation):
        return self.client.post(self.url, {"action": "save", "confirm_verified": "on", **slots, **confirmation})

    def test_load_preview_save_all_slots_and_update_new_and_existing_devices(self):
        self.assertContains(self.client.get(reverse("admin:index")), self.url)
        self.assertContains(self.client.get(self.url), "Not configured")
        preview = self.client.post(self.url, {"action": "load", "source_device": self.verified.pk})
        self.assertContains(preview, "Previewing the saved mapping")
        self.assertEqual(preview.context["form"].initial, self.verified.finger_slot_map)
        self.assertFalse(GlobalFingerSlotConfiguration.objects.exists())
        no_confirm = self.client.post(self.url, {"action": "save", **self.verified.finger_slot_map})
        self.assertContains(no_confirm, "Confirm these slot numbers")
        self.assertRedirects(self.save_global(self.verified.finger_slot_map), self.url)
        reopened = self.client.get(self.url)
        self.assertEqual(reopened.context["form"].initial, self.verified.finger_slot_map)
        self.assertEqual(reopened.context["form"]["left_thumb"].value(), 0)
        self.assertEqual(GlobalFingerSlotConfiguration.objects.count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            GlobalFingerSlotConfiguration.objects.create(pk=2, slots={})

        new = Device.objects.create(name="New terminal", ip="192.0.2.3", password="0")
        self.assertTrue(new.use_global_finger_slots)
        self.assertEqual(slot_mapping(new).slots, self.verified.finger_slot_map)
        self.assertEqual(slot_mapping(self.inheriting).slots, self.verified.finger_slot_map)
        self.assertRedirects(self.save_global({"right_index": 0}), self.url)
        self.assertEqual(slot_mapping(new).slots, {"right_index": 0})
        self.assertEqual(slot_mapping(self.inheriting).slots, {"right_index": 0})
        self.assertEqual(slot_mapping(self.verified).slots, self.verified.finger_slot_map)
        self.assertEqual(new.finger_slot_map, {})

    def test_validation_rejects_duplicate_and_out_of_range_slots(self):
        first = self.save_global({"left_thumb": 0, "right_index": 0})
        self.assertContains(first, "Duplicate slot 0")
        second = self.save_global({"left_thumb": 10})
        self.assertContains(second, "Select a valid choice")
        self.assertFalse(GlobalFingerSlotConfiguration.objects.exists())
        self.assertRedirects(self.save_global({"left_thumb": 0}), self.url)
        self.assertContains(self.client.get(self.url), "Partially configured")

    def test_device_mode_switch_preserves_custom_and_allows_global_preview_for_empty_custom(self):
        self.save_global({"left_thumb": 0})
        add_url = reverse("admin:attendance_device_add")
        self.assertTrue(self.client.get(add_url).context["adminform"].form["use_global_finger_slots"].value())
        device_url = reverse("admin:attendance_device_change", args=[self.verified.pk])
        settings = {"name": self.verified.name, "ip": self.verified.ip, "password": "0", "remote_enrollment_enabled": "on"}
        self.assertEqual(self.client.post(device_url, {**settings, "use_global_finger_slots": "on"}).status_code, 302)
        slots_url = reverse("admin:attendance_device_finger_slots", args=[self.verified.pk])
        self.assertContains(self.client.get(slots_url), "This device uses the global finger-slot configuration.")
        self.assertEqual(self.client.post(slots_url, {"action": "save", "left_thumb": 3}).status_code, 403)
        self.assertEqual(self.client.post(device_url, settings).status_code, 302)
        self.verified.refresh_from_db()
        self.assertEqual(slot_mapping(self.verified).slots, self.verified.finger_slot_map)
        self.assertEqual(len(self.verified.finger_slot_map), 10)

        self.inheriting.use_global_finger_slots = False
        self.inheriting.save(update_fields=["use_global_finger_slots"])
        begin = reverse("admin:attendance_device_finger_slots", args=[self.inheriting.pk])
        self.assertFalse(slot_mapping(self.inheriting).slots)
        preview = self.client.post(begin, {"action": "load_global"})
        self.assertEqual(preview.context["form"].initial, {"left_thumb": 0})
        self.assertFalse(slot_mapping(self.inheriting).slots)
        self.assertEqual(self.client.post(begin, {"action": "save", "left_thumb": 0}).status_code, 302)
        self.inheriting.refresh_from_db()
        self.assertEqual(slot_mapping(self.inheriting).slots, {"left_thumb": 0})

    def test_bulk_preview_conflicts_and_global_edit_preserve_original_fingerprint(self):
        employee = Employee.objects.create(first_name="Existing")
        enrollment = DeviceEnrollment.objects.create(device=self.verified, employee=employee, user_id="951", uid=19)
        template = FingerprintTemplate.objects.create(
            enrollment=enrollment, finger="left_thumb", slot=0, captured_at=timezone.now(), ciphertext=b"saved ciphertext",
        )
        self.save_global({"left_thumb": 2})
        edit = reverse("admin:attendance_device_change", args=[self.verified.pk])
        self.assertContains(self.client.post(edit, {
            "name": self.verified.name, "ip": self.verified.ip, "password": "0",
            "use_global_finger_slots": "on", "remote_enrollment_enabled": "on",
        }), "The selected mode conflicts with saved fingerprint slots")
        preview = self.client.post(self.url, {"action": "preview_bulk", "devices": [self.verified.pk]})
        self.assertContains(preview, "Conflicts with saved fingerprint slots")
        self.assertContains(preview, self.verified.name)
        apply = {"action": "apply_bulk", "preview_token": preview.context["preview_token"], "confirm_bulk": "on"}
        self.client.post(self.url, apply)
        self.verified.refresh_from_db()
        self.assertFalse(self.verified.use_global_finger_slots)
        self.client.post(self.url, {**apply, "confirm_conflicts": "on"})
        self.verified.refresh_from_db()
        self.assertTrue(self.verified.use_global_finger_slots)
        self.assertEqual(len(self.verified.finger_slot_map), 10)
        self.assertContains(self.save_global({"left_thumb": 3}), "Review the fingerprint slot conflicts")
        self.assertRedirects(self.save_global({"left_thumb": 3}, confirm_conflicts="on"), self.url)
        template.refresh_from_db()
        enrollment.refresh_from_db()
        self.assertEqual((template.finger, template.slot, bytes(template.ciphertext)), ("left_thumb", 0, b"saved ciphertext"))
        self.assertEqual((enrollment.user_id, enrollment.uid), ("951", 19))

    def test_staff_without_global_permission_cannot_modify_configuration(self):
        user = get_user_model().objects.create_user(username="device-admin", is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="change_device"))
        self.client.force_login(user)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.save_global({"left_thumb": 0}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("admin:index")), self.url)
        self.assertFalse(GlobalFingerSlotConfiguration.objects.exists())
        user.user_permissions.set([Permission.objects.get(codename="change_globalfingerslotconfiguration")])
        self.assertEqual(self.client.post(self.url, {"action": "preview_bulk", "devices": self.verified.pk}).status_code, 403)

    def test_legacy_import_previews_valid_entries_and_preserves_existing_maps(self):
        data = {str(self.inheriting.pk): {"left_thumb": 0}, str(self.verified.pk): {"left_thumb": 2}}
        with patch.dict(os.environ, {"ATTENDANCE_K50_FINGER_SLOTS": json.dumps(data), "ATTENDANCE_K50_FINGER_SLOTS_FILE": ""}):
            self.assertEqual(slot_mapping(self.inheriting).slots, {})
            output = io.StringIO()
            call_command("import_finger_slots", stdout=output)
            self.assertIn("Ready to import 1", output.getvalue())
            self.assertEqual(slot_mapping(self.inheriting).slots, {})

        with TemporaryDirectory() as folder:
            source = Path(folder) / "slots.json"
            source.write_text(json.dumps(data), encoding="utf-8")
            call_command("import_finger_slots", file=str(source), apply=True, stdout=io.StringIO())
        self.inheriting.refresh_from_db()
        self.verified.refresh_from_db()
        self.assertFalse(self.inheriting.use_global_finger_slots)
        self.assertEqual(slot_mapping(self.inheriting).slots, {"left_thumb": 0})
        self.assertEqual(len(self.verified.finger_slot_map), 10)
