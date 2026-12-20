import os
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from .fingerprint_slots import FINGERS
from .models import Device, DeviceEnrollment, Employee, FingerprintTemplate, GlobalFingerSlotConfiguration
from .test_fingerprint_browser import expect, sync_playwright


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Install Playwright and set ATTENDANCE_RUN_BROWSER_TESTS=1.")
class EmployeeFingersBrowserTests(StaticLiveServerTestCase):
    @override_settings(DEBUG=True)
    def test_employee_fingerprint_display(self):
        phase = os.environ.get("ATTENDANCE_FP_SCREENSHOTS")
        root = Path(__file__).resolve().parent.parent.parent / "artifacts" / "employee-fingerprints"
        if phase == "after":
            root.mkdir(parents=True, exist_ok=True)
        self.client.force_login(get_user_model().objects.create_superuser(username="finger-display"))
        cookies = [{"name": settings.SESSION_COOKIE_NAME,
                    "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}]
        slots = {finger: i for i, finger in enumerate(FINGERS)}
        GlobalFingerSlotConfiguration.objects.create(slots=slots)
        first = Device.objects.create(name="Country Representation", ip="192.0.2.90", password="0")
        custom_slots = dict(slots, left_little=9, right_little=4)
        second = Device.objects.create(name="Testing Device", ip="192.0.2.91", password="0",
                                       use_global_finger_slots=False, finger_slot_map=custom_slots)
        samples = {"zero": [], "one": ["left_index"], "multiple": ["left_little", "right_thumb"],
                   "ten": list(FINGERS)}
        paths = {}
        for index, (name, fingers) in enumerate(samples.items(), 1):
            employee = Employee.objects.create(first_name=f"{name.title()} Fingers")
            paths[name] = reverse("employee_details", args=[employee.pk])
            for device in (first, second):
                link = DeviceEnrollment.objects.create(employee=employee, device=device, uid=index, user_id=str(index),
                                                       verified_pin=str(index), verified_uid=index)
                selected = fingers if device == first else (fingers[:1] if name in ("one", "multiple") else [])
                for finger in selected:
                    valid = True if device == first else (False if name == "one" else None)
                    FingerprintTemplate.objects.create(
                        enrollment=link, finger=finger, slot=(slots if device == first else custom_slots)[finger],
                        ciphertext=b"fake", captured_at=timezone.now(), valid=valid,
                        source_serial="TEST", source_pin=str(index), source_uid=index,
                        verified_at=timezone.now() if valid else None, algorithm=10,
                    )
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            context = browser.new_context()
            context.add_cookies(cookies)
            context.add_init_script("localStorage.setItem('attendflow-theme', 'light')")
            page = context.new_page()
            page.set_viewport_size({"width": 1280, "height": 900})
            for name, fingers in samples.items():
                page.goto(self.live_server_url + paths[name])
                panel = page.locator("[data-employee-fingers]")
                expect(panel.locator("[data-finger-count]")).to_have_text(f"{len(fingers)}/10")
                expect(panel.locator("[data-finger][data-state=verified]")).to_have_count(len(fingers))
                for finger in fingers:
                    expect(panel.locator(f'[data-finger="{finger}"]')).to_have_attribute("data-state", "verified")
                self.assertTrue(all(180 <= box["width"] <= 220 for box in
                    [hand.bounding_box() for hand in panel.locator("svg").all()]))
                if phase == "after":
                    panel.screenshot(path=root / f"after-{name}.png")
            page.goto(self.live_server_url + paths["one"])
            panel.locator("select").select_option(label="Testing Device")
            expect(panel.locator('[data-finger="left_index"]')).to_have_attribute("data-state", "invalid")
            expect(panel.locator("[data-finger-count]")).to_have_text("0/10")
            page.goto(self.live_server_url + paths["multiple"])
            panel = page.locator("[data-employee-fingers]")
            little = panel.locator('[data-finger="left_little"]')
            little.hover()
            expect(panel.locator("[data-finger-popup]")).to_contain_text("Country Representation")
            expect(panel.locator("[data-finger-popup]")).to_contain_text("Pending verification")
            panel.locator("select").select_option(label="Testing Device")
            expect(panel.locator("[data-finger-count]")).to_have_text("1/10")
            expect(little).to_have_attribute("data-state", "pending")
            little.focus()
            little.press("Enter")
            expect(panel.locator("[data-finger-popup]")).to_contain_text("Slot 9")
            little.press("Escape")
            expect(panel.locator("[data-finger-popup]")).to_be_hidden()
            panel.get_by_text("Fingerprint Details", exact=True).click()
            expect(panel.get_by_role("columnheader", name="Last download")).to_be_visible()
            mobile_context = browser.new_context(viewport={"width": 390, "height": 844},
                                                 has_touch=True, is_mobile=True, color_scheme="dark")
            mobile_context.add_cookies(context.cookies())
            mobile = mobile_context.new_page()
            mobile.goto(self.live_server_url + paths["multiple"])
            mobile.locator('[data-finger="right_thumb"]').tap()
            expect(mobile.locator("[data-finger-popup]")).to_contain_text("Right thumb")
            if phase == "after":
                mobile.locator("[data-employee-fingers]").screenshot(path=root / "after-mobile-dark.png")
            self.assertTrue(mobile.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            browser.close()
