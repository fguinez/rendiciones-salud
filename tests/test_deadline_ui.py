"""Web UI: the countdown to Chubb in the list and the panel, its view and its sort."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect
from pytest_mock import MockerFixture

import test_amount_ui as amount_ui
from conftest import render_pdf
from rendiciones.automation.browser.session import BrowserSession
from rendiciones.config import CSRF_HEADER, CSRF_VALUE, Settings
from rendiciones.db import Repository
from rendiciones.domain import Status

pytestmark = pytest.mark.browser

session = amount_ui.session
app_url = amount_ui.app_url

TODAY = date(2026, 12, 10)
HEADERS = {CSRF_HEADER: CSRF_VALUE}
# id: fecha de atención → 9 days left, expired, 51 days left, no date
DATES = {1: "20/10/2026", 2: "01/10/2026", 3: "01/12/2026", 4: None}


def _boleta(number: int, fecha: str | None) -> bytes:
    lines = [
        "CENTRO MÉDICO EJEMPLO",
        "RUT: 76.123.456-0",
        f"BOLETA ELECTRÓNICA N° {number}",
        f"FECHA: {fecha}" if fecha else "",
        "PACIENTE: Juan Ficticio RUT: 11.111.111-1",
        "CONSULTA MÉDICA $ 28.000",
        "TOTAL $ 28.000",
    ]
    return render_pdf("\n".join(lines))


@pytest.fixture
def page(session: BrowserSession, app_url: str, mocker: MockerFixture) -> Page:
    """The list with one rendición per entry of ``DATES``, seen on ``TODAY``."""
    mocker.patch("rendiciones.deadlines.local_today", return_value=TODAY)
    for number, fecha in DATES.items():
        pdf = _boleta(number, fecha)
        httpx.post(
            f"{app_url}/api/uploads",
            files=[("files", (f"boleta-{number}.pdf", pdf, "application/pdf"))],
            headers=HEADERS,
        ).raise_for_status()
    page = session.context.new_page()
    page.goto(f"{app_url}/#rendiciones?view=todas")
    expect(page.locator("li.row")).to_have_count(len(DATES))
    return page


def _row_ids(page: Page) -> list[str | None]:
    return [row.get_attribute("data-id") for row in page.locator("li.row").all()]


def test_rows_name_the_deadline_and_its_date(page: Page) -> None:
    """Each row says in words how long is left, next to the date it is counted from."""
    texts = {
        "1": "Quedan 9 días para Chubb · atención 20/10/2026",
        "2": "El plazo para Chubb venció hace 10 días · atención 01/10/2026",
        "3": "Quedan 51 días para Chubb · atención 01/12/2026",
        "4": "Sin fecha de atención: plazo para Chubb desconocido",
    }

    for rid, text in texts.items():
        expect(page.locator(f'li.row[data-id="{rid}"] .c-deadline')).to_have_text(text)
        expect(page.get_by_role("button", name=text)).to_have_count(1)


def test_urgent_listas_require_attention(page: Page, settings: Settings) -> None:
    """A complete lista only needs attention when its deadline is near or over."""
    repo = Repository(settings.db_path)
    for rid in (1, 2, 3):
        repo.transition(rid, Status.LISTA, kind="estado", detail={})

    page.goto(page.url.replace("view=todas", "view=atencion"))
    page.reload()

    expect(page.locator("li.row")).to_have_count(3)
    assert sorted(_row_ids(page), key=str) == ["1", "2", "4"]
    expect(page.locator('li.row[data-id="1"] .issue')).to_have_count(0)


def test_sorting_by_deadline(page: Page) -> None:
    """Closest first, then the unknown one and the expired one; the choice stays in the URL."""
    page.locator("#sort").select_option("plazo-asc")

    assert _row_ids(page) == ["1", "3", "4", "2"]
    assert "orden=plazo-asc" in page.url


def test_nothing_is_shown_without_chubb_in_the_flow(page: Page, app_url: str) -> None:
    """Without Chubb there is no countdown, and its sort is not offered."""
    stages = {"stages": [["colmena"]]}
    httpx.put(f"{app_url}/api/workflow", json=stages, headers=HEADERS).raise_for_status()

    page.reload()

    expect(page.locator("li.row")).to_have_count(len(DATES))
    expect(page.locator(".c-deadline")).to_have_count(0)
    expect(page.locator('#sort option[value="plazo-asc"]')).to_be_disabled()


def test_panel_follows_the_date_with_the_keyboard(page: Page) -> None:
    """The panel shows the date behind the countdown, and correcting it updates both."""
    page.locator('li.row[data-id="2"] .row-main').focus()
    page.keyboard.press("Enter")
    box = page.get_by_role("group", name="El plazo para Chubb venció hace 10 días")
    expect(box).to_contain_text("Fecha de atención: 01/10/2026. Último día: 30/11/2026.")
    expect(box).to_contain_text("Es una regla de la app")

    page.locator("#panel input[name=fecha_atencion]").fill("2026-10-11")
    page.locator("#panel input[name=fecha_atencion]").press("Enter")

    expect(page.get_by_role("group", name="Hoy es el último día para Chubb")).to_be_visible()


def _panel(page: Page, rid: int) -> Locator:
    page.locator(f'li.row[data-id="{rid}"] .row-main').click()
    return page.locator("#panel .callout.deadline")


def test_doubtful_date_is_confirmed_in_the_panel(page: Page, settings: Settings) -> None:
    """The row and the panel tell the doubt until the user confirms the date."""
    with Repository(settings.db_path).connect() as conn:
        conn.execute("UPDATE documents SET confidence = 0.5 WHERE id = 3")
    page.reload()
    row = page.locator('li.row[data-id="3"] .c-deadline')
    expect(row).to_have_text("Quedan 51 días para Chubb · atención 01/12/2026 (fecha dudosa)")
    box = _panel(page, 3)
    expect(box).to_contain_text("Fecha dudosa: se leyó con dudas")

    box.get_by_role("button", name="El 01/12/2026 es correcto").press("Enter")

    expect(row).to_have_text("Quedan 51 días para Chubb · atención 01/12/2026")
    expect(box).not_to_contain_text("Fecha dudosa")
    expect(box.get_by_role("button")).to_have_count(0)


@pytest.mark.parametrize(
    ("wait", "in_row", "in_panel"),
    [
        (0, "", "Colmena suele aprobar el mismo día: envíala a Colmena a más tardar el 30/01/2027"),
        (50, " · a Colmena a más tardar el 11/12/2026", "aprobar en 50 días o menos: envíala"),
        (52, " · envíala ya a Colmena", "envíala cuanto antes, puede no alcanzar"),
    ],
)
def test_colmena_suggestion(
    page: Page, mocker: MockerFixture, wait: int, in_row: str, in_panel: str
) -> None:
    """The panel says when to send it to Colmena, and the row too when that makes it urgent."""
    mocker.patch("rendiciones.deadlines.usual_colmena_wait", return_value=wait)

    page.reload()

    expect(page.locator('li.row[data-id="3"] .c-deadline')).to_have_text(
        "Quedan 51 días para Chubb · atención 01/12/2026" + in_row
    )
    expect(_panel(page, 3)).to_contain_text(in_panel)


def test_panel_tells_expired_and_sent_before(page: Page, settings: Settings) -> None:
    """An expired one says it will not go out; one Chubb may still have says so."""
    with Repository(settings.db_path).connect() as conn:
        conn.execute("UPDATE rendiciones SET chubb_submitted_at = '2026-11-02' WHERE id = 2")
    page.reload()

    box = _panel(page, 2)

    expect(box).to_contain_text("La app ya no la enviará a Chubb. Si la fecha está mal leída")
    expect(box).to_contain_text("Ya tiene una solicitud en Chubb que no fue rechazada")


def test_countdown_changes_at_midnight(page: Page, mocker: MockerFixture) -> None:
    """A window left open updates the days left when the local day changes."""
    page.clock.install(time=datetime(2026, 12, 10, 23, 50, tzinfo=ZoneInfo("America/Santiago")))
    page.reload()
    row = page.locator('li.row[data-id="1"] .c-deadline')
    expect(row).to_contain_text("Quedan 9 días para Chubb")
    mocker.patch("rendiciones.deadlines.local_today", return_value=TODAY + timedelta(days=1))

    page.clock.run_for(5 * 60_000)
    expect(row).to_contain_text("Quedan 9 días para Chubb")
    page.clock.run_for(10 * 60_000)

    expect(row).to_contain_text("Quedan 8 días para Chubb")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_countdown_is_readable(
    page: Page, settings: Settings, scheme: Literal["light", "dark"]
) -> None:
    """Every state reaches 4.5:1, has an icon besides the colour and fits at 320 px."""
    repo = Repository(settings.db_path)
    repo.update_fields(3, {"fecha_atencion": date(2026, 12, 20)}, lock=True)
    page.reload()
    expect(page.locator(".c-deadline.fecha_futura")).to_have_count(1)
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    ratios = {}
    for rid in DATES:
        page.set_viewport_size({"width": 1366, "height": 800})
        row = f'li.row[data-id="{rid}"] .c-deadline'
        page.click(f'li.row[data-id="{rid}"] .row-main')
        for selector in (row, "#panel .callout.deadline .callout-title", "#panel .deadline .muted"):
            ratios[rid, selector] = page.eval_on_selector(selector, amount_ui.CONTRAST)
            icons = 0 if "muted" in selector else 1
            expect(page.locator(selector).locator("svg")).to_have_count(icons)
        page.set_viewport_size({"width": 320, "height": 640})
        for selector in (row, "#panel .callout.deadline"):
            assert page.eval_on_selector(selector, "(n) => n.scrollWidth <= n.clientWidth + 1")
        page.keyboard.press("Escape")

    assert {k: round(v, 2) for k, v in ratios.items() if v < amount_ui.MIN_CONTRAST} == {}
