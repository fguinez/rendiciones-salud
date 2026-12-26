"""Web UI: using one orden médica in several rendiciones."""

from __future__ import annotations

import io
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import httpx
import pillow_heif
import pytest
import uvicorn
from PIL import Image
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, expect

from conftest import fixture_text, render_pdf
from rendiciones.accounts import STATE_FILE, AccountService, LoginLog
from rendiciones.api import create_app
from rendiciones.automation.browser.session import BrowserOptions, BrowserSession
from rendiciones.config import CSRF_HEADER, CSRF_VALUE, Settings
from rendiciones.credentials import MemoryStore
from rendiciones.locking import AutomationLock
from rendiciones.recognition.rules import RuleBasedClassifier
from rendiciones.runner import bank_factory, clients_factory

pytestmark = [pytest.mark.browser, pytest.mark.usefixtures("order_ocr")]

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


BOLETA = fixture_text("boleta_laboratorio")
OTHER_BOLETA = (
    BOLETA.replace("000981", "000982")
    .replace("76.123.456-0", "22.333.444-K")
    .replace("03/10/2026", "20/12/2026")
)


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
    """Panel of #1, a boleta with its order; #2 is another boleta."""
    uploads = (
        {"boleta.pdf": BOLETA, "orden.pdf": fixture_text("orden_medica")},
        {"otra.pdf": OTHER_BOLETA},
    )
    for texts in uploads:
        files = [("files", (n, render_pdf(t), "application/pdf")) for n, t in texts.items()]
        httpx.post(
            f"{app_url}/api/uploads", files=files, headers={CSRF_HEADER: CSRF_VALUE}
        ).raise_for_status()
    page = session.context.new_page()
    page.goto(f"{app_url}/#rendiciones?r=1")
    expect(page.locator("#panel")).to_be_visible()
    return page


def _open_dialog(page: Page, name: str = "orden.pdf") -> Locator:
    page.get_by_role("button", name=f"Más acciones para {name}").click()
    page.get_by_role("menuitem", name="Usar también en…").click()
    dialog = page.get_by_role("dialog", name="Usar esta orden en otras rendiciones")
    expect(dialog).to_be_visible()
    return dialog


def _share(page: Page) -> None:
    dialog = _open_dialog(page)
    dialog.get_by_role("checkbox", name="#2").check()
    dialog.get_by_role("checkbox", name="Revisé el archivo completo").check()
    dialog.get_by_role("button", name="Usar en las elegidas").click()
    expect(dialog).to_be_hidden()


def test_order_is_shared_with_the_keyboard(page: Page) -> None:
    """The whole path works without a mouse, and focus returns to where it started."""
    more = page.get_by_role("button", name="Más acciones para orden.pdf")
    more.focus()
    page.keyboard.press("Enter")
    page.get_by_role("menuitem", name="Usar también en…").focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="Usar esta orden en otras rendiciones")
    dialog.get_by_role("checkbox", name="#2").focus()
    page.keyboard.press("Space")
    page.keyboard.press("Tab")
    page.keyboard.press("Space")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")

    expect(dialog).to_be_hidden()
    expect(more).to_be_focused()
    expect(page.get_by_text("Orden compartida con 1 rendición")).to_be_visible()


def test_sharing_needs_a_choice_and_a_confirmation(page: Page) -> None:
    """Nothing is sent until a rendición is chosen and the file is confirmed as an order."""
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if r.method == "POST" else None)
    dialog = _open_dialog(page)
    save = dialog.get_by_role("button", name="Usar en las elegidas")
    save.click()
    expect(dialog.get_by_role("alert")).to_have_text("Elige al menos una rendición")
    dialog.get_by_role("checkbox", name="#2").check()

    save.click()

    expect(dialog.get_by_role("alert")).to_have_text("Confirma que revisaste el archivo")
    expect(dialog.get_by_role("checkbox", name="Revisé el archivo completo")).to_be_focused()
    assert requests == []


def test_escape_leaves_everything_as_it_was(page: Page) -> None:
    """Esc closes only the dialog and gives the focus back."""
    dialog = _open_dialog(page)

    page.keyboard.press("Escape")

    expect(dialog).to_be_hidden()
    expect(page.locator("#panel")).to_be_visible()
    expect(page.get_by_role("button", name="Más acciones para orden.pdf")).to_be_focused()


def test_boleta_cannot_be_shared_from_the_menu(page: Page) -> None:
    """The entry is there for a boleta, disabled and with the reason."""
    page.get_by_role("button", name="Más acciones para boleta.pdf").click()

    item = page.get_by_role("menuitem", name="Usar también en…")

    expect(item).to_have_attribute("aria-disabled", "true")
    expect(item).to_have_attribute("title", "Solo para órdenes médicas")


