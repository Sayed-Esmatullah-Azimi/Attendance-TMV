from datetime import datetime
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from zk import const
from zk.exception import ZKErrorResponse, ZKNetworkError

from . import device_restart as restart
from .fingerprint_device import exclusive_device
from .models import Device, DeviceCompatibility, EmployeeExchange
from .views import _connect_to_device


class DeviceRestartTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = users.create_superuser(username="restart-admin")
        self.staff = users.create_user(username="staff", is_staff=True)
        self.device = Device.objects.create(name="Testing Device", ip="192.0.2.8", password="0")
        self.other = Device.objects.create(name="Other Device", ip="192.0.2.9", password="0")
        DeviceCompatibility.objects.create(device=self.device, address=self.device.ip,
                                           state="read", serial="TEST-SERIAL", checked_at=timezone.now())
        self.client.force_login(self.admin)
        self.url = reverse("device_restart", args=[self.device.pk])
        self.key = uuid4().hex
        self.connect = self.enterContext(patch.object(restart, "_connect_to_device"))
        self.enterContext(patch.object(restart, "close_old_connections"))
        self.launch = self.enterContext(patch.object(restart, "launch", side_effect=lambda log: restart.worker(log.pk)))
        self.enterContext(patch.object(restart, "wait_limit", return_value=6))
        self.probe = self.enterContext(patch.object(restart, "tcp_available", return_value=False))
        clock = [0]
        self.enterContext(patch.object(restart, "monotonic", side_effect=lambda: clock[0]))
        self.enterContext(patch.object(restart, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))

    def terminal(self, serial="TEST-SERIAL"):
        terminal = Mock(spec=["get_serialnumber", "get_time", "restart", "disconnect"])
        terminal.get_serialnumber.return_value = serial
        terminal.get_time.return_value = datetime(2026, 12, 21)
        terminal.restart.return_value = True
        return terminal

    def post(self, **extra):
        return self.client.post(self.url, {"address": self.device.ip, "request_id": self.key, **extra})

    def result(self):
        data = self.post().json()
        return self.client.get(reverse("device_restart_status", args=[self.device.pk, data["id"]])).json()

    def test_restarts_only_selected_terminal_and_checks_sdk_after_outage(self):
        initial, returned = self.terminal(), self.terminal()
        self.connect.side_effect = [initial, ZKNetworkError("lost"), returned]
        response = self.post()
        self.assertEqual(response.status_code, 202)
        log_id = response.json()["id"]
        status = reverse("device_restart_status", args=[self.device.pk, log_id])
        data = self.client.get(status).json()
        self.assertEqual(data["state"], "Connected", data)
        self.assertTrue(data["connected"])
        self.assertTrue(data["reconnected_at"])
        initial.restart.assert_called_once_with()
        returned.restart.assert_not_called()
        returned.get_time.assert_called_once_with()
        self.assertTrue(all(call.args == (self.device,) for call in self.connect.call_args_list))
        log = LogEntry.objects.get(pk=data["id"])
        self.assertEqual(log.user_id, self.admin.pk)
        self.assertEqual(restart.details(log)["address"], self.device.ip)
        self.assertEqual(restart.details(log)["device_name"], self.device.name)
        status = reverse("device_restart_status", args=[self.device.pk, data["id"]])
        self.assertEqual(self.client.get(status).json(), data)
        self.assertEqual(self.post().json(), data)
        self.launch.assert_called_once()

    def test_offline_is_failed_without_a_restart(self):
        self.connect.side_effect = ZKNetworkError("private details")
        result = self.result()
        self.assertEqual(result["state"], "Failed")
        self.assertEqual(result["message"], "Unable to connect to the selected device.")
        self.connect.assert_called_once()

    def test_authentication_failure_is_distinct_from_offline(self):
        self.connect.side_effect = ZKErrorResponse("private details")
        result = self.result()
        self.assertEqual(result["state"], "Failed")
        self.assertIn("rejected", result["message"])
        self.assertNotIn("private", result["message"])

    def test_timeout_never_resends(self):
        initial = self.terminal()
        self.connect.side_effect = [initial] + [TimeoutError()] * 3
        result = self.result()
        self.assertEqual(result["state"], "Restart unconfirmed")
        self.assertFalse(result["connected"])
        self.assertIn("has not reconnected", result["message"])
        initial.restart.assert_called_once()

    def test_tcp_uses_lightweight_probes_until_return_and_retry_never_restarts(self):
        initial, returned = self.terminal(), self.terminal()
        self.probe.side_effect = [True, False, False, True]
        self.connect.side_effect = [initial, returned]
        result = self.result()
        self.assertEqual(result["state"], "Connected", result)
        self.assertEqual(result["metrics"]["restart_commands"], 1)
        self.assertEqual(result["metrics"]["availability_checks"], 4)
        self.assertEqual(result["metrics"]["sdk_attempts"], 2)
        self.assertEqual(result["metrics"]["monitor_seconds"], 4)
        initial.restart.assert_called_once()
        returned.restart.assert_not_called()

    def test_retry_after_timeout_only_checks_connection(self):
        initial, returned = self.terminal(), self.terminal()
        self.probe.side_effect = [True, False, False, False, True]
        self.connect.side_effect = [initial, returned]
        result = self.result()
        self.assertTrue(result["retryable"])
        url = reverse("device_restart_retry_connection", args=[self.device.pk, result["id"]])
        self.assertEqual(self.client.get(url).status_code, 405)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["connected"])
        initial.restart.assert_called_once()
        returned.restart.assert_not_called()
        returned.get_time.assert_called_once()
        self.assertEqual(restart.details(LogEntry.objects.get(pk=result["id"]))["state"], "Restart unconfirmed")

    def test_restart_transport_skips_pyzk_ping_and_its_ten_second_tcp_probe(self):
        with patch("attendance.views.ZK") as sdk:
            _connect_to_device(self.device, timeout=1.5, transport="tcp")
            sdk.assert_called_once_with(self.device.ip, port=4370, password=self.device.password,
                                        timeout=1.5, ommit_ping=True, force_udp=False)
            self.assertEqual(sdk.return_value.helper.test_tcp(), 0)
            sdk.return_value.connect.assert_called_once()

    def test_ambiguous_ack_remains_unconfirmed_even_after_reconnection(self):
        initial, returned = self.terminal(), self.terminal()
        initial.restart.side_effect = ZKNetworkError("ack lost")
        self.connect.side_effect = [initial, TimeoutError(), returned]
        result = self.result()
        self.assertEqual(result["state"], "Restart unconfirmed")
        self.assertTrue(result["connected"])
        returned.get_time.assert_called_once()
        initial.restart.assert_called_once()

    def test_reachable_without_observed_outage_is_unconfirmed(self):
        initial, returned = self.terminal(), self.terminal()
        self.connect.side_effect = [initial, returned, returned, returned]
        result = self.result()
        self.assertEqual(result["state"], "Restart unconfirmed")
        self.assertTrue(result["connected"])
        self.assertIn("interruption was not observed", result["message"])

    def test_mismatched_identity_before_or_after_command(self):
        other = self.terminal("ANOTHER-SERIAL")
        self.connect.return_value = other
        self.assertEqual(self.result()["state"], "Failed")
        other.restart.assert_not_called()
        self.key = uuid4().hex
        first = self.terminal()
        self.connect.side_effect = [first, TimeoutError(), other]
        result = self.result()
        self.assertEqual(result["state"], "Restart unconfirmed")
        self.assertIn("different terminal", result["message"])
        other.get_time.assert_not_called()
        first.restart.assert_called_once()

    def test_unsupported_native_response(self):
        terminal = self.terminal()
        terminal._ZK__response = const.CMD_ACK_ERROR_CMD
        terminal.restart.side_effect = ZKErrorResponse("not supported")
        self.connect.return_value = terminal
        result = self.result()
        self.assertEqual(result["state"], "Failed")
        self.assertEqual(result["message"], "This device does not support remote restart.")
        terminal.restart.assert_called_once()

    def test_locks_and_active_download_prevent_requests(self):
        for key in (self.device.pk, f"attendance-{self.device.pk}"):
            with exclusive_device(key):
                self.assertEqual(self.post().status_code, 409)
        EmployeeExchange.objects.create(operator=self.admin, source=self.device, state="Downloading")
        self.assertEqual(self.post().status_code, 409)
        self.connect.assert_not_called()
        self.assertFalse(restart.audit_rows(self.device.pk).exists())

    def test_duplicate_start_before_worker_begins_and_method_permission_csrf(self):
        self.launch.side_effect = None
        first = self.post().json()
        self.key = uuid4().hex
        self.assertEqual(self.post().json()["id"], first["id"])
        self.launch.assert_called_once()
        self.assertEqual(self.client.get(self.url).status_code, 405)
        hardened = Client(enforce_csrf_checks=True)
        hardened.force_login(self.admin)
        self.assertEqual(hardened.post(self.url, {"address": self.device.ip, "request_id": self.key}).status_code, 403)
        self.client.force_login(self.staff)
        self.assertEqual(self.post().status_code, 403)
        self.assertEqual(self.client.get(reverse("device_restart_status",
                                                 args=[self.device.pk, first["id"]])).status_code, 403)
        self.assertNotContains(self.client.get("/"), 'data-restart="')
        self.connect.assert_not_called()

    def test_unverified_identity_and_stale_ip_fail_closed(self):
        self.assertEqual(self.post(address="192.0.2.77").status_code, 409)
        self.connect.assert_not_called()
        DeviceCompatibility.objects.all().delete()
        terminal = self.terminal()
        self.connect.return_value = terminal
        self.assertIn("identity is not recorded", self.result()["message"])
        terminal.restart.assert_not_called()
