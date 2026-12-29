"""Retake the website's extension-page screenshots from this example, end to end.

    uv run --with playwright --with pillow examples/extension_tour/capture_screenshots.py

Needs a built launcher (``cargo build -p ragbits``), the built chat UI and console, and Chromium for
Playwright (``uv run --with playwright playwright install --with-deps chromium``). The run starts
from an empty ``.ragbits/`` here, so it never touches anything but this example's own state: it
starts the launcher, creates the owner through the developer sign-in, plays the chat scenes,
stops, seeds a month of synthetic analytics (``python -m rb2.analytics seed``), restarts, plays
the console scenes and writes WebP files to ``website/assets/tour/``.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from PIL import Image
from playwright.sync_api import Page, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = ROOT / "website" / "assets" / "tour"
BASE = "http://localhost:8000"
VIEWPORT = {"width": 1280, "height": 760}
SCALE = 2
MAX_WIDTH = 1600  # the stored image; the page shows it at most 800 CSS px wide


# --------------------------------------------------------------------------------------------------
# The launcher
# --------------------------------------------------------------------------------------------------


class Launcher:
    def __init__(self) -> None:
        self.proc: subprocess.Popen[str] | None = None
        self.log: list[str] = []

    def start(self) -> str | None:
        """Start ``ragbits up`` here; return the owner-setup URL when the launcher prints one."""
        binary = ROOT / "target" / "debug" / "ragbits"
        self.proc = subprocess.Popen(
            [str(binary), "up"],
            cwd=HERE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        setup = None
        deadline = time.time() + 120
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.log.append(line)
            if match := re.search(r"(http://\S+/ragbits/setup\?token=[\w-]+)", line):
                setup = match.group(1)
            if "console   http" in line:
                break
            if time.time() > deadline:
                raise RuntimeError("the launcher did not come up:\n" + "".join(self.log[-30:]))
        time.sleep(2)
        return setup

    def stop(self) -> None:
        if self.proc is None:
            return
        os.killpg(self.proc.pid, signal.SIGTERM)
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc = None
        time.sleep(3)


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------


def save(page: Page, name: str, *, clip: dict | None = None, full_page: bool = False) -> None:
    png = page.screenshot(clip=clip, full_page=full_page)
    image = Image.open(io.BytesIO(png)).convert("RGB")
    if image.width > MAX_WIDTH:
        image = image.resize((MAX_WIDTH, round(image.height * MAX_WIDTH / image.width)), Image.LANCZOS)
    image.save(OUT / f"{name}.webp", "WEBP", quality=82, method=6)
    print("  saved", name)


@contextmanager
def step(name: str) -> Iterator[None]:
    """One scene: a UI change that breaks it is reported and the run goes on with the next one."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 — report and keep the other screenshots coming
        print(f"  ! {name} failed: {type(exc).__name__}: {str(exc).splitlines()[0]}")


def new_chat(page: Page) -> None:
    page.goto(BASE + "/")
    page.wait_for_timeout(1800)
    skip = page.get_by_role("button", name="Skip")
    if skip.count():
        skip.first.click()
        page.wait_for_timeout(400)


def send(page: Page, text: str, wait: int = 4500) -> None:
    box = page.get_by_placeholder("Message the agent", exact=False)
    box.fill(text)
    box.press("Enter")
    page.wait_for_timeout(wait)


def workspace(page: Page, title: str) -> None:
    page.locator(f'[title="{title}"]').first.click()
    page.wait_for_timeout(1500)


def console(page: Page, path: str, wait: int = 3500) -> None:
    page.goto(f"{BASE}/admin/{path}")
    page.wait_for_timeout(wait)


def scroll_to(page: Page, text: str, *, last: bool = False) -> None:
    """Bring the element showing ``text`` to the top of the viewport."""
    found = page.get_by_text(text, exact=True)
    (found.last if last else found.first).evaluate("e => e.scrollIntoView({block: 'start'})")
    page.wait_for_timeout(500)


# --------------------------------------------------------------------------------------------------
# Scenes
# --------------------------------------------------------------------------------------------------


