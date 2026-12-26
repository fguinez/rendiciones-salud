"""Web UI: the warning and the confirmation of a monto that may add up several boletas."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import httpx
import pytest
import uvicorn
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, expect

from conftest import render_pdf
from rendiciones.accounts import STATE_FILE, AccountService, LoginLog
from rendiciones.api import create_app
from rendiciones.automation.browser.session import BrowserOptions, BrowserSession
from rendiciones.config import CSRF_HEADER, CSRF_VALUE, Settings
from rendiciones.credentials import MemoryStore
from rendiciones.db import Repository
from rendiciones.domain import Status
from rendiciones.locking import AutomationLock
from rendiciones.recognition.rules import RuleBasedClassifier
from rendiciones.runner import bank_factory, clients_factory
from rendiciones.services import RendicionService

pytestmark = pytest.mark.browser

MISMATCH = "El monto escrito no coincide con las boletas"
WARNING = "El monto puede sumar más de una boleta"
MIN_CONTRAST = 4.5

CONTRAST = """(node) => {
  const canvas = Object.assign(document.createElement("canvas"), { width: 1, height: 1 });
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  const chain = [];
  for (let n = node; n; n = n.parentElement) chain.unshift(getComputedStyle(n).backgroundColor);
  const paint = (colors) => {
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, 1, 1);
    for (const color of colors) { ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1); }
    const [r, g, b] = [...ctx.getImageData(0, 0, 1, 1).data].map((v) => {
      const c = v / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const [low, high] = [paint(chain), paint([...chain, getComputedStyle(node).color])]
    .sort((a, b) => a - b);
  return (high + 0.05) / (low + 0.05);
}"""


def _boleta(detail: str, fecha: str) -> bytes:
    return render_pdf(
        "\n".join(
            [
                "CENTRO MÉDICO EJEMPLO",
                "RUT: 76.123.456-0",
                "BOLETA ELECTRÓNICA",
                f"FECHA: {fecha}",
                "PACIENTE: Juan Ficticio RUT: 11.111.111-1",
                f"{detail} $ 28.000",
                "TOTAL $ 28.000",
            ]
        )
    )


PAIR = {
    "manana.pdf": _boleta("CONSULTA MÉDICA", "05/10/2026"),
    "tarde.pdf": _boleta("CONSULTA CONTROL", "05/10/2026"),
}


@pytest.fixture
def session(tmp_path: Path) -> Iterator[BrowserSession]:
    """Headless bundled Chromium restricted to 127.0.0.1, with a throwaway profile."""
    options = BrowserOptions(
        profile_dir=tmp_path / "profile",
        headless=True,
        channel=None,
        allowed_hosts=frozenset({"127.0.0.1"}),
        default_timeout_ms=10_000,
    )
    browser = BrowserSession(options)
    try:
        _ = browser.context
    except PlaywrightError as exc:  # pragma: no cover - depends on the machine
        reason = f"Chromium de Playwright no disponible: {type(exc).__name__}"
        if os.environ.get("CI"):
            pytest.fail(reason)
        pytest.skip(reason)
    yield browser
    browser.close()


@pytest.fixture
def app_url(settings: Settings) -> Iterator[str]:
    """The app with fake portals, bank and keychain on a random local port."""

    def no_login(*_: object) -> tuple[bool, str]:
        raise AssertionError("UI tests must not log in")

    app = create_app(
        settings,
        RuleBasedClassifier(),
        accounts=AccountService(
            MemoryStore(),
            LoginLog(settings.data_dir / STATE_FILE),
            no_login,
            AutomationLock.for_data_dir(settings.data_dir),
        ),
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
def page(session: BrowserSession, app_url: str) -> Page:
    """The list with #1, two boletas that may be one (56.000), and #2, a lone boleta."""
    for boletas in (PAIR, {"sola.pdf": _boleta("CONSULTA MÉDICA", "12/10/2026")}):
        files = [("files", (name, pdf, "application/pdf")) for name, pdf in boletas.items()]
        httpx.post(
            f"{app_url}/api/uploads", files=files, headers={CSRF_HEADER: CSRF_VALUE}
        ).raise_for_status()
    page = session.context.new_page()
    page.goto(app_url)
    expect(page.locator("li.row")).to_have_count(2)
    return page


def _merge_into_lone_lista(page: Page) -> None:
    page.evaluate(
        """async () => {
          const { mergeInto, setStatus } = await import("/static/js/rendiciones/actions.js");
          const { setQuery } = await import("/static/js/rendiciones/store.js");
          setQuery({ view: "todas" });
          await setStatus([2], "lista", { message: "lista" });
          document.querySelector("#toasts").replaceChildren();
          await mergeInto(2, [1]);
        }"""
    )


def _open_panel(page: Page) -> None:
    page.click('li.row[data-id="1"] .row-main')
    expect(page.locator("#panel")).to_be_visible()


def test_list_tells_a_doubtful_amount_from_low_confidence(page: Page) -> None:
    """Both rows score 60%, but only the one that adds two boletas warns about its monto."""
    pair = page.locator('li.row[data-id="1"]')
    lone = page.locator('li.row[data-id="2"]')

    expect(pair.locator(".issue")).to_have_text(WARNING)
    expect(lone.locator(".issue")).to_contain_text("Confianza baja")


def test_review_dialog_warns_about_the_amount(session: BrowserSession, app_url: str) -> None:
    """The dialog shown after an upload names the problem on the group."""
    page = session.context.new_page()
    page.goto(app_url)

    page.locator('input[type="file"]:not([webkitdirectory])').set_input_files(
        [{"name": n, "mimeType": "application/pdf", "buffer": pdf} for n, pdf in PAIR.items()]
    )

    expect(page.locator("#batch-dialog .group-note.warn")).to_contain_text(WARNING)


def test_cancelling_keeps_the_borrador_and_the_focus(page: Page) -> None:
    """The dialog starts on Cancelar, and Escape changes nothing and returns the focus."""
    _open_panel(page)
    mark = page.get_by_role("button", name="Marcar lista para enviar")
    mark.focus()

    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="Cancelar")).to_be_focused()
    page.keyboard.press("Escape")

    expect(page.locator("#confirm-dialog")).to_be_hidden()
    expect(mark).to_be_focused()
    expect(page.locator("#panel .drawer-meta")).to_contain_text("Borrador")


