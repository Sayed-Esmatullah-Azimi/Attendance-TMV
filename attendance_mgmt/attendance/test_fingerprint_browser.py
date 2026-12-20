import base64
import hmac
import os
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse

from . import fingerprint_service as service
from .fingerprint_device import CaptureCancelled, RosterUser
from .models import Branch, Device, DeviceEnrollment, Employee, FingerprintCapture, FingerprintTemplate
from .test_fingerprint import FakeTerminal, RAW_TEST_TEMPLATE

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    expect = sync_playwright = None


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Install Playwright and set ATTENDANCE_RUN_BROWSER_TESTS=1.")
class FingerprintRecoveryBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser(username="browser-enrollment-operator")
        self.branch = Branch.objects.create(type="school", branch_name="Synthetic branch")
        self.device = Device.objects.create(
            name="Synthetic terminal", ip="192.0.2.47", password="0", branch=self.branch,
            use_global_finger_slots=False,
            finger_slot_map={finger: slot for slot, finger in enumerate(service.FINGERS)},
        )
        self.terminal = FakeTerminal()
        self.first = self.assignment("Earlier employee", "642", 19)
        self.second = self.assignment("Synthetic 2026", "2026", 20)
        self.client.force_login(self.operator)
        self.cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.enterContext(patch.object(service, "PyzkFingerprintAdapter", return_value=self.terminal))
        self.enterContext(patch.dict(os.environ, {
            "ATTENDANCE_FINGERPRINT_KEY": base64.urlsafe_b64encode(b"t" * 32).decode(),
        }))

    def assignment(self, name, pin, uid):
        employee = Employee.objects.create(first_name=name, branch=self.branch)
        self.terminal.users[uid] = RosterUser(uid, pin, name)
        return DeviceEnrollment.objects.create(
            employee=employee, device=self.device, user_id=pin, uid=uid,
            verified_pin=pin, verified_uid=uid, verified_name=name,
        )

    def attempt(self, assignment, **values):
        return FingerprintCapture.objects.create(
            operator=self.operator, enrollment=assignment, pin=assignment.user_id, **values,
        )

    def context(self, browser):
        context = browser.new_context()
        context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": self.cookie,
                              "url": self.live_server_url}])
        return context

    def open_from_employee(self, page, assignment):
        page.goto(self.live_server_url + reverse("edit_employee", args=[assignment.employee_id]))
        page.locator("#id_user_id").fill(assignment.user_id)
        expect(page.locator("#fingerprint-device")).to_have_value(str(self.device.pk))
        expect(page.locator("#fingerprint-device")).to_be_hidden()
        page.get_by_role("button", name="Save and enroll fingerprint").click()
        page.wait_for_url("**/fingerprints/capture/**")

    def url(self, run):
        return self.live_server_url + reverse("fingerprint_capture", args=[run.pk])

    def test_slot_settings_layout_at_desktop_tablet_and_mobile_widths(self):
        inheriting = Device.objects.create(name="Inherited terminal", ip="192.0.2.55", password="0", branch=self.branch)
        run = self.attempt(self.first)
        global_url = self.live_server_url + reverse("admin:attendance_globalfingerslotconfiguration_changelist")
        sizes = ((1440, 900, False), (820, 1000, False), (390, 844, True))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            try:
                page = self.context(browser).new_page()
                for width, height, stacked in sizes:
                    with self.subTest(width=width):
                        page.set_viewport_size({"width": width, "height": height})
                        page.goto(global_url)
                        expect(page.get_by_role("heading", name="Global Finger-slot Configuration")).to_be_visible()
                        expect(page.get_by_text("0 of 10 fingers configured")).to_be_visible()
                        expect(page.locator("details", has_text="Help")).not_to_have_attribute("open", "")
                        hands = page.locator(".slot-hand")
                        left, right = (hands.nth(index).bounding_box() for index in range(2))
                        self.assertAlmostEqual(left["width"], right["width"], delta=1)
                        if stacked:
                            self.assertGreater(right["y"], left["y"] + left["height"])
                        else:
                            self.assertAlmostEqual(left["y"], right["y"], delta=1)
                            self.assertGreater(right["x"], left["x"] + left["width"])
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

                page.emulate_media(color_scheme="light")
                light = page.locator("html").evaluate("node => getComputedStyle(node).getPropertyValue('--body-bg').trim()")
                page.emulate_media(color_scheme="dark")
                dark = page.locator("html").evaluate("node => getComputedStyle(node).getPropertyValue('--body-bg').trim()")
                self.assertNotEqual(light, dark)
                page.locator("#id_source_device").select_option(str(self.device.pk))
                page.get_by_role("button", name="Load saved custom mapping").click()
                expect(page.get_by_text("10 of 10 fingers configured")).to_be_visible()
                expect(page.locator("#id_left_thumb")).to_have_value("0")
                page.get_by_role("checkbox", name="I verified these slot numbers", exact=False).check()
                page.get_by_role("button", name="Save Changes").click()
                expect(page.get_by_text("10 of 10 fingers saved", exact=False)).to_be_visible()
                from .test_device_compatibility import MetadataOnly
                with patch("attendance.device_compatibility.PyzkFingerprintAdapter", MetadataOnly):
                    page.get_by_role("button", name="Check All Devices").click()
                    expect(page.locator("[data-check-all]")).to_be_enabled()
                    expect(page.locator("[data-check-progress]")).to_have_text("2 / 2")
                    expect(page.locator(".hardware-details")).to_have_count(2)
                    page.get_by_role("button", name="Check Compatibility").first.click()
                    expect(page.locator("[data-check-progress]")).to_have_text("1 / 1")
                    expect(page.locator("[data-check-all]")).to_be_enabled()
                    details = page.locator(".hardware-details").first
                    details.locator("summary").click()
                    details.locator("input[type=checkbox]").check()
                    details.get_by_role("button", name="All match").click()
                    expect(page.get_by_text("Compatible by Profile", exact=True)).to_be_visible()

                for width, height, _ in sizes:
                    with self.subTest(device_pages_width=width):
                        page.set_viewport_size({"width": width, "height": height})
                        page.goto(self.live_server_url + reverse("admin:attendance_device_finger_slots", args=[inheriting.pk]))
                        expect(page.get_by_text("This device uses the global finger-slot configuration.")).to_be_visible()
                        expect(page.locator(".slot-hand select")).to_have_count(0)
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                        page.goto(self.live_server_url + reverse("admin:attendance_device_finger_slots", args=[self.device.pk]))
                        expect(page.locator(".slot-hand select")).to_have_count(10)
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                page.goto(self.url(run))
                expect(page.locator("[data-mapping-mode]")).to_have_text("Custom configuration")
                page.get_by_role("radio", name="Left thumb").press("Space")
                expect(page.get_by_role("button", name="Start", exact=True)).to_be_enabled()
                page.goto(self.live_server_url + reverse("admin:attendance_device_add"))
                mode = page.get_by_label("Use Global Finger-slot Configuration")
                expect(mode).to_be_checked()
                expect(page.locator("[data-global-slot-preview]")).to_be_visible()
                mode.uncheck()
                expect(page.locator("[data-global-slot-preview]")).to_be_hidden()
                expect(page.locator("[data-custom-slot-preview]")).to_be_visible()
            finally:
                browser.close()

    def test_open_dialog_updates_remote_enrollment_controls_when_refocused(self):
        run = self.attempt(self.first)
        Device.objects.filter(pk=self.device.pk).update(remote_enrollment_enabled=False)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            try:
                context = self.context(browser)
                page = context.new_page()
                page.goto(self.url(run))
                page.get_by_role("radio", name="Right index").press("Space")
                start = page.get_by_role("button", name="Start", exact=True)
                note = page.locator("[data-remote-enrollment-note]")
                expect(start).to_be_disabled()
                expect(note).to_be_visible()
                expect(page.get_by_role("button", name="Use terminal sensor manually")).to_be_enabled()

                admin_page = context.new_page()
                admin_url = reverse("admin:attendance_device_change", args=[self.device.pk])
                admin_page.goto(self.live_server_url + admin_url)
                admin_page.get_by_label("Enable Remote Fingerprint Enrollment").check()
                admin_page.get_by_role("button", name="Save", exact=True).click()
                expect(admin_page).to_have_url(self.live_server_url + reverse("admin:attendance_device_changelist"))
                # Headless Chromium does not consistently emit window focus when switching tabs.
                page.evaluate("window.dispatchEvent(new Event('focus'))")
                expect(start).to_be_enabled()
                expect(note).to_be_hidden()
                start.click()
                expect(page.locator("[data-saved]")).to_have_text("Yes")
            finally:
                browser.close()

    def test_manual_attempt_recovery_and_automatic_enrollment_with_pending_save_on_same_device(self):
        manual = self.attempt(self.first, state=service.State.MANUAL, finger="left_ring",
                              slot=3, slot_approved=True, registered=True)
        pending_assignment = self.assignment("Local save employee", "222", 21)
        _, digest_key = service.template_key()
        pending = self.attempt(
            pending_assignment, state=service.State.PENDING, finger="left_ring", slot=3,
            slot_approved=True, registered=True, verified=True,
            verified_digest=hmac.digest(digest_key, RAW_TEST_TEMPLATE, "sha256").hex(),
        )
        self.terminal.templates[(21, 3)] = RAW_TEST_TEMPLATE
        finish_scan = Event()
        self.terminal.capture_behavior = lambda cancelled: self.assertTrue(finish_scan.wait(12))
        posts, errors = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            try:
                context = self.context(browser)
                context.on("request", lambda request: posts.append(request.post_data)
                           if request.method == "POST" and "/fingerprints/capture/" in request.url else None)
                first_tab, second_tab = context.new_page(), context.new_page()
                context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(str(error))))
                for page in (first_tab, second_tab):
                    page.on("pageerror", lambda error: errors.append(str(error)))
                first_tab.goto(self.url(manual))
                self.open_from_employee(second_tab, self.second)
                status = second_tab.locator("[data-capture-state]")
                expect(status).to_have_text("Device busy")
                expect(second_tab.get_by_role("button", name="Start", exact=True)).to_be_disabled()
                expect(second_tab.locator("[data-blocker-description]")).to_contain_text(str(manual.pk))
                with second_tab.expect_popup() as popup:
                    second_tab.get_by_role("link", name="Open blocking attempt").click()
                recovery = popup.value
                self.assertEqual(recovery.url, self.url(manual))
                recovery.get_by_role("button", name="Cancel", exact=True).click()
                recovery.wait_for_url("**/employees/**")
                expect(status).to_have_text("Choose a finger")
                second_tab.get_by_role("radio", name="Right index").press("Space")
                second_tab.get_by_role("button", name="Start", exact=True).click()
                expect(status).to_have_text("Waiting for fingerprint on device")
                expect(second_tab.locator("[data-capture-message]")).to_have_text("Place your finger on the device")
                finish_scan.set()
                for field in ("registered", "verified", "saved"):
                    expect(second_tab.locator(f"[data-{field}]")).to_have_text("Yes")
                first_tab.goto(self.url(pending))
                expect(first_tab.locator("[data-verified]")).to_have_text("Yes")
                expect(first_tab.locator("[data-saved]")).to_have_text("Pending")
                first_tab.get_by_role("button", name="Read and save fingerprint").click()
                expect(first_tab.locator("[data-saved]")).to_have_text("Yes")
            finally:
                finish_scan.set()
                browser.close()
        self.assertEqual(errors, [])
        self.assertEqual(len(posts), 3)
        self.assertIn('name="action"\r\n\r\ncancel', posts[0])
        self.assertIn('name="action"\r\n\r\nstart', posts[1])
        self.assertIn('name="finger"\r\n\r\nright_index', posts[1])
        self.assertIn('name="action"\r\n\r\nread', posts[2])
        self.assertEqual([call for call in self.terminal.calls if isinstance(call, tuple) and call[0] == "capture"],
                         [("capture", 20, "2026", 6)])
        self.assertEqual(FingerprintCapture.objects.get(pk=manual.pk).state, service.State.CANCELLED)
        self.assertEqual(FingerprintTemplate.objects.count(), 2)
        self.assertNotEqual(bytes(FingerprintTemplate.objects.get(enrollment=self.second).ciphertext),
                            RAW_TEST_TEMPLATE)

    def test_live_scan_reopens_same_attempt_and_blocks_other_employee_until_cleanup(self):
        active = self.attempt(self.first)
        allow_cleanup = Event()

        def scan(cancelled):
            if not allow_cleanup.wait(20):
                raise TimeoutError
            self.assertTrue(cancelled())
            raise CaptureCancelled

        self.terminal.capture_behavior = scan
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            try:
                context = self.context(browser)
                first, reopened, second = (context.new_page() for _ in range(3))
                first.goto(self.url(active))
                first.get_by_role("radio", name="Left ring").press("Space")
                first.get_by_role("button", name="Start", exact=True).click()
                expect(first.locator("[data-capture-state]")).to_have_text("Waiting for fingerprint on device")
                self.open_from_employee(reopened, self.first)
                self.assertEqual(reopened.url, self.url(active))
                expect(reopened.locator('button[value="start"]')).to_be_disabled()
                self.open_from_employee(second, self.second)
                expect(second.locator("[data-capture-state]")).to_have_text("Device busy")
                expect(second.locator("[data-blocker-description]")).to_contain_text(str(active.pk))
                second.get_by_role("button", name="Cancel", exact=True).click()
                second.wait_for_url("**/employees/**")
                expect(reopened.locator("[data-capture-state]")).to_have_text("Waiting for fingerprint on device")
                self.open_from_employee(second, self.second)
                reopened.get_by_role("button", name="Cancel", exact=True).click()
                expect(reopened.locator("[data-capture-state]")).to_have_text("Cancelling…")
                expect(second.get_by_role("button", name="Start", exact=True)).to_be_disabled()
                allow_cleanup.set()
                reopened.wait_for_url("**/employees/**")
                expect(second.locator("[data-capture-state]")).to_have_text("Choose a finger")
            finally:
                allow_cleanup.set()
                browser.close()
        self.assertEqual(FingerprintCapture.objects.filter(enrollment=self.first).count(), 1)
        self.assertEqual(FingerprintCapture.objects.get(pk=active.pk).state, service.State.CANCELLED)
        self.assertEqual(self.terminal.calls.count(("capture", 19, "642", 3)), 1)
        self.assertFalse(FingerprintTemplate.objects.exists())