def sign_in(page: Page, setup_url: str | None) -> None:
    page.goto(setup_url or BASE + "/admin/")
    page.wait_for_timeout(2000)
    if page.get_by_text("Continue with Developer").count():
        page.get_by_text("Continue with Developer").click()
        page.wait_for_timeout(1500)
    save(page, "auth-developer-sign-in")
    page.get_by_placeholder("ada@example.com").fill("maya@acme.example")
    page.get_by_placeholder("Ada Lovelace").fill("Maya Nowak")
    page.get_by_placeholder("comma-separated").first.fill("support")
    boxes = page.locator("input[type=checkbox]")
    for i in range(boxes.count()):
        boxes.nth(i).check()
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.wait_for_timeout(3000)


def chat_scenes(page: Page) -> None:
    # The first visit opens the tour (onboarding).
    page.goto(BASE + "/")
    page.wait_for_timeout(2500)
    save(page, "onboarding-tour")
    page.get_by_role("button", name="Skip").click()
    page.wait_for_timeout(500)

    new_chat(page)
    workspace(page, "What's new")
    save(page, "onboarding-whats-new")

    # connections
    new_chat(page)
    send(page, "Where is my order A-10432?")
    save(page, "connections-tool-call")
    workspace(page, "Connections")
    save(page, "connections-panel")

    # skills (and the whale's achievement)
    new_chat(page)
    send(page, "I'd like a refund for order A-10432")
    save(page, "skills-refund")
    workspace(page, "Skills")
    page.get_by_role("tab", name="Core").click()
    page.wait_for_timeout(500)
    save(page, "skills-panel")

    # memory
    new_chat(page)
    send(page, "Remember that I manage the Kraków office and prefer answers in bullet points", wait=6000)
    save(page, "memory-saved")
    workspace(page, "Memory")
    save(page, "memory-panel")

    # vector_store, through the agent's search_docs tool
    for question in ("How do I reset my password?", "How do I set up SSO?", "How do I find my invoices?"):
        new_chat(page)
        send(page, question)
    save(page, "vector-store-answer")

    # files
    new_chat(page)
    send(page, "Export this week's support report", wait=6000)
    save(page, "files-card")

    # breakdown
    new_chat(page)
    send(page, "Break down our migration to the Pro plan", wait=6000)
    save(page, "breakdown-canvas")

    # feedback
    with step("feedback"):
        new_chat(page)
        send(page, "What does the Pro plan include?")
        page.locator('[aria-label="Bad response"]').last.click()
        page.wait_for_timeout(1000)
        page.get_by_text("Incomplete", exact=True).click()
        page.get_by_placeholder("What went wrong?", exact=False).fill("It didn't mention the price for 40 seats.")
        page.wait_for_timeout(400)
        save(page, "feedback-reason")
        page.locator("button:text-is('Send')").last.click()
        page.wait_for_timeout(1000)

    # shares
    with step("shares"):
        page.get_by_role("button", name="Share").first.click()
        page.wait_for_timeout(1200)
        save(page, "shares-dialog")
        page.keyboard.press("Escape")

    # bugreports
    with step("bugreports"):
        page.get_by_role("button", name="Report").first.click()
        page.wait_for_timeout(1000)
        page.get_by_role("button", name="All", exact=True).click()
        page.get_by_role("button", name="Next", exact=True).click()
        page.wait_for_timeout(1000)
        page.get_by_placeholder("What happened?", exact=False).fill(
            "Asked about Pro for 40 seats; the answer gave the per-seat price but no total."
        )
        save(page, "bugreports-form")
        page.keyboard.press("Escape")

    # search
    with step("search"):
        new_chat(page)
        page.get_by_role("button", name="Search conversations").click()
        page.wait_for_timeout(600)
        page.keyboard.type("refund")
        page.wait_for_timeout(1800)
        save(page, "search-dialog")
        page.keyboard.press("Escape")

    # settings
    new_chat(page)
    workspace(page, "Settings")
    save(page, "settings-panel")

    # pets
    new_chat(page)
    workspace(page, "Pets")
    save(page, "pets-panel")

    new_chat(page)
    page.get_by_role("button", name="Expand sidebar").click()
    page.wait_for_timeout(600)
    save(page, "chat-home")
    page.get_by_role("button", name="Collapse sidebar").first.click()