def test_confirming_with_the_keyboard_marks_it_lista(page: Page) -> None:
    """Accepting the dialog confirms the monto, marks the rendición and drops the warning."""
    _open_panel(page)
    page.get_by_role("button", name="Marcar lista para enviar").focus()

    page.keyboard.press("Enter")
    expect(page.locator("#confirm-dialog")).to_contain_text("tarde.pdf · $ 28.000")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")

    expect(page.locator("#panel .drawer-meta")).to_contain_text("Lista")
    expect(page.locator("#panel .callout.amount")).to_have_count(0)


def test_panel_button_confirms_without_marking(page: Page) -> None:
    """Confirming clears the warning in both boxes, keeps the borrador and moves the focus on."""
    _open_panel(page)
    checklist = page.get_by_role("group", name="Qué falta antes de enviar")
    stops = checklist.get_by_role("list", name="Falta resolver")
    expect(stops.get_by_role("button", name=WARNING)).to_have_count(1)

    page.get_by_role("button", name="Confirmar $ 56.000").press("Enter")

    expect(page.locator("#panel .callout.amount")).to_have_count(0)
    expect(page.get_by_role("button", name="Marcar lista para enviar")).to_be_focused()
    expect(checklist).not_to_contain_text(WARNING)


def test_bulk_marking_asks_once_for_the_doubtful_ones(page: Page) -> None:
    """Marking several asks about the doubtful monto first, and cancelling marks none."""
    for rid in (1, 2):
        page.check(f'li.row[data-id="{rid}"] input')
    page.get_by_role("button", name="Marcar listas").click()
    dialog = page.locator("#confirm-dialog")
    expect(dialog).to_contain_text("¿Es correcto el monto de #1?")

    dialog.get_by_role("button", name="Cancelar").click()
    expect(page.locator("li.row .c-status", has_text="Borrador")).to_have_count(2)
    page.get_by_role("button", name="Marcar listas").click()
    dialog.get_by_role("button", name="Confirmar").click()

    page.click('[data-focus-key="view-listas"]')
    expect(page.locator("li.row .c-status", has_text="Lista")).to_have_count(2)


