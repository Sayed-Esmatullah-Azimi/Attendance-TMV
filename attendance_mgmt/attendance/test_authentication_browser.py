import os
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone
from zk.user import User

from .download_credentials import store_chunk
from .fingerprint_service import template_key
from .models import Device, DeviceEnrollment, Employee, EmployeeExchange, ExchangeEntry, FingerprintTemplate
from .test_fingerprint_browser import expect, sync_playwright


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Requires Playwright and ATTENDANCE_RUN_BROWSER_TESTS=1.")
class AuthenticationBrowserTests(StaticLiveServerTestCase):
    def test_device_filter_and_themes(self):
        operator = get_user_model().objects.create_superuser(username="auth-browser")
        self.client.force_login(operator)
        employee = Employee.objects.create(first_name="Sample", last_name="Employee")
        with patch.dict(os.environ, {"ATTENDANCE_FINGERPRINT_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}):
            material = template_key()
            cipher = material[0]
            for number, label, card, password in ((1,"Country Representation",54363638,""),
                                                   (2,"Testing Device",0,"abc123"), (3,"Training Device",0,"****")):
                device = Device.objects.create(name=label, ip=f"192.0.2.{number}", password="0")
                link = DeviceEnrollment.objects.create(employee=employee, device=device, user_id="321",
                    verified_pin="321", uid=number, verified_uid=number, verified_name=str(employee))
                job = EmployeeExchange.objects.create(operator=operator, source=device, options={"essential": True})
                entry = ExchangeEntry.objects.create(job=job, device_id=device.pk, key=number, name=str(employee),
                    pin="321", employee_id=employee.pk, detail={"saved": True})
                terminal = SimpleNamespace(device=device, connection=SimpleNamespace(fingers=2),
                                           credential_card_counts={card: 1})
                store_chunk(terminal, f"TEST-{number}", [entry],
                            {number: User(number,str(employee),0,password,"","321",card)}, material)
                if number < 3:
                    from .fingerprint_config import template_context
                    nonce = bytes([number]) * 12
                    slot = 4 if number == 1 else 5
                    encrypted = nonce + cipher.encrypt(nonce,b"synthetic",template_context(link.pk,device.pk,slot))
                    FingerprintTemplate.objects.create(enrollment=link, slot=slot, algorithm=10,
                        finger="left_little" if number == 1 else "right_thumb", ciphertext=encrypted,
                        valid=True, source_uid=number, source_pin="321", source_serial=f"TEST-{number}",
                        captured_at=timezone.now(), verified_at=timezone.now(), synced_at=timezone.now())
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            context = browser.new_context(viewport={"width": 1360, "height": 900})
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                 "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
            page = context.new_page()
            page.goto(self.live_server_url + reverse("employee_details", args=[employee.pk]))
            panel = page.locator("[data-employee-authentication]")
            expect(panel.get_by_role("heading", name="Authentication Methods")).to_be_visible()
            expect(panel.locator(".auth-grid:visible")).to_have_count(1)
            expect(panel.locator(".auth-grid:visible")).to_contain_text("Secure backup available")
            expect(panel.locator(".auth-grid:visible")).to_contain_text("••••3638")
            self.assertNotIn("abc123", page.content())
            self.assertNotIn("54363638", page.content())
            path = Path(__file__).resolve().parents[2] / "artifacts" / "authentication-methods"
            capture = os.environ.get("ATTENDANCE_AUTH_SCREENSHOTS") == "1"
            if capture:
                path.mkdir(parents=True, exist_ok=True)
                panel.screenshot(path=path / "employee-details-authentication.png")
            panel.locator("select").select_option(label="Testing Device")
            expect(panel.locator(".auth-grid:visible")).to_contain_text("Not registered")
            expect(panel.locator("tbody tr:visible")).to_have_count(1)
            panel.locator("select").select_option(label="Training Device")
            expect(panel.locator(".auth-grid:visible")).to_contain_text("Reset required")
            page.set_viewport_size({"width": 390, "height": 844})
            page.emulate_media(color_scheme="dark")
            panel.locator("select").select_option(label="Testing Device")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            if capture:
                panel.screenshot(path=path / "employee-details-authentication-mobile-dark.png")
            browser.close()