def test_refusal_of_the_server_is_explained_in_the_dialog(page: Page, app_url: str) -> None:
    """A boleta relabelled as an order is refused, and the dialog says why."""
    documents = httpx.get(f"{app_url}/api/rendiciones/1").json()["documents"]
    boleta = next(d for d in documents if d["original_name"] == "boleta.pdf")
    body = {"doc_type": "orden_medica", "monto": None, "folio": None}
    httpx.patch(
        f"{app_url}/api/documents/{boleta['id']}", json=body, headers={CSRF_HEADER: CSRF_VALUE}
    ).raise_for_status()
    page.reload()
    dialog = _open_dialog(page, "boleta.pdf")
    dialog.get_by_role("checkbox", name="#2").check()
    dialog.get_by_role("checkbox", name="Revisé el archivo completo").check()

    dialog.get_by_role("button", name="Usar en las elegidas").click()

    expect(dialog.get_by_role("alert")).to_contain_text("menciona montos o un pago")
    expect(dialog).to_be_visible()


def test_shared_order_links_to_the_other_rendicion(page: Page) -> None:
    """The line under the order opens the other rendición, which points back."""
    _share(page)

    page.get_by_role("button", name="Abrir la rendición #2").click()

    expect(page.locator("#panel")).to_contain_text("Rendición #2")
    expect(page.get_by_role("button", name="Abrir la rendición #1")).to_be_visible()


def test_shared_order_is_taken_out_of_one_rendicion(page: Page) -> None:
    """It cannot be moved or deleted while shared, only taken out of this rendición."""
    _share(page)
    expect(page.get_by_role("button", name="Mover orden.pdf a…")).to_have_count(0)
    page.get_by_role("button", name="Más acciones para orden.pdf").click()
    expect(page.get_by_role("menuitem", name="Eliminar documento")).to_have_attribute(
        "aria-disabled", "true"
    )

    page.get_by_role("menuitem", name="Quitar de esta rendición").click()

    expect(page.locator("#panel .doc-item")).to_have_count(1)
    page.click('li.row[data-id="2"] .row-main')
    expect(page.locator("#panel")).to_contain_text("orden.pdf")


def test_rendiciones_with_a_shared_order_are_not_merged(page: Page) -> None:
    """Merging would leave the order behind, so it is not offered in the review of an upload."""
    _share(page)

    page.evaluate(
        """async () => {
          const { openBatchReview } = await import("/static/js/rendiciones/batch.js");
          const { state } = await import("/static/js/rendiciones/store.js");
          openBatchReview({ docIds: state.items.flatMap((r) => r.documents.map((d) => d.id)) });
        }"""
    )

    expect(page.locator("#g-title-1")).to_be_visible()
    expect(page.get_by_role("button", name="Unir con…")).to_have_count(0)


def _send_first(page: Page, app_url: str) -> None:
    """Share the order, register a request for #1 and reload the panel of #2."""
    _share(page)
    headers = {CSRF_HEADER: CSRF_VALUE}
    httpx.post(
        f"{app_url}/api/rendiciones/1/status", json={"status": "lista"}, headers=headers
    ).raise_for_status()
    httpx.post(
        f"{app_url}/api/rendiciones/1/submissions",
        json={"portal": "colmena", "request_id": "COLMENA-00001"},
        headers=headers,
    ).raise_for_status()
    page.goto(f"{app_url}/#rendiciones?r=2")
    page.reload()
    expect(page.locator("#panel")).to_contain_text("Rendición #2")


def _compare(page: Page) -> Locator:
    page.get_by_role("button", name="Comparar con #1").click()
    dialog = page.get_by_role("dialog", name="¿#2 y #1 son gastos distintos?")
    expect(dialog).to_be_visible()
    return dialog


def _open_files(page: Page, dialog: Locator) -> None:
    """Open every file of the comparison, which is what counts without a PDF viewer."""
    for link in dialog.get_by_role("link", name="Abrir").all():
        with page.expect_popup() as popup:
            link.click()
        popup.value.close()


def test_expenses_are_compared_with_the_keyboard(page: Page, app_url: str) -> None:
    """Both sides are shown, and only the explicit statement lets the second one go."""
    _send_first(page, app_url)
    expect(page.locator("#panel")).to_contain_text("Falta compararla con #1")
    page.get_by_role("button", name="Comparar con #1").focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name="¿#2 y #1 son gastos distintos?")
    for text in ("otra.pdf", "boleta.pdf", "000982", "000981", "03/10/2026", "20/12/2026"):
        expect(dialog).to_contain_text(text.lstrip("0"))
    expect(dialog.get_by_role("group", name="Por qué podrían ser")).to_contain_text("un monto")
    save = dialog.get_by_role("button", name="Confirmar que son distintos")
    save.focus()
    page.keyboard.press("Enter")
    expect(dialog.get_by_role("alert")).to_have_text("Antes de confirmar, mira o abre cada archivo")
    expect(dialog.get_by_role("link", name="Abrir").first).to_be_focused()
    _open_files(page, dialog)
    save.focus()
    page.keyboard.press("Enter")
    expect(dialog.get_by_role("alert")).to_have_text("Confirma que miraste los archivos")
    expect(dialog.get_by_role("checkbox")).to_be_focused()

    page.keyboard.press("Space")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")

    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Confirmaste que es un gasto distinto de")).to_be_visible()
    expect(page.locator("#panel")).not_to_contain_text("Falta compararla")
    expect(page.get_by_role("button", name="#1", exact=True)).to_be_focused()


