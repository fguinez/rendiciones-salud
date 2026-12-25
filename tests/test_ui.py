"""Web UI: contrast of the colour tokens and the Flujo editor in a real browser."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn
from playwright.sync_api import Page

from rendiciones.accounts import STATE_FILE, AccountService, LoginLog
from rendiciones.api import STATIC_DIR, create_app
from rendiciones.automation.browser.session import BrowserSession
from rendiciones.config import Settings
from rendiciones.credentials import MemoryStore
from rendiciones.locking import AutomationLock
from rendiciones.recognition.rules import RuleBasedClassifier
from rendiciones.runner import bank_factory, clients_factory

MIN_CONTRAST = 4.5
SURFACES = ("bg", "panel", "sunken", "hover")
TEXT_COLORS = ("muted", "accent", "ok", "warn", "bad")

Rgb = tuple[float, float, float]

BROKEN_BUTTONS = """() => {
  const shown = [...document.querySelectorAll("#view-flujo button")].filter((b) => b.offsetParent);
  const boxes = shown.map((b) => {
    const range = document.createRange();
    range.selectNodeContents(b);
    return range.getBoundingClientRect();
  });
  const overlap = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5
    && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
  return shown.filter((b, i) => b.scrollWidth > b.clientWidth
    || boxes.some((box, j) => j !== i && overlap(boxes[i], box))).map((b) => b.textContent);
}"""
FOCUSED = """() => {
  const node = document.activeElement.closest(".wf-node");
  return node && [node.dataset.key, document.activeElement.textContent];
}"""


def _rgb(value: str) -> Rgb:
    red, green, blue = (int(value[i : i + 2], 16) for i in (1, 3, 5))
    return red, green, blue


def _mix(color: Rgb, base: Rgb, share: float) -> Rgb:
    red, green, blue = (a * share + b * (1 - share) for a, b in zip(color, base, strict=True))
    return red, green, blue


def _contrast(first: Rgb, second: Rgb) -> float:
    def luminance(color: Rgb) -> float:
        channels = (c / 255 for c in color)
        red, green, blue = (
            c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
        )
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    low, high = sorted((luminance(first), luminance(second)))
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_color_tokens_meet_minimum_contrast(theme: str) -> None:
    """Text colours reach 4.5:1 on every surface, on a selected row and on their soft badge."""
    css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
    blocks = re.findall(r":root \{(.*?)\}", css, re.DOTALL)
    block = blocks[0 if theme == "light" else 1]
    colors = {k: _rgb(v) for k, v in re.findall(r"--([\w-]+): (#[0-9a-f]{6});", block)}
    soft = {
        name: _mix(colors[name], colors["panel"], int(share) / 100)
        for name, share in re.findall(
            r"--\w+-soft: color-mix\(in srgb, var\(--(\w+)\) (\d+)%, var\(--panel\)\)", block
        )
    }

    pairs = {(t, s): (colors[t], colors[s]) for t in TEXT_COLORS for s in SURFACES}
    pairs |= {(t, "selected row"): (colors[t], soft["accent"]) for t in TEXT_COLORS}
    pairs |= {(t, "soft"): (colors[t], soft[t]) for t in ("accent", "ok", "warn", "bad")}
    pairs |= {(t, f"{t}-text"): (colors[t], colors[f"{t}-text"]) for t in ("accent", "bad")}
    ratios = {pair: _contrast(*values) for pair, values in pairs.items()}

    assert {pair: round(r, 2) for pair, r in ratios.items() if r < MIN_CONTRAST} == {}


@pytest.fixture
def app_url(settings: Settings) -> Iterator[str]:
    """The app with fake portals, bank and keychain on a random local port."""

    def no_login(*_: object) -> tuple[bool, str]:
        raise AssertionError("UI tests must not log in")

    lock = AutomationLock.for_data_dir(settings.data_dir)
    log = LoginLog(settings.data_dir / STATE_FILE)
    app = create_app(
        settings,
        RuleBasedClassifier(),
        accounts=AccountService(MemoryStore(), log, no_login, lock),
        portal_clients=clients_factory("fake"),
        bank=bank_factory("fake", settings),
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def flujo(session: BrowserSession, app_url: str) -> Page:
    """The Flujo tab with the default workflow."""
    page = session.context.new_page()
    page.goto(f"{app_url}/#flujo")
    page.wait_for_selector(".wf-node")
    return page


@pytest.mark.browser
@pytest.mark.parametrize("width", [1366, 375])
def test_flujo_fits_without_broken_buttons(flujo: Page, width: int) -> None:
    """With every account in its own stage, the canvas fits and button labels don't collide."""
    flujo.set_viewport_size({"width": width, "height": 800})
    broken_default = flujo.evaluate(BROKEN_BUTTONS)

    for key in ("abono_colmena", "abono_chubb"):
        flujo.click(f'.wf-node[data-key="{key}"] button')

    assert broken_default == []
    assert flujo.locator(".wf-stage").count() == 4
    assert flujo.evaluate(BROKEN_BUTTONS) == []
    assert flujo.eval_on_selector(".wf-scroll", "(s) => s.scrollWidth <= s.clientWidth")


@pytest.mark.browser
def test_flujo_keeps_focus_on_the_moved_account(flujo: Page) -> None:
    """Keyboard moves keep the focus on the account, also when its button goes or is disabled."""
    steps = []
    flujo.focus('.wf-node[data-key="chubb"] button:has-text("Quitar")')

    for _ in range(4):
        with flujo.expect_response("**/api/workflow/check") as checked:
            flujo.keyboard.press("Enter")
        checked.value.finished()
        flujo.wait_for_function(
            "async () => !(await import('/static/js/flujo.js')).editor.checking"
        )
        steps.append(flujo.evaluate(FOCUSED))

    assert steps == [["chubb", "Agregar al final"], ["chubb", "←"], ["chubb", "←"], ["chubb", "→"]]


@pytest.mark.browser
def test_flujo_buttons_name_their_account(flujo: Page) -> None:
    """Each button's accessible name keeps its visible text and says which account it acts on."""
    names = flujo.eval_on_selector_all(
        ".wf-node button", "(all) => all.map((b) => b.getAttribute('aria-label'))"
    )

    assert names == [
        "Mover Colmena antes",
        "Mover Colmena después",
        "Quitar Colmena",
        "Mover Chubb antes",
        "Mover Chubb después",
        "Quitar Chubb",
        "Agregar al final Abono Colmena",
        "Agregar al final Abono Chubb",
    ]
