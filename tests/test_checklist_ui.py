"""Web UI: "Qué falta antes de enviar" in the panel of a rendición."""

from __future__ import annotations

import re
from datetime import date, timedelta

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from conftest import fixture_text, render_pdf
from rendiciones.automation.browser.session import BrowserSession
from rendiciones.config import CSRF_HEADER, CSRF_VALUE
from test_shared_orders_ui import (
    CONTRAST,
    MIN_CONTRAST,
    app_url,  # noqa: F401
    session,  # noqa: F401
)

# ruff: noqa: F811

pytestmark = [pytest.mark.browser, pytest.mark.usefixtures("order_ocr")]

# Fonts differ between systems, so leave room for wider ones.
WIDE_TEXT = """() => {
  const sheet = new CSSStyleSheet();
  sheet.replaceSync("* { letter-spacing: 0.6px !important; }");
  document.adoptedStyleSheets = [sheet];
}"""
REFRESH = """async () => (await import("/static/js/rendiciones/store.js")).refresh()"""
NO_AMOUNT = "Falta el monto."
CHECKLIST = re.compile(r"/checklist(\?files=false)?$")
NO_DETAIL = re.compile("Falta «Detalle de Prestación»")


def _upload(app_url: str, *names: str) -> None:
    files = [("files", (f"{n}.pdf", render_pdf(fixture_text(n)), "application/pdf")) for n in names]
    headers = {CSRF_HEADER: CSRF_VALUE}
    httpx.post(f"{app_url}/api/uploads", files=files, headers=headers).raise_for_status()


def _open(session: BrowserSession, app_url: str, rendicion_id: int = 1) -> Page:
    page = session.context.new_page()
    page.goto(f"{app_url}/#rendiciones?r={rendicion_id}")
    expect(page.locator("#panel")).to_be_visible()
    expect(_box(page)).to_be_visible()
    expect(_box(page)).not_to_have_attribute("aria-busy", "true")
    return page


def _box(page: Page) -> Locator:
    return page.get_by_role("group", name="Qué falta antes de enviar")


def _trust_grouping(app_url: str) -> None:
    httpx.put(
        f"{app_url}/api/rendiciones/1/grouping",
        json={"confidence": 1, "reason": "prueba"},
        headers={CSRF_HEADER: CSRF_VALUE},
    ).raise_for_status()


@pytest.fixture
def lab(session: BrowserSession, app_url: str) -> Page:
    """Panel of a boleta de laboratorio with its orden, but without the detalle."""
    _upload(app_url, "boleta_laboratorio", "orden_medica")
    return _open(session, app_url)


@pytest.fixture
def lone_order(session: BrowserSession, app_url: str) -> Page:
    """Panel of an orden médica alone, without a monto."""
    _upload(app_url, "orden_medica")
    return _open(session, app_url)


def test_missing_document_is_named_and_leads_to_the_documents(lab: Page) -> None:
    """A complete-looking rendición without an obligatory document no longer looks ready."""
    line = (
        _box(lab).get_by_role("list", name="Falta resolver").get_by_role("button", name=NO_DETAIL)
    )

    line.click()

    expect(lab.get_by_role("heading", name="Documentos (2)")).to_be_focused()


def test_field_line_works_with_the_keyboard(lone_order: Page) -> None:
    """Enter on a line goes to the field, and saving it removes the line."""
    line = _box(lone_order).get_by_role("button", name=NO_AMOUNT)
    line.focus()

    lone_order.keyboard.press("Enter")
    monto = lone_order.get_by_role("spinbutton", name="Monto ($)")
    expect(monto).to_be_focused()
    lone_order.keyboard.type("28000")
    lone_order.keyboard.press("Enter")

    expect(line).to_have_count(0)
    expect(_box(lone_order).get_by_role("button", name=re.compile("Falta «"))).not_to_have_count(0)


def test_document_line_opens_the_document(lab: Page, app_url: str) -> None:
    """A line about a document expands it and focuses the field to correct."""
    headers = {CSRF_HEADER: CSRF_VALUE}
    for doc_id in (1, 2):
        httpx.patch(
            f"{app_url}/api/documents/{doc_id}", json={"patient_rut": None}, headers=headers
        ).raise_for_status()
    lab.reload()

    _box(lab).get_by_role("button", name=re.compile("Ningún documento tiene el RUT")).click()

    expect(lab.get_by_role("textbox", name="RUT del paciente")).to_be_focused()


def test_focus_stays_on_its_line_when_the_data_is_refreshed(lab: Page) -> None:
    """The box is rebuilt with each refresh without losing the keyboard position."""
    line = _box(lab).get_by_role("button", name=NO_DETAIL)
    line.focus()

    with lab.expect_response("**/checklist"):
        lab.evaluate(REFRESH)

    expect(line).to_be_focused()


def test_focus_stays_in_the_panel_when_its_line_is_solved(lone_order: Page, app_url: str) -> None:
    """If another tab fixes the focused line, the keyboard does not go back to the start."""
    _box(lone_order).get_by_role("button", name=NO_AMOUNT).focus()
    httpx.patch(
        f"{app_url}/api/rendiciones/1", json={"monto": 28000}, headers={CSRF_HEADER: CSRF_VALUE}
    ).raise_for_status()

    lone_order.evaluate(REFRESH)

    expect(_box(lone_order).get_by_role("button", name=NO_AMOUNT)).to_have_count(0)
    expect(lone_order.locator("#panel-title")).to_be_focused()


