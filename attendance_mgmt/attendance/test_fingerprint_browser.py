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
    sync_playwright = None


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Install Playwright and set ATTENDANCE_RUN_BROWSER_TESTS=1.")
class FingerprintRecoveryBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser(username="browser-enrollment-operator")
        self.branch = Branch.objects.create(type="school", branch_name="Synthetic branch")
        self.device = Device.objects.create(
            pk=47, name="Synthetic terminal", ip="192.0.2.47", password="0", branch=self.branch,
            finger_slot_map={finger: slot for slot, finger in enumerate(service.FINGERS)},
        )
        self.terminal = FakeTerminal()
        self.first = self.assignment("Earlier employee", "642", 19)
        self.second = self.assignment("Synthetic 2026", "2026", 20)
        self.client.force_login(self.operator)
        self.cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.enterContext(patch.object(service, "PyzkFingerprintAdapter", return_value=self.terminal))
        self.enterContext(patch.dict(os.environ, {
            "ATTENDANCE_K50_REMOTE_CAPTURE_DEVICES": "47",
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
        page.locator("#fingerprint-device").select_option("47")
        page.get_by_role("button", name="Save and enroll fingerprint").click()
        page.wait_for_url("**/fingerprints/capture/**")

    def url(self, run):
        return self.live_server_url + reverse("fingerprint_capture", args=[run.pk])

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
