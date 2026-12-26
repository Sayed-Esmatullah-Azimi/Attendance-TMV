import os
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase

from .models import Branch, Device

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


class MaarifThemeBrowserTests(StaticLiveServerTestCase):
    def test_shared_theme_and_responsive_pages(self):
        if not sync_playwright or os.environ.get("ATTENDANCE_RUN_BROWSER_TESTS") != "1":
            self.skipTest("Playwright browser test is optional.")
        user = get_user_model().objects.create_superuser(username="theme-admin", email="theme@example.test", password="test-password")
        self.client.force_login(user)
        branch = Branch.objects.create(branch_name="Long Institutional Branch Name", type="school")
        Device.objects.create(name="Long Institutional Device Name", ip="192.0.2.20", password="secret", branch=branch)
        output = os.environ.get("ATTENDANCE_THEME_SCREENSHOT_DIR")
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1366, "height": 900})
            context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value, "url": self.live_server_url}])
            page = context.new_page()
            page.goto(self.live_server_url + "/")
            self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), "maarif")
            self.assertEqual(page.locator(".topbar .header-brand .official-logo:visible").count(), 1)
            self.assertEqual(page.locator(".app-sidebar .task-link-icon").count() > 0, True)
            page.locator(".topbar .theme-menu > summary").click()
            page.get_by_role("button", name="Dark theme").first.click()
            self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), "dark")
            self.assertTrue(page.locator(".topbar [data-theme-choice=dark]").evaluate("node => node.classList.contains('is-active')"))
            page.wait_for_timeout(350)
            if output:
                page.screenshot(path=str(Path(output) / "devices-dark-1366.png"), full_page=True)
            page.reload()
            self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), "dark")
            page.locator(".topbar .theme-menu > summary").click()
            page.get_by_role("button", name="Light theme").first.click()
            self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), "light")
            page.wait_for_timeout(350)
            if output:
                page.screenshot(path=str(Path(output) / "devices-light-1366.png"), full_page=True)
            page.locator(".topbar .theme-menu > summary").click()
            page.get_by_role("button", name="Maarif theme").first.click()
            page.wait_for_timeout(350)
            page.emulate_media(color_scheme="dark")
            page.locator(".topbar .theme-menu > summary").click()
            page.get_by_role("button", name="Auto theme").first.click()
            self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), "auto")
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).colorScheme"), "dark")
            page.locator(".topbar .theme-menu > summary").click()
            page.get_by_role("button", name="Maarif theme").first.click()
            page.wait_for_timeout(350)

            paths = ("/", "/polls/", "/transfers/", "/branches/", "/departments/", "/employees/", "/employees/add/", "/admin/")
            for path in paths:
                response = page.goto(self.live_server_url + path)
                self.assertEqual(response.status, 200, path)
                self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), "maarif", path)
                if path == "/admin/":
                    self.assertNotIn("WELCOME", page.locator("#user-tools").inner_text().upper())
                    self.assertEqual([text.strip() for text in page.locator("#user-tools .account-menu a").all_text_contents()], ["Back to Workspace", "Change Password"])
                    self.assertEqual([text.strip() for text in page.locator("#user-tools .account-menu button").all_text_contents()], ["Log Out"])
                for width in (1920, 1440, 1366, 1024, 768, 390, 320):
                    page.set_viewport_size({"width": width, "height": 900})
                    metrics = page.evaluate("""() => ({
                        width: innerWidth,
                        document: document.documentElement.scrollWidth,
                        body: document.body.scrollWidth,
                        activeTheme: document.querySelectorAll('.theme-switcher button.is-active').length,
                    })""")
                    self.assertLessEqual(metrics["document"], width + 1, (path, metrics))
                    self.assertLessEqual(metrics["body"], width + 1, (path, metrics))
                    if path in ("/", "/admin/"):
                        header = page.locator(".topbar" if path == "/" else "#header")
                        header_box = header.bounding_box()
                        self.assertGreaterEqual(header_box["height"], 56, (path, width))
                        self.assertLessEqual(header_box["height"], 64, (path, width))
                        for control in header.locator(".header-menu > summary").all():
                            control_box = control.bounding_box()
                            self.assertGreaterEqual(control_box["y"], header_box["y"] - 1, (path, width, control_box))
                            self.assertLessEqual(control_box["y"] + control_box["height"], header_box["y"] + header_box["height"] + 1, (path, width, control_box))
                        for menu in header.locator("[data-header-menu]").all():
                            menu.locator("summary").click()
                            panel = menu.locator(".header-menu-panel")
                            panel.wait_for(state="visible")
                            box = panel.bounding_box()
                            self.assertGreaterEqual(box["x"], 0, (path, width, box))
                            self.assertLessEqual(box["x"] + box["width"], width + 1, (path, width, box))
                            self.assertGreaterEqual(box["y"], 0, (path, width, box))
                            self.assertLessEqual(box["y"] + box["height"], 901, (path, width, box))
                            if "theme-menu" in menu.get_attribute("class"):
                                self.assertEqual(panel.locator("[data-theme-choice=maarif] .menu-check").evaluate("node => getComputedStyle(node).visibility"), "visible")
                            if output and path == "/admin/" and width == 390:
                                name = "theme" if "theme-menu" in menu.get_attribute("class") else "account"
                                page.screenshot(path=str(Path(output) / f"administration-{name}-menu-390.png"), full_page=True)
                            menu.locator("summary").click()
                    if output and path in ("/", "/admin/") and width in (1366, 390):
                        name = "devices" if path == "/" else "administration"
                        page.screenshot(path=str(Path(output) / f"{name}-{width}.png"), full_page=True)
            for theme in ("light", "dark", "auto"):
                page.evaluate("theme => localStorage.setItem('attendflow-theme', theme)", theme)
                for path in ("/", "/transfers/", "/employees/", "/admin/"):
                    page.goto(self.live_server_url + path)
                    self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme, (theme, path))
                    for width in (1366, 390, 320):
                        page.set_viewport_size({"width": width, "height": 900})
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width + 1, (theme, path, width))
            page.evaluate("localStorage.setItem('attendflow-theme', 'maarif')")
            page.goto(self.live_server_url + "/")
            page.set_viewport_size({"width": 390, "height": 900})
            page.get_by_role("button", name="Open navigation").click()
            self.assertTrue(page.locator("#workspace-navigation").evaluate("node => node.open"))
            self.assertEqual(page.locator("#workspace-navigation [data-theme-choice]").count(), 4)
            page.keyboard.press("Escape")
            page.set_viewport_size({"width": 1366, "height": 900})
            page.locator("[data-sidebar-toggle]").click()
            self.assertTrue(page.locator(".app-shell").evaluate("node => node.classList.contains('is-sidebar-collapsed')"))
            page.reload()
            self.assertTrue(page.locator(".app-shell").evaluate("node => node.classList.contains('is-sidebar-collapsed')"))
            guest = browser.new_context(viewport={"width": 390, "height": 900})
            login = guest.new_page()
            self.assertEqual(login.goto(self.live_server_url + "/admin/login/").status, 200)
            self.assertLessEqual(login.evaluate("document.documentElement.scrollWidth"), 391)
            self.assertEqual(login.locator("[data-theme-choice]").count(), 4)
            login.locator(".theme-menu > summary").click()
            login.get_by_role("button", name="Dark theme").click()
            login.reload()
            self.assertEqual(login.evaluate("document.documentElement.dataset.theme"), "dark")
            login.locator(".theme-menu > summary").click()
            login.get_by_role("button", name="Maarif theme").click()
            login.wait_for_timeout(350)
            login.set_viewport_size({"width": 320, "height": 900})
            self.assertLessEqual(login.evaluate("document.documentElement.scrollWidth"), 321)
            login.set_viewport_size({"width": 390, "height": 900})
            if output:
                login.screenshot(path=str(Path(output) / "login-390.png"), full_page=True)
            guest.close()
            browser.close()
