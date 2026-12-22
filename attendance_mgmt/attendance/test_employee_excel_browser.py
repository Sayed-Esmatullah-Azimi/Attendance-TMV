import os
from io import BytesIO
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from openpyxl import Workbook

from .employee_excel import HEADERS
from .models import Branch, Department
from .test_fingerprint_browser import expect, sync_playwright


@skipUnless(sync_playwright and os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") == "1",
            "Chrome browser tests require Playwright and ATTENDANCE_RUN_BROWSER_TESTS=1.")
class EmployeeExcelBrowserTests(StaticLiveServerTestCase):
    def test_import_updates_open_tree_without_navigation(self):
        self.client.force_login(get_user_model().objects.create_superuser(username="excel-browser"))
        branch = Branch.objects.create(type="school", branch_name="Country Representation")
        department = Department.objects.create(branch=branch, department_name="Testing")
        other = Branch.objects.create(type="school", branch_name="Other branch")
        Department.objects.create(branch=other, department_name="Another department")
        book = Workbook()
        book.active.title = "Employees"
        book.active.append(HEADERS)
        book.active.append(["00041", "Imported Sample"])
        fixture = BytesIO()
        book.save(fixture)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            context = browser.new_context(viewport={"width": 420, "height": 880}, color_scheme="dark")
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
            page = context.new_page()
            page.goto(f"{self.live_server_url}{reverse('departments')}?department={department.pk}")
            original_url = page.url
            extra_branch = page.locator(".department-tree > details").filter(has=page.get_by_role("link", name="Other branch"))
            extra_branch.evaluate("node => node.open = true")
            page.get_by_role("button", name="Import Employees", exact=True).click()
            dialog = page.locator("[data-employee-excel]")
            expect(dialog.get_by_text("Country Representation", exact=True)).to_be_visible()
            expect(dialog.get_by_role("button", name="Import", exact=True)).to_be_disabled()
            dialog.locator("input[type=file]").set_input_files(dict(name="employees.xlsx",
                mimeType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", buffer=fixture.getvalue()))
            dialog.get_by_role("button", name="Preview Import").click()
            expect(dialog.get_by_text("Imported Sample")).to_be_visible()
            dialog.get_by_role("button", name="Import", exact=True).click()
            expect(page.get_by_role("heading", name="Import Completed Successfully")).to_be_visible()
            page.get_by_role("button", name="OK", exact=True).click()
            expect(page.locator("[data-selected-employees]").get_by_text("Imported Sample")).to_be_visible()
            expect(page.locator("[data-selected-employee-count]")).to_have_text("(1)")
            expect(extra_branch).to_have_attribute("open", "")
            self.assertEqual(page.url, original_url)
            browser.close()