def test_undoing_a_merge_gives_back_lista(page: Page) -> None:
    """A lista rendición that a merge sent to borrador is lista again after Deshacer."""
    _merge_into_lone_lista(page)
    lone = page.locator('li.row[data-id="2"]')
    expect(lone.locator(".c-status")).to_contain_text("Borrador")

    page.get_by_role("button", name="Deshacer").last.click()

    expect(lone.locator(".c-status")).to_contain_text("Lista")


def test_sending_names_the_unconfirmed_amounts(page: Page, settings: Settings) -> None:
    """The dialog before sending lists the rendiciones whose monto nobody confirmed."""
    Repository(settings.db_path).transition(1, Status.LISTA, kind="estado", detail={})
    page.reload()
    expect(page.locator('li.row[data-id="1"] .c-status')).to_contain_text("Lista")

    page.get_by_role("button", name="Enviar y consultar estados").click()

    expect(page.locator("#confirm-dialog")).to_contain_text("hasta que confirmes su monto: #1.")
    expect(page.locator("#confirm-dialog")).to_contain_text("No hay rendiciones por enviar")


def test_pass_says_why_it_was_not_sent_and_how_to_fix_it(page: Page, settings: Settings) -> None:
    """After a pass the bar links to the rendición, whose panel says what is missing."""
    Repository(settings.db_path).transition(1, Status.LISTA, kind="estado", detail={})
    page.reload()

    page.get_by_role("button", name="Enviar y consultar estados").click()
    page.get_by_role("button", name="Enviar ahora").click()
    page.locator("#pipeline-warning").get_by_role("link", name="#1").click()

    panel = page.locator("#panel")
    expect(page.locator("#pipeline-queue")).to_contain_text("1 con monto por confirmar")
    expect(page.locator("#pipeline-status")).to_contain_text("sin enviar por monto sin confirmar")
    expect(panel.locator(".callout.amount")).to_contain_text("No se enviará hasta que lo confirmes")
    panel.get_by_role("button", name="Confirmar $ 56.000").click()
    expect(panel).to_contain_text("Sale en la próxima pasada de envío.")


def test_typed_amount_that_no_longer_matches_says_so(page: Page, settings: Settings) -> None:
    """Deleting a boleta after typing the monto shows a warning of its own."""
    service = RendicionService(settings, RuleBasedClassifier())
    service.edit(1, monto=56000)
    service.delete_document(service.repo.get_rendicion(1).documents[1].id)

    page.reload()

    expect(page.locator('li.row[data-id="1"] .issue')).to_have_text(MISMATCH)


def test_warning_survives_lista(page: Page, settings: Settings) -> None:
    """A rendición already lista with a doubtful monto keeps its warning."""
    Repository(settings.db_path).transition(1, Status.LISTA, kind="estado", detail={})

    page.reload()

    expect(page.locator('li.row[data-id="1"] .issue')).to_have_text(WARNING)
    expect(page.locator('li.row[data-id="1"] .c-status')).to_contain_text("Lista")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_warning_is_readable(page: Page, scheme: Literal["light", "dark"]) -> None:
    """The warning reaches 4.5:1 in the list, the panel and the dialog, which fits at 320 px."""
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    _open_panel(page)
    page.set_viewport_size({"width": 320, "height": 640})
    page.get_by_role("button", name="Marcar lista para enviar").click()
    dialog = page.locator("#confirm-dialog")
    expect(dialog).to_be_visible()

    ratios = {
        selector: page.eval_on_selector(selector, CONTRAST)
        for selector in (
            ".issue.amount",
            "#panel .callout.amount .callout-title",
            "#panel .callout.amount p + p",
            "#confirm-dialog .dialog-lead",
            "#confirm-dialog .amounts li li",
        )
    }

    assert {k: round(v, 2) for k, v in ratios.items() if v < MIN_CONTRAST} == {}
    assert dialog.evaluate("(d) => d.scrollWidth <= d.clientWidth")