def console_scenes(page: Page) -> None:
    console(page, "")
    save(page, "console-overview")

    console(page, "analytics", wait=5000)
    save(page, "analytics-console")

    console(page, "reports")
    save(page, "reports-console")

    # vector_store: browse the index and search it
    console(page, "vector-store")
    save(page, "vector-store-console")

    # workflows: run the inline digest three times, then show the page and the last result
    with step("workflows"):
        console(page, "workflows")
        for _ in range(3):
            page.locator('button[title="Run now"]').first.click()
            page.wait_for_timeout(800)
            page.locator("button:visible", has_text="Run now").last.click()
            page.wait_for_timeout(1500)
            save(page, "workflows-run")
            page.get_by_role("button", name="Close").first.click()
            page.wait_for_timeout(500)
        console(page, "workflows")
        save(page, "workflows-console")

    # simulations: a two-task scenario against the offline target
    with step("simulations"):
        console(page, "simulations")
        form = page.locator("main input:visible, main textarea:visible")
        form.nth(0).fill("Late kettle refund")
        page.get_by_placeholder("Who the simulated user is", exact=False).fill(
            "A customer whose kettle arrived two weeks ago; polite, writes short messages."
        )
        page.get_by_placeholder("What the simulated user is trying to get done").first.fill(
            "Find out how long they have to return the kettle"
        )
        page.get_by_placeholder("Text the reply must contain").first.fill("30 days")
        page.get_by_role("button", name="Add task").click()
        page.wait_for_timeout(400)
        goals = page.get_by_placeholder("What the simulated user is trying to get done")
        goals.last.fill("Ask what proof of purchase is needed")
        page.get_by_placeholder("Text the reply must contain").last.fill("receipt")
        page.get_by_role("button", name="Start run").click()
        page.wait_for_timeout(6000)
        page.get_by_text("Late kettle refund").last.click()
        page.wait_for_timeout(1500)
        scroll_to(page, "Late kettle refund", last=True)
        save(page, "simulations-run")

    # evaluations: does an answer cite the help centre, and how many tools did it take
    with step("evaluations"):
        console(page, "evaluations")
        page.get_by_label("Name", exact=True).fill("Help-centre answers")
        page.get_by_label("Check name", exact=True).fill("cites_source")
        page.locator("main select:visible").first.select_option(label="Cites a help-centre source · v1")
        page.get_by_label("Minimum score", exact=True).fill("1")
        page.get_by_role("button", name="Add metric").click()
        page.wait_for_timeout(300)
        page.get_by_label("Check name", exact=True).last.fill("tool_calls")
        page.locator("main select:visible").last.select_option(label="Tool call count · v1")
        page.get_by_role("button", name="Save definition").click()
        page.wait_for_timeout(1500)
        page.get_by_role("button", name="Queue run").first.click()
        page.wait_for_timeout(8000)
        page.get_by_role("button", name="Refresh runs").click()
        page.wait_for_timeout(1500)
        scroll_to(page, "Run history")
        save(page, "evaluations-run")

    console(page, "pets")
    save(page, "pets-console")

    console(page, "access/roles")
    scroll_to(page, "Project roles", last=True)
    save(page, "permissions-console")

    console(page, "plugins")
    save(page, "plugins-console")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep-state", action="store_true", help="reuse .ragbits/ instead of starting empty")
    args = parser.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    if not args.keep_state:
        shutil.rmtree(HERE / ".ragbits", ignore_errors=True)
    state = HERE / ".ragbits" / "capture-session.json"

    launcher = Launcher()
    setup = launcher.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE)
            page = ctx.new_page()
            print("sign-in")
            sign_in(page, setup)
            print("chat")
            chat_scenes(page)
            ctx.storage_state(path=str(state))
            browser.close()
        launcher.stop()

        print("seeding a month of analytics")
        subprocess.run(
            [sys.executable, "-m", "rb2.analytics", "--db", str(HERE / ".ragbits/state/ragbits.redb"), "seed",
             "--conversations", "420", "--days", "30", "--agent", "helpdesk"],
            check=True,
            stdout=subprocess.DEVNULL,
        )  # fmt: skip
        launcher.start()

        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=SCALE, storage_state=str(state))
            page = ctx.new_page()
            print("console")
            console_scenes(page)
            browser.close()
    finally:
        launcher.stop()


if __name__ == "__main__":
    main()
