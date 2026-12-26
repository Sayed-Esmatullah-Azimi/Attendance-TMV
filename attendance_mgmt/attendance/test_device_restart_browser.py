import os
from datetime import datetime
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.utils import timezone
from zk.exception import ZKNetworkError

from . import device_restart as restart
from .models import Device, DeviceCompatibility
from .test_fingerprint_browser import expect, sync_playwright


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Chrome browser tests require Playwright and ATTENDANCE_RUN_BROWSER_TESTS=1.")
class DeviceRestartBrowserTests(StaticLiveServerTestCase):
    def test_one_updating_dialog_can_be_minimized_and_retry_only_connects(self):
        operator = get_user_model().objects.create_superuser(username="restart-ui")
        self.client.force_login(operator)
        device = Device.objects.create(name="Testing Device", ip="192.0.2.4", password="0")
        counts = {"restart": 0, "status": 0, "retry": 0}
        def route(request):
            url = request.request.url
            if url.endswith("/retry/"):
                counts["retry"] += 1
                return request.fulfill(json={"connected": True, "message": "Connected after retry."})
            if request.request.method == "POST":
                counts["restart"] += 1
                return request.fulfill(json={"id": 18, "finished": False, "state": "Restarting device"})
            counts["status"] += 1
            if counts["status"] == 1:
                return request.fulfill(json={"id": 18, "finished": False, "state": "Waiting for device"})
            return request.fulfill(json={"id": 18, "finished": True, "state": "Restart unconfirmed",
                "retryable": True, "connected": False, "message": "The device has not reconnected yet."})

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            context = browser.new_context()
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
            page = context.new_page()
            page.route("**/check-connection/", lambda request: request.fulfill(json={"success": True, "status": "Connected"}))
            page.route(f"**/devices/{device.pk}/restart/**", route)
            page.goto(self.live_server_url + "/")
            page.locator(".device-actions-menu summary").click()
            page.get_by_role("button", name="Restart Device").click()
            page.get_by_role("button", name="Yes, Restart", exact=True).click()
            popup = page.locator(".swal2-popup")
            expect(popup.get_by_text("Status: Restarting device")).to_be_visible()
            popup.evaluate("node => node.dataset.testIdentity = 'same-popup'")
            expect(popup.get_by_text("Status: Waiting for device")).to_be_visible()
            expect(popup).to_have_attribute("data-test-identity", "same-popup")
            popup.get_by_role("button", name="Minimize").click()
            expect(page.locator("[data-restart-warning]")).to_have_text("The device has not reconnected yet.")
            expect(popup).to_have_count(0)
            page.get_by_role("button", name="Retry Connection", exact=True).click()
            expect(page.locator("[data-connect-status-text]")).to_have_text("Connected")
            self.assertEqual(counts, {"restart": 1, "status": 2, "retry": 1})
            browser.close()

    def test_confirm_cancel_and_restart_without_page_reload(self):
        operator = get_user_model().objects.create_superuser(username="restart-browser")
        self.client.force_login(operator)
        device = Device.objects.create(name="K50 Testing Device", ip="192.0.2.4", password="0")
        DeviceCompatibility.objects.create(device=device, address=device.ip, state="read",
                                           serial="SIM-K50", checked_at=timezone.now())
        initial = Mock(spec=["restart", "get_serialnumber", "get_time", "disconnect"])
        returned = Mock(spec=["get_serialnumber", "get_time", "disconnect"])
        for terminal in (initial, returned):
            terminal.get_serialnumber.return_value = "SIM-K50"
            terminal.get_time.return_value = datetime(2026, 12, 21)
        initial.restart.return_value = True
        connector = self.enterContext(patch.object(restart, "_connect_to_device",
            side_effect=[initial, ZKNetworkError("rebooting"), returned]))
        self.enterContext(patch.object(restart, "tcp_available", return_value=False))
        self.enterContext(patch.object(restart, "sleep"))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            context = browser.new_context()
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
            page = context.new_page()
            page.route("**/check-connection/", lambda request: request.fulfill(json={"success": True, "status": "Connected"}))
            response = page.goto(self.live_server_url + "/")
            self.assertEqual(response.status, 200)
            expect(page.get_by_role("heading", name="Devices", exact=True)).to_be_visible()
            page.evaluate("window.marker = true")
            page.locator(".device-actions-menu summary").click()
            button = page.get_by_role("button", name="Restart Device")
            expect(button).to_be_visible()
            button.click()
            expect(page.get_by_text("Restart Device?", exact=True)).to_be_visible()
            expect(page.get_by_text("Device Name: K50 Testing Device", exact=True)).to_be_visible()
            expect(page.get_by_text("IP Address: 192.0.2.4", exact=True)).to_be_visible()
            page.get_by_role("button", name="Cancel", exact=True).click()
            connector.assert_not_called()
            page.locator(".device-actions-menu summary").click()
            button.click()
            page.get_by_role("button", name="Yes, Restart", exact=True).click()
            expect(page.locator("[data-connect-status-text]")).to_have_text("Connected", timeout=10000)
            page.get_by_role("button", name="Close", exact=True).click()
            page.locator(".device-actions-menu summary").click()
            expect(button).to_be_enabled()
            self.assertTrue(page.evaluate("window.marker"))
            initial.restart.assert_called_once()
            self.assertEqual(connector.call_count, 3)
            browser.close()