def test_old_all_clear_is_not_kept_while_checking_again(lab: Page, app_url: str) -> None:
    """New data hides "nothing pending" until the server answers for it."""
    lab.route(CHECKLIST, lambda route: route.fulfill(json=[]))
    _trust_grouping(app_url)
    lab.evaluate(REFRESH)
    expect(_box(lab)).to_contain_text("No encontramos nada pendiente")
    held: list[Route] = []
    lab.route(CHECKLIST, lambda route: held.append(route))

    lab.evaluate(REFRESH)

    expect(_box(lab)).to_have_text("Revisando qué falta…")


def test_other_lines_do_not_wait_for_the_files(lab: Page) -> None:
    """While the documents are being opened, the rest is already listed."""
    held: list[Route] = []
    lab.route("**/checklist", lambda route: held.append(route))

    with lab.expect_request("**/checklist"):
        lab.reload()

    expect(_box(lab).get_by_role("button", name=NO_DETAIL)).to_be_visible()
    expect(_box(lab)).to_contain_text("Revisando los archivos…")
    held[0].continue_()
    expect(_box(lab)).not_to_contain_text("Revisando los archivos…")


def test_what_only_chubb_refuses_is_apart(session: BrowserSession, app_url: str) -> None:
    """An old but true date does not stop Colmena, so it is not under what stops the send."""
    _upload(app_url, "boleta_honorarios")
    httpx.patch(
        f"{app_url}/api/rendiciones/1",
        json={"fecha_atencion": str(date.today() - timedelta(days=90))},
        headers={CSRF_HEADER: CSRF_VALUE},
    ).raise_for_status()

    box = _box(_open(session, app_url))

    chubb = box.get_by_role("list", name="Impide solo el envío a Chubb")
    expect(chubb.get_by_role("button")).to_contain_text(["solo si no coincide con la boleta"])
    expect(box.get_by_role("list", name="Falta resolver")).to_have_count(0)


def test_nothing_found_does_not_promise_anything(lab: Page, app_url: str) -> None:
    """Without lines it says what the app cannot know instead of that all is fine."""
    _trust_grouping(app_url)
    lab.route(CHECKLIST, lambda route: route.fulfill(json=[]))

    lab.reload()

    expect(_box(lab)).to_contain_text("No encontramos nada pendiente")
    expect(_box(lab)).to_contain_text("Cada portal hace sus propias revisiones")


def test_failed_check_falls_back_to_what_the_page_knows(lone_order: Page) -> None:
    """If the server cannot answer, it says so and still lists the missing fields."""

    def fail(route: Route) -> None:
        route.fulfill(status=500, json={"detail": "sin respuesta"})

    lone_order.route(CHECKLIST, fail)
    lone_order.reload()

    expect(_box(lone_order)).to_contain_text("No se pudo revisar todo lo que falta: sin respuesta")
    expect(_box(lone_order)).to_contain_text("Falta monto")


def test_failed_file_check_keeps_the_other_lines(lone_order: Page) -> None:
    """If only the documents could not be opened, what was already found stays, once."""

    def fail(route: Route) -> None:
        route.fulfill(status=500, json={"detail": "sin respuesta"})

    lone_order.route("**/checklist", fail)
    lone_order.reload()

    box = _box(lone_order)
    expect(box).to_contain_text("No se pudo revisar todo lo que falta: sin respuesta")
    expect(box.get_by_role("button", name=NO_AMOUNT)).to_be_visible()
    expect(box.get_by_role("button", name=re.compile("Falta «"))).not_to_have_count(0)
    expect(box).not_to_contain_text("Falta monto")


def test_sent_rendicion_shows_no_checklist(lab: Page, app_url: str) -> None:
    """Once it left, there is nothing to prepare."""
    headers = {CSRF_HEADER: CSRF_VALUE}
    httpx.post(
        f"{app_url}/api/rendiciones/1/status", json={"status": "lista"}, headers=headers
    ).raise_for_status()
    httpx.post(
        f"{app_url}/api/rendiciones/1/submissions",
        json={"portal": "colmena", "request_id": "COLMENA-00001"},
        headers=headers,
    ).raise_for_status()

    lab.reload()

    expect(lab.locator("#panel").get_by_text("Enviada a Colmena").first).to_be_visible()
    expect(_box(lab)).to_have_count(0)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_box_fits_a_phone_and_is_readable(lone_order: Page, scheme: str) -> None:
    """At 375 px nothing overflows, and every text has enough contrast in both themes."""
    lone_order.emulate_media(color_scheme="dark" if scheme == "dark" else "light")
    lone_order.set_viewport_size({"width": 375, "height": 740})
    lone_order.evaluate(WIDE_TEXT)
    expect(_box(lone_order).get_by_role("button").first).to_be_visible()

    overflow = lone_order.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    texts = _box(lone_order).locator("p, .link-button").all()

    assert overflow <= 0
    assert all(b["x"] + b["width"] <= 375 for t in texts if (b := t.bounding_box()))
    assert min(t.evaluate(CONTRAST) for t in texts) >= MIN_CONTRAST