def test_pending_comparison_needs_attention_and_survives_errors(page: Page, app_url: str) -> None:
    """A ``lista`` that waits is in "Requiere atención", and the list loads without comparisons."""
    _send_first(page, app_url)
    httpx.post(
        f"{app_url}/api/rendiciones/2/status",
        json={"status": "lista"},
        headers={CSRF_HEADER: CSRF_VALUE},
    ).raise_for_status()

    page.goto(f"{app_url}/#rendiciones?view=atencion")
    page.reload()

    expect(page.locator('li.row[data-id="2"]')).to_contain_text("Falta compararla con #1")
    page.route("**/api/comparisons", lambda route: route.fulfill(status=404, json={}))
    page.goto(f"{app_url}/#rendiciones?view=todas")
    page.reload()
    expect(page.locator("li.row")).to_have_count(2)


def test_comparison_that_changed_is_shown_again(page: Page, app_url: str) -> None:
    """If a value changes while the person looks, it is not confirmed and the new one appears."""
    _send_first(page, app_url)
    dialog = _compare(page)
    httpx.patch(
        f"{app_url}/api/rendiciones/2",
        json={"monto": 28000},
        headers={CSRF_HEADER: CSRF_VALUE},
    ).raise_for_status()
    _open_files(page, dialog)
    dialog.get_by_role("checkbox").check()

    dialog.get_by_role("button", name="Confirmar que son distintos").click()

    expect(dialog.get_by_role("alert")).to_contain_text("vuelve a compararlas")
    expect(dialog).to_contain_text("28.000")
    expect(dialog.get_by_role("checkbox")).not_to_be_checked()
    expect(dialog.get_by_role("checkbox")).to_be_disabled()


def test_context_menu_is_not_opening_the_file(page: Page, app_url: str) -> None:
    """A right click on "Abrir" shows nothing, so the box stays disabled."""
    _send_first(page, app_url)
    dialog = _compare(page)

    for link in dialog.get_by_role("link", name="Abrir").all():
        link.click(button="right")

    expect(dialog.get_by_role("status")).to_contain_text("otra.pdf (#2), boleta.pdf (#1)")
    expect(dialog.get_by_role("checkbox")).to_be_disabled()


def test_comparison_confirmed_in_another_tab_closes(page: Page, app_url: str) -> None:
    """If it was changed and confirmed meanwhile, the dialog closes instead of going dead."""
    _send_first(page, app_url)
    dialog = _compare(page)
    _open_files(page, dialog)
    dialog.get_by_role("checkbox").check()
    api = httpx.Client(base_url=app_url, headers={CSRF_HEADER: CSRF_VALUE})
    api.patch("/api/rendiciones/2", json={"monto": 28000}).raise_for_status()
    url = "/api/rendiciones/2/comparisons/1"
    api.post(url, json={"token": api.get(url).json()["token"]}).raise_for_status()

    dialog.get_by_role("button", name="Confirmar que son distintos").click()

    expect(dialog).to_be_hidden()
    expect(page.get_by_text("Confirmaste que es un gasto distinto de")).to_be_visible()


def _replace_boleta(app_url: str, rendicion_id: int, name: str, color: str) -> None:
    """Leave a HEIC photo as the only boleta of a rendición."""
    api = httpx.Client(base_url=app_url, headers={CSRF_HEADER: CSRF_VALUE})
    heic = io.BytesIO()
    pillow_heif.from_pillow(Image.new("RGB", (600, 800), color)).save(heic, format="HEIF")
    api.post("/api/uploads", files=[("files", (name, heic.getvalue()))]).raise_for_status()
    documents = [d for r in api.get("/api/rendiciones").json() for d in r["documents"]]
    [photo] = [d for d in documents if d["original_name"] == name]
    api.post(
        f"/api/documents/{photo['id']}/move", json={"rendicion_id": rendicion_id}
    ).raise_for_status()
    for d in api.get(f"/api/rendiciones/{rendicion_id}").json()["documents"]:
        if d["original_name"] in ("boleta.pdf", "otra.pdf"):
            api.delete(f"/api/documents/{d['id']}").raise_for_status()


