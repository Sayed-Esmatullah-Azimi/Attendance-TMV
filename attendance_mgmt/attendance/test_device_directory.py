import os
import tempfile
from pathlib import Path
from threading import Event
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.utils import timezone

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

from .models import APIUser, AutoFetchDeviceStatus, Branch, Device, DeviceAttendanceStatus, DeviceConnectionStatus


class DeviceDirectoryTests(TestCase):
    def test_fetch_status_is_independent_and_survives_refresh(self):
        user = get_user_model().objects.create_superuser(
            username="fetch-status-admin", password="test-password", email="fetch@example.test"
        )
        device = Device.objects.create(name="Fetch terminal", ip="192.0.2.40", password="secret")
        self.client.force_login(user)
        response = self.client.get("/")
        self.assertContains(response, '<span data-status-text>Not Fetched</span>')
        self.assertContains(response, 'data-fetch-device disabled')

        DeviceConnectionStatus.objects.create(device=device, status="connected")
        response = self.client.get("/")
        self.assertContains(response, '<span data-status-text>Ready</span>')
        self.assertContains(response, 'data-again-connect hidden')
        self.assertContains(response, 'data-fetch-device>Fetch Attendance</button>')

        self.assertEqual(self.client.post(f"/devices/{device.pk}/fetch-status/", {"status": "fetching"}).status_code, 400)
        self.assertTrue(self.client.post(f"/devices/{device.pk}/fetch-status/", {"status": "completed"}).json()["success"])
        self.assertEqual(DeviceAttendanceStatus.objects.get(device=device).status, "completed")
        self.assertContains(self.client.get("/"), '<span data-status-text>Completed</span>')

        self.client.post(f"/devices/{device.pk}/fetch-status/", {"status": "failed", "message": "CMS unavailable"})
        self.assertContains(self.client.get("/"), '<span data-status-text>Failed</span>')
        DeviceConnectionStatus.objects.update_or_create(device=device, defaults={"status": "disconnected"})
        response = self.client.get("/")
        self.assertContains(response, '<span data-status-text>Offline</span>')
        self.assertContains(response, '<span data-connect-status-text>Disconnected</span>')
        scheduled = AutoFetchDeviceStatus.objects.create(
            device=device, device_name_snapshot=device.name, device_ip_snapshot=device.ip,
            connection_status=AutoFetchDeviceStatus.STATUS_CONNECTED,
            fetch_status=AutoFetchDeviceStatus.STATUS_FETCHED,
        )
        self.assertContains(self.client.get("/"), '<span data-status-text>Completed</span>')
        scheduled.fetch_status = AutoFetchDeviceStatus.STATUS_FETCHING
        scheduled.save(update_fields=["fetch_status", "updated_at"])
        self.assertContains(self.client.get("/"), '<span data-status-text>Fetching</span>')

    def test_fetch_network_failure_updates_connection_state(self):
        user = get_user_model().objects.create_superuser(
            username="fetch-network-admin", password="test-password", email="network@example.test"
        )
        device = Device.objects.create(name="Offline terminal", ip="192.0.2.60", password="secret")
        DeviceConnectionStatus.objects.create(device=device, status="connected")
        self.client.force_login(user)
        today = timezone.localdate().isoformat()
        with patch("attendance.views._fetch_attendance_logs", side_effect=OSError("offline")):
            response = self.client.post("/fetch-attendance/", {
                "device": device.pk, "start_date": today, "end_date": today,
            })
        self.assertEqual(response.json()["connection_status"], "disconnected")
        self.assertEqual(DeviceConnectionStatus.objects.get(device=device).status, "disconnected")
        self.assertContains(self.client.get("/"), '<span data-status-text>Offline</span>')

    def test_initial_status_and_manual_checks_are_persisted(self):
        user = get_user_model().objects.create_superuser(
            username="connection-admin", password="test-password", email="connection@example.test"
        )
        device = Device.objects.create(name="Terminal", ip="192.0.2.20", password="secret")
        self.client.force_login(user)

        with patch("attendance.views._connect_to_device") as connect:
            first_page = self.client.get("/")
            refreshed_page = self.client.get("/")
            connect.assert_not_called()
        self.assertContains(first_page, '<span data-connect-status-text>Waiting</span>')
        self.assertContains(refreshed_page, '<span data-connect-status-text>Waiting</span>')

        AutoFetchDeviceStatus.objects.create(
            device=device, device_name_snapshot=device.name, device_ip_snapshot=device.ip,
            connection_status=AutoFetchDeviceStatus.STATUS_CONNECTED,
        )
        self.assertContains(self.client.get("/"), '<span data-connect-status-text>Connected</span>')

        connection = Mock()
        with patch("attendance.views._connect_to_device", return_value=connection) as connect:
            response = self.client.post("/check-connection/", {"device": device.pk})
            self.assertTrue(response.json()["success"])
            connect.assert_called_once()
        connection.disconnect.assert_called_once()
        self.assertEqual(DeviceConnectionStatus.objects.get(device=device).status, "connected")
        self.assertContains(self.client.get("/"), '<span data-connect-status-text>Connected</span>')

        with patch("attendance.views._connect_to_device", side_effect=OSError("offline")):
            response = self.client.post("/check-connection/", {"device": device.pk})
        self.assertEqual(response.json()["status"], "Offline")
        self.assertEqual(DeviceConnectionStatus.objects.get(device=device).status, "disconnected")
        self.assertContains(self.client.get("/"), '<span data-connect-status-text>Disconnected</span>')
        scheduled = AutoFetchDeviceStatus.objects.get(device=device)
        scheduled.connection_status = AutoFetchDeviceStatus.STATUS_CONNECTED
        scheduled.save(update_fields=["connection_status", "updated_at"])
        self.assertContains(self.client.get("/"), '<span data-connect-status-text>Connected</span>')

    def test_compact_directory_keeps_actions_without_employee_count_query(self):
        user = get_user_model().objects.create_superuser(
            username="directory-admin", password="test-password", email="admin@example.test"
        )
        branch = Branch.objects.create(branch_name="Main", type="school")
        first_device = Device.objects.create(name="Terminal A", ip="192.0.2.10", password="secret-one", branch=branch)
        Device.objects.create(name="Terminal B", ip="192.0.2.11", password="secret-two", branch=branch)
        self.client.force_login(user)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(html.count('data-device-row data-device-id='), 2)
        self.assertEqual(html.count('class="device-actions-list"'), 2)
        for heading in ("No.", "Device Name", "Branch", "IP Address", "Port", "Connection", "Status", "Actions"):
            self.assertIn(heading, html)
        self.assertIn("192.0.2.10", html)
        self.assertIn("4370", html)
        self.assertNotIn("secret-one", html)
        self.assertNotIn('<th scope="col">Password</th>', html)
        self.assertNotIn('class="device-password"', html)
        self.assertNotIn("Assigned employees</th>", html)
        self.assertNotIn("<summary>Details</summary>", html)
        for label in ("Fetch Attendance", "Assigned Employees", "Download Employees", "Restart Device", "Edit Device", "Delete Device"):
            self.assertIn(label, html)
        menu = html.split('<div class="device-actions-list">', 1)[1].split("</div>", 1)[0]
        actions = ("Assigned Employees", "Download Employees", "Restart Device", "Edit Device", "Delete Device")
        self.assertEqual([menu.index(action) for action in actions], sorted(menu.index(action) for action in actions))
        self.assertNotIn("Attendance Details", menu)
        self.assertNotIn("Change Branch", menu)
        self.assertNotIn("Assign Branch", menu)
        self.assertIn('class="row-danger"', menu)
        sql = " ".join(query["sql"].lower() for query in queries)
        self.assertNotIn("deviceenrollment", sql)
        self.assertNotIn("branchassignment", sql)
        device_queries = [query["sql"].lower() for query in queries if 'from "attendance_device"' in query["sql"].lower()]
        self.assertEqual(len(device_queries), 1)
        self.assertNotIn('"attendance_device"."password"', device_queries[0])
        edit_response = self.client.get(f"/admin/attendance/device/{first_device.pk}/change/")
        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, 'name="password"')
        self.assertContains(edit_response, 'name="branch"')


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Browser layout tests require Playwright and ATTENDANCE_RUN_BROWSER_TESTS=1.")
class DeviceDirectoryLayoutTests(StaticLiveServerTestCase):
    def test_global_fetch_skips_offline_devices_and_blocks_duplicates(self):
        user = get_user_model().objects.create_superuser(
            username="global-fetch-admin", password="test-password", email="global@example.test"
        )
        self.client.force_login(user)
        online = Device.objects.create(name="A Online", ip="192.0.2.70", password="secret")
        offline = Device.objects.create(name="B Offline", ip="192.0.2.71", password="secret")
        DeviceConnectionStatus.objects.create(device=online, status="connected")
        DeviceConnectionStatus.objects.create(device=offline, status="disconnected")
        APIUser.objects.create(username="cms@example.test", password="cms-test")
        entered, release = Event(), Event()

        def fetch_logs(*args, **kwargs):
            entered.set()
            release.wait(5)
            return []

        def cms(route):
            headers = {"access-control-allow-origin": "*", "access-control-allow-methods": "POST, OPTIONS",
                       "access-control-allow-headers": "content-type, authorization"}
            route.fulfill(status=204 if route.request.method == "OPTIONS" else 200,
                          headers=headers, body="test-token")

        with patch("attendance.views._fetch_attendance_logs", side_effect=fetch_logs) as fetcher:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(viewport={"width": 1366, "height": 900})
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                    "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": self.live_server_url}])
                page = context.new_page()
                page.route("https://cms.afganturkmaarif.org/api/**", cms)
                page.goto(self.live_server_url + "/")
                today = timezone.localdate().isoformat()
                page.locator("#all_start_date").fill(today)
                page.locator("#all_end_date").fill(today)
                page.locator("#fetch-all").click()
                self.assertTrue(entered.wait(2))
                self.assertTrue(page.locator("#fetch-all").is_disabled())
                self.assertTrue(page.locator("#all-connect").is_disabled())
                page.locator("#fetch-all").evaluate("button => button.click()")
                self.assertEqual(fetcher.call_count, 1)
                release.set()
                page.wait_for_function("document.querySelector('[data-device-row] [data-status-text]').textContent === 'Completed'")
                self.assertEqual(page.locator("[data-status-text]").all_text_contents(), ["Completed", "Offline"])
                self.assertEqual(fetcher.call_count, 1)
                browser.close()

    def test_connection_and_fetch_state_transitions(self):
        user = get_user_model().objects.create_superuser(
            username="transition-admin", password="test-password", email="transition@example.test"
        )
        self.client.force_login(user)
        Device.objects.create(name="Transition terminal", ip="192.0.2.50", password="secret")
        APIUser.objects.create(username="cms@example.test", password="cms-test")
        connect_entered, connect_release = Event(), Event()
        fetch_entered, fetch_release = Event(), Event()
        connect_mode = {"value": "connected"}
        store_failure = {"value": False}

        def connect(device, **kwargs):
            connect_entered.set()
            connect_release.wait(5)
            if connect_mode["value"] == "offline":
                raise OSError("offline")
            if connect_mode["value"] == "failed":
                raise RuntimeError("authentication")
            return Mock()

        def fetch_logs(*args, **kwargs):
            fetch_entered.set()
            fetch_release.wait(5)
            return []

        def cms(route):
            headers = {
                "access-control-allow-origin": "*",
                "access-control-allow-methods": "POST, OPTIONS",
                "access-control-allow-headers": "content-type, authorization",
            }
            if route.request.method == "OPTIONS":
                route.fulfill(status=204, headers=headers)
            elif route.request.url.endswith("/api/token"):
                route.fulfill(status=200, headers=headers, body="test-token")
            else:
                route.fulfill(status=503 if store_failure["value"] else 200, headers=headers, body="ok")

        with patch("attendance.views._connect_to_device", side_effect=connect), \
             patch("attendance.views._fetch_attendance_logs", side_effect=fetch_logs) as fetcher:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(viewport={"width": 1366, "height": 900})
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                    "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": self.live_server_url}])
                page = context.new_page()
                page.route("https://cms.afganturkmaarif.org/api/**", cms)
                page.goto(self.live_server_url + "/")
                row = page.locator("[data-device-row]")
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Not Fetched")
                self.assertTrue(row.locator("[data-fetch-device]").is_disabled())
                self.assertEqual(row.locator("[data-again-connect]").inner_text(), "Connect")

                row.locator("[data-again-connect]").click()
                self.assertTrue(connect_entered.wait(2))
                self.assertEqual(row.locator("[data-connect-status-text]").inner_text(), "Connecting...")
                self.assertTrue(row.locator("[data-again-connect]").is_disabled())
                self.assertEqual(row.locator("[data-again-connect] .status-spinner").count(), 1)
                connect_release.set()
                page.wait_for_function("document.querySelector('[data-connect-status-text]').textContent === 'Connected'")
                self.assertTrue(row.locator("[data-again-connect]").is_hidden())
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Ready")
                self.assertTrue(row.locator("[data-fetch-device]").is_enabled())

                today = timezone.localdate().isoformat()
                page.locator("#all_start_date").fill(today)
                page.locator("#all_end_date").fill(today)
                row.locator("[data-fetch-device]").click()
                self.assertTrue(fetch_entered.wait(2))
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Fetching")
                self.assertTrue(row.locator("[data-fetch-device]").is_disabled())
                self.assertTrue(page.locator("#all-connect").is_disabled())
                row.locator("[data-fetch-device]").evaluate("button => button.click()")
                self.assertEqual(fetcher.call_count, 1)
                fetch_release.set()
                page.wait_for_function("document.querySelector('[data-status-text]').textContent === 'Completed'")
                page.reload()
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Completed")

                page.locator("#all_start_date").fill(today)
                page.locator("#all_end_date").fill(today)
                store_failure["value"] = True
                row.locator("[data-fetch-device]").click()
                page.wait_for_function("document.querySelector('[data-status-text]').textContent === 'Failed'")
                page.reload()
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Failed")

                connect_mode["value"] = "offline"
                page.locator("#all-connect").click()
                page.wait_for_function("document.querySelector('[data-connect-status-text]').textContent === 'Disconnected'")
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Offline")
                self.assertEqual(row.locator("[data-again-connect]").inner_text(), "Reconnect")
                self.assertTrue(row.locator("[data-fetch-device]").is_disabled())
                page.get_by_role("button", name="OK").click()
                connect_mode["value"] = "failed"
                row.locator("[data-again-connect]").click()
                page.wait_for_function("document.querySelector('[data-connect-status-text]').textContent === 'Failed'")
                self.assertEqual(row.locator("[data-again-connect]").inner_text(), "Retry")
                page.get_by_role("button", name="OK").click()
                connect_mode["value"] = "connected"
                row.locator("[data-again-connect]").click()
                page.wait_for_function("document.querySelector('[data-connect-status-text]').textContent === 'Connected'")
                self.assertEqual(row.locator("[data-status-text]").inner_text(), "Failed")
                browser.close()

    def test_connections_run_only_from_manual_buttons(self):
        user = get_user_model().objects.create_superuser(
            username="manual-browser-admin", password="test-password", email="manual@example.test"
        )
        self.client.force_login(user)
        devices = [Device.objects.create(name=f"Terminal {index}", ip=f"192.0.2.{30 + index}", password="secret")
                   for index in range(3)]
        AutoFetchDeviceStatus.objects.create(
            device=devices[1], device_name_snapshot=devices[1].name,
            device_ip_snapshot=devices[1].ip,
            connection_status=AutoFetchDeviceStatus.STATUS_CONNECTED,
        )
        entered = Event()
        release = Event()

        def connect(device, **kwargs):
            entered.set()
            release.wait(5)
            return Mock()

        with patch("attendance.views._connect_to_device", side_effect=connect) as connector:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(viewport={"width": 1366, "height": 900})
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                    "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": self.live_server_url}])
                page = context.new_page()
                connection_requests = []
                page.on("request", lambda request: connection_requests.append(request.url)
                        if request.url.endswith("/check-connection/") else None)
                page.goto(self.live_server_url + "/")
                page.wait_for_timeout(250)
                self.assertEqual(connector.call_count, 0)
                self.assertEqual(connection_requests, [])
                self.assertEqual(page.locator("[data-connect-status-text]").all_text_contents(),
                                 ["Waiting", "Connected", "Waiting"])
                page.reload()
                page.wait_for_timeout(250)
                self.assertEqual(connector.call_count, 0)
                self.assertEqual(connection_requests, [])
                page.goto(self.live_server_url + "/polls/")
                page.goto(self.live_server_url + "/")
                page.wait_for_timeout(250)
                self.assertEqual(connector.call_count, 0)
                self.assertEqual(connection_requests, [])

                first = page.locator("[data-device-row]").first
                first.locator("[data-again-connect]").click()
                self.assertTrue(entered.wait(2))
                self.assertTrue(first.locator("[data-again-connect]").is_disabled())
                self.assertTrue(page.locator("#all-connect").is_disabled())
                first.locator("[data-again-connect]").evaluate("button => button.click()")
                page.wait_for_timeout(100)
                self.assertEqual(connector.call_count, 1)
                self.assertEqual(len(connection_requests), 1)
                release.set()
                page.wait_for_function("document.querySelector('[data-connect-status-text]').textContent === 'Connected'")

                page.reload()
                page.wait_for_timeout(250)
                self.assertEqual(connector.call_count, 1)
                self.assertEqual(len(connection_requests), 1)
                self.assertEqual(page.locator("[data-connect-status-text]").all_text_contents(),
                                 ["Connected", "Connected", "Waiting"])
                entered.clear()
                release.clear()
                page.locator("#all-connect").click()
                self.assertTrue(entered.wait(2))
                self.assertTrue(page.locator("#all-connect").is_disabled())
                self.assertTrue(all(button.is_disabled() for button in page.locator("[data-again-connect]").all()))
                page.locator("#all-connect").evaluate("button => button.click()")
                page.wait_for_timeout(100)
                self.assertEqual(connector.call_count, 2)
                self.assertEqual(len(connection_requests), 2)
                release.set()
                page.wait_for_function("document.querySelector('#all-connect').textContent === 'Check all connections'")
                self.assertEqual(connector.call_count, 4)
                self.assertEqual(len(connection_requests), 4)
                self.assertEqual(page.locator("[data-connect-status-text]").all_text_contents(),
                                 ["Connected", "Connected", "Connected"])
                browser.close()

    def test_layout_and_open_menu_at_requested_widths(self):
        user = get_user_model().objects.create_superuser(
            username="layout-admin", password="test-password", email="admin@example.test"
        )
        self.client.force_login(user)
        branch = Branch.objects.create(branch_name="Long Branch Name That Must Wrap Naturally", type="school")
        for index in range(3):
            Device.objects.create(name=f"Long Device Name That Must Wrap Naturally {index}",
                                  ip=f"192.0.2.{10 + index}", password="secret", branch=branch)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1920, "height": 900})
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": self.live_server_url}])
            page = context.new_page()
            page.route("**/check-connection/", lambda route: route.fulfill(json={"success": True}))
            page.goto(self.live_server_url + "/")
            for width in (1920, 1440, 1366, 1024, 768, 390, 320):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.locator(".device-actions-menu").last.locator("summary").scroll_into_view_if_needed()
                    metrics = page.evaluate("""() => {
                        const wrap = document.querySelector('.device-directory .table-wrap');
                        const table = document.querySelector('.devices-table');
                        const name = document.querySelector('.device-name');
                        return {
                            page: document.documentElement.scrollWidth,
                            viewport: innerWidth,
                            table: table.getBoundingClientRect().width,
                            wrap: wrap.getBoundingClientRect().width,
                            nameOverflow: name.scrollWidth > name.clientWidth + 1,
                            headingVisible: getComputedStyle(table.tHead).display !== 'none'
                        };
                    }""")
                    self.assertLessEqual(metrics["page"], metrics["viewport"] + 1, metrics)
                    self.assertLessEqual(metrics["table"], metrics["wrap"] + 1, metrics)
                    self.assertFalse(metrics["nameOverflow"], metrics)
                    self.assertEqual(metrics["headingVisible"], width > 1200, metrics)
                    page.locator(".device-actions-menu").last.locator("summary").click()
                    menu = page.locator("body > .device-actions-list")
                    menu.wait_for(state="visible")
                    box = menu.bounding_box()
                    self.assertGreaterEqual(box["x"], 0, box)
                    self.assertGreaterEqual(box["y"], 0, box)
                    self.assertLessEqual(box["x"] + box["width"], width + 1, box)
                    self.assertLessEqual(box["y"] + box["height"], 901, box)
                    self.assertTrue(menu.evaluate("node => document.elementFromPoint(node.getBoundingClientRect().left + 5, node.getBoundingClientRect().top + 5)?.closest('.device-actions-list') === node"))
                    self.assertIn("Restart Device", menu.inner_text())
                    if os.environ.get("ATTENDANCE_LAYOUT_SCREENSHOTS") == "1" and width in (1366, 390, 320):
                        page.screenshot(path=str(Path(tempfile.gettempdir()) / f"attendflow-devices-{width}.png"), full_page=True)
                    page.keyboard.press("Escape")
            browser.close()
