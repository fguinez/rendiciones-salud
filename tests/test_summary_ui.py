"""Web UI: the Resumen tab in a real browser."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from rendiciones.automation.browser.session import BrowserSession
from rendiciones.domain import DocType, Extraction, Status, TipoPrestacion
from rendiciones.services import RendicionService
from test_amount_ui import CONTRAST, MIN_CONTRAST, app_url, session

__all__ = ["app_url", "session"]

pytestmark = pytest.mark.browser

HOSTILE = "CENTRO MÉDICO EJEMPLO <img src=x onerror=alert(1)>"
COLMENA_OK: tuple[tuple[Status, dict[str, Any]], ...] = (
    (Status.LISTA, {}),
    (Status.COLMENA_ENVIADA, {"colmena_submitted_at": "2026-03-10T12:00:00+00:00"}),
    (
        Status.COLMENA_APROBADA,
        {"colmena_monto_bonificado": 28_000, "colmena_resolved_at": "2026-03-13T12:00:00+00:00"},
    ),
)
CHUBB_OK = (
    (Status.CHUBB_ENVIADA, {"chubb_submitted_at": "2026-03-14T12:00:00+00:00"}),
    (
        Status.CHUBB_APROBADA,
        {"chubb_monto_reembolsado": 10_000, "chubb_resolved_at": "2026-03-20T12:00:00+00:00"},
    ),
)


def _seed(
    service: RendicionService, fecha: date | None, provider: str, steps: tuple[Any, ...] = ()
) -> int:
    rid = service.repo.create_rendicion(
        confidence=1.0,
        reason="prueba",
        tipo_prestacion=TipoPrestacion.CONSULTA_MEDICA,
        fecha_atencion=fecha,
        monto=40_000,
    )
    service.repo.add_document(
        sha256=str(rid),
        original_name="boleta.pdf",
        folder="",
        path=Path("boleta.pdf"),
        mime="application/pdf",
        size=1,
        extraction=Extraction(DocType.BOLETA_ELECTRONICA, provider_name=provider, monto=40_000),
        rendicion_id=rid,
    )
    for status, updates in steps:
        service.repo.transition(rid, status, updates=updates)
    return rid


@pytest.fixture
def page(session: BrowserSession, app_url: str, service: RendicionService) -> Page:
    """2026: one finished, one waiting for Chubb and one draft. 2025: one ``lista``."""
    _seed(service, date(2026, 3, 1), "CLÍNICA DEMO", COLMENA_OK + CHUBB_OK)
    _seed(service, date(2026, 4, 1), HOSTILE, COLMENA_OK)
    _seed(service, date(2026, 5, 1), "CLÍNICA DEMO")
    _seed(service, date(2025, 12, 31), "CLÍNICA DEMO", COLMENA_OK[:1])
    page = session.context.new_page()
    page.goto(f"{app_url}/#resumen?year=2026")
    expect(page.locator(".sum-total")).to_be_visible()
    return page


def test_shows_the_split_of_the_year(page: Page) -> None:
    """Totals, bars and tables show the same figures, and names are never read as HTML."""
    buckets = page.locator(".sum-buckets tbody tr")

    widths = page.eval_on_selector_all(".sum-bar span", "(all) => all.map((b) => b.style.width)")

    expect(page.locator(".sum-total")).to_have_text("$ 80.000gastado en 2 rendiciones")
    amounts = [
        text.replace("\xa0", " ") for text in buckets.locator("td:nth-child(2)").all_text_contents()
    ]
    assert amounts == ["$ 56.000", "$ 10.000", "$ 12.000", "$ 2.000"]
    assert widths == ["70%", "12.5%", "15%", "2.5%"]
    expect(page.get_by_text(HOSTILE)).to_be_visible()
    expect(page.locator("#summary img")).to_have_count(0)
    expect(page.get_by_role("region", name="Aprobado y recibido por aseguradora")).to_contain_text(
        "3 días"
    )


def test_changes_year_with_the_keyboard(page: Page) -> None:
    """The year goes to the URL and to a screen-reader notice, and the select keeps the focus."""
    page.get_by_label("Año").focus()

    page.keyboard.type("2025")  # on macOS the arrows open the list instead of changing the year

    expect(page.locator(".sum-total")).to_have_text("$ 40.000gastado en 1 rendición")
    expect(page.get_by_label("Año")).to_be_focused()
    expect(page.locator("#announcer")).to_have_text("Resumen de 2025: $ 40.000 gastado")
    assert page.url.endswith("#resumen?year=2025")
    page.go_back()
    expect(page.get_by_label("Año")).to_have_value("2026")


def test_left_out_links_to_the_list(page: Page) -> None:
    """The drafts left out open in the list."""
    page.get_by_role("link", name="1 borrador").click()

    expect(page.locator("li.row")).to_have_count(1)
    expect(page.locator('li.row[data-id="3"]')).to_be_visible()


def test_tab_remembers_the_year(page: Page) -> None:
    """Coming back through the tab shows the last year, not the default one."""
    page.get_by_label("Año").select_option("2025")
    expect(page.locator(".sum-total")).to_contain_text("$ 40.000")
    page.get_by_role("link", name="Rendiciones", exact=True).click()

    page.get_by_role("navigation").get_by_role("link", name="Resumen").click()

    expect(page).to_have_url(re.compile(r"#resumen\?year=2025$"))
    expect(page.locator(".sum-total")).to_contain_text("$ 40.000")


@pytest.mark.parametrize(
    "target", ['a[data-focus-key="sum-borrador"]', '.sum-scroll[aria-label="Por prestador"]']
)
def test_refresh_keeps_focus_and_scroll(page: Page, service: RendicionService, target: str) -> None:
    """New data on returning to the window is announced without moving the focus or the scroll."""
    page.set_viewport_size({"width": 375, "height": 800})
    table = page.locator('.sum-scroll[aria-label="Por prestador"]')
    expect(table).to_have_attribute("tabindex", "0")
    table.evaluate("(box) => { box.scrollLeft = 60; }")
    page.focus(target)
    _seed(service, date(2026, 6, 1), "CLÍNICA DEMO", COLMENA_OK[:1])

    page.evaluate("window.dispatchEvent(new Event('focus'))")

    expect(page.locator(".sum-total")).to_contain_text("$ 120.000")
    expect(page.locator(target)).to_be_focused()
    expect(page.locator("#announcer")).to_have_text("Resumen de 2026: $ 120.000 gastado")
    assert table.evaluate("(box) => box.scrollLeft") == 60


def test_failed_refresh_keeps_the_summary(page: Page) -> None:
    """When a refresh fails, the figures and the focus stay, and the notice leaves on success."""
    link = page.locator('a[data-focus-key="sum-borrador"]')
    link.focus()
    page.route("**/api/summary*", lambda route: route.abort())

    page.evaluate("window.dispatchEvent(new Event('focus'))")

    expect(page.locator("#summary-error")).to_contain_text("No se pudo cargar el resumen de 2026")
    expect(page.locator(".sum-total")).to_contain_text("$ 80.000")
    expect(link).to_be_focused()
    page.unroute("**/api/summary*")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("#summary-error")).to_be_hidden()


def test_failed_year_is_not_shown_as_another(page: Page) -> None:
    """A year that fails to load is named, without older figures, and the next one is announced."""
    page.route("**/api/summary*", lambda route: route.abort())

    page.evaluate("location.hash = '#resumen?year=2024'")

    expect(page.locator("#summary-error")).to_contain_text("No se pudo cargar el resumen de 2024")
    expect(page.get_by_label("Año")).to_have_value("2024")
    expect(page.locator(".sum-total")).to_have_count(0)
    page.unroute("**/api/summary*")
    page.get_by_label("Año").select_option("2025")
    expect(page.locator("#announcer")).to_have_text("Resumen de 2025: $ 40.000 gastado")


def test_empty_year_explains_itself(page: Page) -> None:
    """A year without rendiciones says so instead of drawing empty charts."""
    page.evaluate("location.hash = '#resumen?year=2020'")

    expect(page.get_by_role("heading", name="Sin gastos que sumar en 2020")).to_be_visible()
    expect(page.locator(".sum-bar")).to_have_count(0)
    expect(page.get_by_label("Año")).to_have_value("2020")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1366, 375])
def test_readable_in_both_themes_and_widths(page: Page, theme: Any, width: int) -> None:
    """Text reaches 4.5:1, bars 3:1 on their track, and only the tables scroll sideways."""
    page.emulate_media(color_scheme=theme)
    page.set_viewport_size({"width": width, "height": 900})

    texts = (
        "#summary :is(h3, p, strong, th, td, .sub, li, a), #view-resumen .page-head :is(p, label)"
    )
    ratios = page.eval_on_selector_all(texts, f"(all) => all.map({CONTRAST})")
    bars = page.eval_on_selector_all(
        ".sum-bar span",
        f"""(all) => all.map((bar) => {{
          bar.parentElement.style.color = getComputedStyle(bar).backgroundColor;
          return ({CONTRAST})(bar.parentElement);
        }})""",
    )

    assert min(ratios) >= MIN_CONTRAST
    assert min(bars) >= 3
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(page.locator(".sum-scroll[tabindex='0']")).to_have_count(3 if width == 375 else 0)