def test_photos_count_once_they_were_on_screen(page: Page, app_url: str) -> None:
    """HEIC photos are shown, and the box opens only after scrolling to each one."""
    _share(page)
    for rendicion_id, color in ((1, "white"), (2, "beige")):
        _replace_boleta(app_url, rendicion_id, f"foto-{rendicion_id}.heic", color)
    page.set_viewport_size({"width": 375, "height": 600})
    page.goto(f"{app_url}/#rendiciones?r=2")
    page.reload()
    dialog = _compare(page)
    photos = dialog.locator(".doc-preview img")
    expect(photos).to_have_count(2)

    photos.first.scroll_into_view_if_needed()
    expect(dialog.get_by_role("status")).to_have_text(
        "Para confirmar falta mirar o abrir: foto-1.heic (#1)."
    )
    expect(dialog.get_by_role("checkbox")).to_be_disabled()
    photos.last.scroll_into_view_if_needed()

    expect(dialog.get_by_role("checkbox")).to_be_enabled()
    assert photos.last.evaluate("(i) => i.naturalWidth") == 600


def test_unreadable_photo_can_still_be_opened(page: Page, app_url: str) -> None:
    """If there is no preview, opening the original counts, so nobody gets stuck."""
    _share(page)
    for rendicion_id, color in ((1, "white"), (2, "beige")):
        _replace_boleta(app_url, rendicion_id, f"foto-{rendicion_id}.heic", color)
    page.route("**/preview", lambda route: route.fulfill(status=415, json={}))
    page.goto(f"{app_url}/#rendiciones?r=2")
    page.reload()
    dialog = _compare(page)
    expect(dialog.get_by_text("Vista previa no disponible aquí")).to_have_count(2)
    expect(dialog.get_by_role("checkbox")).to_be_disabled()

    for link in dialog.get_by_role("link", name="Abrir").all():
        expect(link).to_have_attribute("href", re.compile("/file$"))
        link.click()

    expect(dialog.get_by_role("checkbox")).to_be_enabled()


def test_missing_file_cannot_be_confirmed(page: Page, app_url: str, settings: Settings) -> None:
    """The dialog says which file is not on disk and how to get it back."""
    _send_first(page, app_url)
    for stored in settings.files_dir.rglob("*.pdf"):
        stored.unlink()

    dialog = _compare(page)

    expect(dialog.get_by_text("El archivo no está en el disco.")).to_have_count(2)
    expect(dialog.get_by_role("status")).to_contain_text("Vuelve a subir ese mismo archivo")
    expect(dialog.get_by_role("checkbox")).to_be_disabled()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_comparison_is_readable_and_fits_a_phone(
    page: Page, app_url: str, scheme: Literal["light", "dark"]
) -> None:
    """The comparison keeps a 4.5:1 contrast and no overflow at 375 px, in both themes."""
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size({"width": 375, "height": 740})
    _send_first(page, app_url)
    ratios = {".compare-box p": page.locator(".compare-box p").first.evaluate(CONTRAST)}

    dialog = _compare(page)

    dialog.get_by_role("button", name="Confirmar que son distintos").click()
    for css in ("#compare-help", ".callout li span", "h3", "h4", ".small-print", "dt", "dd"):
        ratios[css] = dialog.locator(css).first.evaluate(CONTRAST)
    for css in (".share-confirm span", "#compare-left", "#compare-error"):
        ratios[css] = dialog.locator(css).evaluate(CONTRAST)
    assert {css: r for css, r in ratios.items() if r < MIN_CONTRAST} == {}
    assert dialog.evaluate("(d) => d.scrollWidth <= d.clientWidth")
    for button in dialog.locator(".dialog-actions button").all():
        box = button.bounding_box()
        assert box is not None
        assert box["x"] >= dialog.evaluate("(d) => d.getBoundingClientRect().x")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_sharing_is_readable_and_fits_a_phone(page: Page, scheme: Literal["light", "dark"]) -> None:
    """Texts keep a 4.5:1 contrast and nothing overflows at 375 px, in both themes."""
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size({"width": 375, "height": 740})
    dialog = _open_dialog(page)
    dialog.get_by_role("button", name="Usar en las elegidas").click()
    texts = [".dialog-title", "#share-help", ".share-name", ".share-option .muted"]
    texts += [".share-confirm span", "#share-error"]
    ratios = {css: dialog.locator(css).first.evaluate(CONTRAST) for css in texts}
    assert dialog.evaluate("(d) => d.scrollWidth <= d.clientWidth")
    page.keyboard.press("Escape")

    _share(page)

    for css in (".doc-uses span", ".doc-uses button"):
        ratios[css] = page.locator(css).first.evaluate(CONTRAST)
    assert {css: r for css, r in ratios.items() if r < MIN_CONTRAST} == {}
    assert page.locator("#panel").evaluate("(p) => p.scrollWidth <= p.clientWidth")
