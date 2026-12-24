from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from . import device_compatibility as hardware
from .fingerprint_slots import FINGERS, slot_mapping
from .models import Device, DeviceCompatibility, GlobalFingerSlotConfiguration


class MetadataOnly:
    def __init__(self, device):
        self.connection = self
        self.serial = f"SN{device.pk}"
        self.fingers_cap = 3000
        self.fingers_av = 0
        self.closed = False

    def get_serialnumber(self):
        return self.serial

    def get_device_name(self):
        return "Test model"

    def get_platform(self):
        return "Board A"

    def get_firmware_version(self):
        return "1.0"

    def get_fp_version(self):
        return 10

    def read_sizes(self):
        return True

    def close(self):
        self.closed = True


class CompatibilityTests(TestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser(username="operator")
        self.client.force_login(self.operator)
        self.config = GlobalFingerSlotConfiguration.objects.create(
            pk=1, slots={name: index for index, name in enumerate(FINGERS)})
        self.first = Device.objects.create(name="First", ip="192.0.2.1", password="0")
        self.second = Device.objects.create(name="Second", ip="192.0.2.2", password="0")
        self.url = reverse("admin:attendance_device_compatibility", args=[self.first.pk])
        self.admin_url = reverse("admin:attendance_globalfingerslotconfiguration_changelist")
        self.adapter = self.enterContext(patch.object(hardware, "PyzkFingerprintAdapter", side_effect=MetadataOnly))

    def evaluate(self, device):
        return hardware.evaluate(device, slot_mapping(device),
                                 DeviceCompatibility.objects.in_bulk(field_name="device_id"))

    def observe(self, outcome="match", token=None):
        return self.client.post(self.url, {"token": token or self.evaluate(self.first)["token"],
                                           "observed": "on", "observation": outcome})

    def test_read_only_scan_direct_confirmation_and_profile(self):
        self.assertContains(self.client.get(self.admin_url), "Check All Devices")
        self.adapter.assert_not_called()
        self.assertEqual(self.client.post(self.url, {"action": "check"}).status_code, 200)
        hardware.scan(self.second)
        self.assertEqual(self.evaluate(self.first)["status"], hardware.REQUIRED)
        token = self.evaluate(self.first)["token"]
        self.assertEqual(self.observe(token=token).status_code, 200)
        self.assertEqual(self.observe(token=token).status_code, 409)
        self.assertEqual(self.evaluate(self.first)["status"], "Verified")
        self.assertEqual(self.evaluate(self.second)["status"], "Compatible by Profile")
        self.assertContains(self.client.get(self.admin_url), "Compatible by Profile")
        with patch.object(MetadataOnly, "get_firmware_version", return_value="1.1"):
            hardware.scan(self.second)
            self.assertEqual(self.evaluate(self.second)["status"], hardware.REQUIRED)
        hardware.scan(self.second)
        self.assertEqual(self.observe("different").status_code, 200)
        self.assertEqual(self.evaluate(self.first)["status"], "Incompatible")
        self.assertEqual(self.evaluate(self.second)["status"], hardware.REQUIRED)

    def test_offline_serial_change_and_recovery(self):
        hardware.scan(self.first)
        self.observe()
        self.adapter.side_effect = TimeoutError
        hardware.scan(self.first)
        self.assertEqual(self.evaluate(self.first)["status"], "Offline")
        self.adapter.side_effect = MetadataOnly
        with patch.object(MetadataOnly, "get_serialnumber", return_value="OTHER"):
            hardware.scan(self.first)
            self.assertFalse(self.evaluate(self.first)["token"])
        hardware.scan(self.first)
        self.assertEqual(self.evaluate(self.first)["status"], "Verified")

    def test_duplicate_unsupported_and_stale_mapping(self):
        hardware.scan(self.first)
        token = self.evaluate(self.first)["token"]
        self.config.slots.update(left_thumb=1, left_index=0)
        self.config.save()
        self.assertEqual(self.observe(token=token).status_code, 409)
        with patch.object(MetadataOnly, "get_serialnumber", return_value=f"SN{self.first.pk}"):
            hardware.scan(self.second)
            self.assertFalse(self.evaluate(self.first)["token"])
        with patch.object(MetadataOnly, "get_fp_version", return_value=12):
            DeviceCompatibility.objects.filter(device=self.second).delete()
            hardware.scan(self.first)
            self.assertEqual(self.evaluate(self.first)["status"], "Unsupported")

    def test_permissions(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        staff = get_user_model().objects.create_user(username="viewer", is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(
            codename__in=["change_globalfingerslotconfiguration", "view_device"]))
        self.client.force_login(staff)
        self.assertNotContains(self.client.get(self.admin_url), "Check All Devices")
        self.assertEqual(self.client.post(self.url, {"action": "check"}).status_code, 403)
        self.adapter.assert_not_called()

    def test_approve_all_preserves_hardware_evidence_and_new_device_default(self):
        hardware.scan(self.first)
        self.observe()
        before = DeviceCompatibility.objects.get(device=self.first)
        original_observation = before.observation.copy()
        self.second.use_global_finger_slots = False
        self.second.finger_slot_map = {"left_thumb": 9}
        self.second.save(update_fields=["use_global_finger_slots", "finger_slot_map"])

        self.assertEqual(self.client.post(self.admin_url, {"action": "approve_all"}).status_code, 302)
        self.assertEqual(Device.objects.filter(global_mapping_approved_at__isnull=False).count(), 0)
        response = self.client.post(self.admin_url, {"action": "approve_all", "confirmed": "yes"}, follow=True)
        self.assertContains(response, "Admin Approved")
        self.assertEqual(Device.objects.filter(use_global_finger_slots=True,
                                               global_mapping_approved_at__isnull=False).count(), 2)
        self.assertEqual(self.config.__class__.objects.get(pk=1).slots,
                         {name: index for index, name in enumerate(FINGERS)})
        self.second.refresh_from_db()
        self.assertEqual(self.second.finger_slot_map, {"left_thumb": 9})
        self.assertEqual(self.second.global_mapping_approved_slots, self.config.slots)
        self.assertEqual(DeviceCompatibility.objects.get(device=self.first).observation, original_observation)
        self.assertEqual(self.evaluate(self.first)["status"], "Verified")
        self.assertEqual(self.evaluate(self.second)["status"], hardware.REQUIRED)
        newcomer = Device.objects.create(name="New", ip="192.0.2.3", password="0")
        self.assertTrue(newcomer.use_global_finger_slots)
        self.assertIsNone(newcomer.global_mapping_approved_at)
        self.assertEqual(slot_mapping(newcomer).slots, self.config.slots)
