import os, sys, tempfile, subprocess, time, urllib.request
from playwright.sync_api import sync_playwright

url = "http://127.0.0.1:5097"
with tempfile.TemporaryDirectory() as state, sync_playwright() as p:

    def start():
        proc = subprocess.Popen(
            [sys.executable, "app.py"],
            env=dict(os.environ, STATE_DIR=state, MODE="local", PORT="5097"),
        )
        for _ in range(50):
            if proc.poll() is not None:
                raise RuntimeError("Server exited")
            try:
                urllib.request.urlopen(url)
                return proc
            except OSError:
                time.sleep(0.1)
        proc.terminate()
        raise RuntimeError("Server timeout")

    server = start()
    try:
        browser = p.chromium.launch(executable_path=os.getenv("CHROMIUM"))
        page = browser.new_page()
        page.set_default_timeout(15000)
        errors = []
        page.on("pageerror", lambda e: errors.append(e))
        page.on("dialog", lambda d: d.accept())
        click = lambda selector: page.locator(selector).first.click(no_wait_after=True)
        wait = page.wait_for_selector
        for width in [1366, 768, 375]:
            page.set_viewport_size(dict(width=width, height=840))
            page.goto(url)
            wait("article")
            assert page.locator("article").count() == 6
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        click("#search button")
        click("article button")
        click("dialog a")
        click("#toggle")
        for k, v in dict(
            name="Arun Rao", email="arun@example.org", password="hotel-test-2026"
        ).items():
            page.fill("[name=" + k + "]", v)
        click("#submit")
        wait("body[data-role=guest]")
        wait("article button")
        click("article button")
        click("#book")
        wait('button:text-is("Cancel")')
        server.terminate()
        server.wait()
        server = start()
        page.reload()
        wait("text=Cancel")
        click("text=Cancel")
        wait("text=CANCELLED")
        click("text=Find a room")
        click("article button")
        click("#book")
        wait('button:text-is("Cancel")')

        def account(role):
            click("#logout")
            click("text=Sign in")
            click("[data-demo=" + role + "]")
            wait("#logout")

        account("staff")
        wait(".occupancy-card")
        assert page.locator(".occupancy-card").count() == 5
        click('button:text-is("Check in")')
        click('button:text-is("Check out")')
        wait("text=CHECKED OUT")
        account("admin")
        click("text=Manage")
        click("#add")
        for k, v in dict(
            id="901",
            name="Ocean Loft",
            details="Terrace",
            capacity="2",
            rate="2400",
            image="3",
        ).items():
            page.fill("[name=" + k + "]", v)
        click("#editor button")
        wait("text=Ocean Loft")
        click('.row:has-text("Ocean Loft") .edit')
        page.fill("[name=rate]", "3500")
        click("#editor button")
        wait("text=3,500")
        click('.row:has-text("Ocean Loft") .delete')
        wait("text=Ocean Loft", state="detached")
        page.select_option('#users .row:has-text("Arun") select', "staff")
        wait("text=Role saved")
        assert not errors, errors
        print(
            "PASS desktop/tablet/mobile, registration, booking, restart, cancellation, desk, room CRUD, role change"
        )
    finally:
        server.terminate()
        server.wait()
