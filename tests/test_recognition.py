"""Tests for the rule-based classifier, the LLM payload parser and classifier selection."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_mock import MockerFixture

from conftest import fixture_text, render_pdf
from rendiciones.domain import DocType, Extraction, TipoPrestacion
from rendiciones.recognition import factory
from rendiciones.recognition.base import RecognitionInput
from rendiciones.recognition.llm import AnthropicClassifier, parse_llm_payload
from rendiciones.recognition.rules import (
    RuleBasedClassifier,
    extract_amount,
    extract_date,
    extract_from_text,
    find_dates,
    normalize_text,
    parse_amount,
    suggest_prestacion,
)
from rendiciones.recognition.text import extract_text


@pytest.mark.parametrize(
    ("name", "doc_type", "provider_rut", "patient_rut", "fecha", "monto", "folio", "tipo"),
    [
        (
            "boleta_laboratorio",
            DocType.BOLETA_ELECTRONICA,
            "76123456-0",
            "11111111-1",
            date(2026, 10, 3),
            24000,
            "981",
            TipoPrestacion.EXAMENES_LABORATORIO,
        ),
        (
            "boleta_honorarios",
            DocType.BOLETA_HONORARIOS,
            "22333444-K",
            "11111111-1",
            date(2026, 10, 14),
            45000,
            "4521",
            TipoPrestacion.OTROS_PROFESIONALES,
        ),
        (
            "boleta_honorarios_sii",
            DocType.BOLETA_HONORARIOS,
            "22333444-K",
            "11111111-1",
            date(2026, 1, 5),
            40000,
            "900",
            TipoPrestacion.OTROS_PROFESIONALES,
        ),
        (
            "factura_lentes",
            DocType.FACTURA,
            "77654321-7",
            None,
            date(2026, 9, 5),
            89990,
            "1234",
            TipoPrestacion.LENTES,
        ),
        (
            "orden_medica",
            DocType.ORDEN_MEDICA,
            "77654321-7",
            "11111111-1",
            date(2026, 10, 1),
            None,
            None,
            TipoPrestacion.EXAMENES_LABORATORIO,
        ),
        (
            "receta",
            DocType.RECETA,
            "22333444-K",
            "15555555-6",
            date(2026, 9, 20),
            None,
            None,
            TipoPrestacion.MEDICAMENTOS,
        ),
        (
            "programa_medico",
            DocType.PROGRAMA_MEDICO,
            "77654321-7",
            "11111111-1",
            date(2026, 8, 15),
            1250000,
            "777",
            TipoPrestacion.HOSPITALIZACION,
        ),
        (
            "informe_examen",
            DocType.INFORME_EXAMEN,
            "76123456-0",
            None,
            date(2026, 7, 2),
            None,
            None,
            TipoPrestacion.IMAGENOLOGIA,
        ),
        (
            "comprobante_bonificacion",
            DocType.COMPROBANTE_BONIFICACION,
            "76123456-0",
            "11111111-1",
            date(2026, 10, 10),
            24000,
            "981",
            TipoPrestacion.EXAMENES_LABORATORIO,
        ),
        (
            "documento_chubb",
            DocType.DOCUMENTO_CHUBB,
            None,
            "11111111-1",
            date(2026, 10, 30),
            5040,
            None,
            None,
        ),
        ("otro", DocType.OTRO, None, None, None, None, None, None),
    ],
)
def test_rules_extract_fixture(
    name: str,
    doc_type: DocType,
    provider_rut: str | None,
    patient_rut: str | None,
    fecha: date | None,
    monto: int | None,
    folio: str | None,
    tipo: TipoPrestacion | None,
) -> None:
    """Each synthetic fixture is classified with the expected fields."""
    text = fixture_text(name)

    result = extract_from_text(text)

    assert result.doc_type == doc_type
    assert result.provider_rut == provider_rut
    assert result.patient_rut == patient_rut
    assert result.fecha == fecha
    assert result.monto == monto
    assert result.folio == folio
    assert result.tipo_prestacion == tipo
    assert result.classifier == "rules"


def test_rules_extract_bonificado_amount() -> None:
    """The comprobante de bonificación exposes the bonified amount as an extra."""
    text = fixture_text("comprobante_bonificacion")

    result = extract_from_text(text)

    assert result.extras["monto_bonificado"] == 16800


@pytest.mark.parametrize("name", ["boleta_honorarios", "boleta_honorarios_sii"])
def test_rules_extract_honorarios_glosa(name: str) -> None:
    """The 'Por atención profesional' glosa is kept as an extra, without its amount."""
    text = fixture_text(name)

    result = extract_from_text(text)

    assert result.extras["descripcion"] == "Sesión de psicoterapia"


def test_rules_provider_name_from_header() -> None:
    """The issuer name is taken from the line next to its RUT."""
    text = fixture_text("boleta_laboratorio")

    result = extract_from_text(text)

    assert result.provider_name == "LABORATORIO CLÍNICO DEMO SPA"


def test_rules_provider_name_skips_title_and_folio() -> None:
    """The document title and number above the RUT are not taken as the issuer's name."""
    text = fixture_text("boleta_honorarios_sii")

    result = extract_from_text(text)

    assert result.provider_name == "TERAPEUTA FICTICIA DE PRUEBA"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BOLETA ELECTRÓNICA\nTELÉFONO: 221234567", None),
        ("BOLETA ELECTRÓNICA\nTELÉFONO N° 221234567", None),
        ("BOLETA ELECTRÓNICA\nAV. EJEMPLO N° 1234", None),
        ("BOLETA ELECTRÓNICA\nLOS EJEMPLOS Nº 1234, OFICINA 501", None),
        ("BOLETA ELECTRÓNICA\nR.U.T.: 76.123.456-0\nAV. EJEMPLO\nN° 1234", None),
        ("BOLETA ELECTRÓNICA\nOFICINA N° 501\nRes. Ex. N° 83 de 30/08/2004", None),
        ("BOLETA ELECTRÓNICA\nPresupuesto N° 777", None),
        ("BOLETA ELECTRÓNICA\nN° 76.123.456-0", None),
        ("AV. EJEMPLO N° 1234\nTELÉFONO: 221234567\nBOLETA ELECTRÓNICA\nN° 4501", "4501"),
        ("AV. EJEMPLO N° 1234 BOLETA ELECTRÓNICA N° 4501 FONO 221234567", "4501"),
        ("AV. EJEMPLO N° 1234\nN° Boleta: 4501", "4501"),
        ("BOLETA\nAV. EJEMPLO N° 1234\nFOLIO: 0004501", "4501"),
        ("BOLETA DE VENTAS Y SERVICIOS NO AFECTA Nº 4501", "4501"),
        ("BOLETA ELECTRÓNICA N° 4.501", "4501"),
        ("BOLETA ELECTRÓNICA N°\n4501", "4501"),
        ("BOLETA ELECTRÓNICA\nR.U.T.: 76.123.456-0\nN° 4501", "4501"),
        ("BOLETA ELECTRÓNICA\nR.U.T.: 76.123.456-0 N° 4501 Fecha: 03/10/2026", "4501"),
        ("BOLETA ELECTRÓNICA\nResolución Exenta N° 83 de 2004", None),
        ("BOLETA ELECTRÓNICA - N° 4501\nResolución Exenta N° 83 de 2004", "4501"),
        ("BOLETA (ELECTRÓNICA) | N° 4501", "4501"),
        ("BOLETA DE ATENCIÓN MÉDICA N° 4501", "4501"),
        ("BOLETA DE PRESTACIÓN DE SERVICIOS DE TERCEROS ELECTRÓNICA N° 4501", "4501"),
        ("BOLETA DE HONORARIOS MÉDICOS ELECTRÓNICA, N° 4501", "4501"),
        ("R.U.T.: 76.123.456-0\nN° 4501\nDETALLE BOLETA\nATENCIÓN N° 1", "4501"),
        ("BOLETA ELECTRÓNICA\nR.U.T.: 76.123.456-0\nN° 4501\nFolio atención N° 88", "4501"),
        ("BOLETA ELECTRÓNICA\nCLÍNICA DEMO\nN° 4501\nFOLIO\n1 CONSULTA", "4501"),
        ("BOLETAELECTRONICAN°4501", "4501"),
        ("BOLETA ELECTRÓNICA N° 4501-0", "4501"),
        ("BOLETA ELECTRÓNICA N° 4501-03/10/2026", "4501"),
        ("BOLETA ELECTRÓNICA N° 03/10/2026", None),
        ("N° 4501 BOLETA ELECTRÓNICA", "4501"),
        ("BOLETA ELECTRÓNICA\nAV. EJEMPLO\n| N° 4501 |\nS.I.I. - SANTIAGO", "4501"),
        ("BOLETA ELECTRÓNICA\nGIRO SALUD\nN° 4501\nAnula Boleta N° 100", "4501"),
        ("BOLETA ELECTRÓNICA\nGIRO SALUD\nN° 4501\nReferencia\nBoleta N° 100", "4501"),
        ("COMPROBANTE DE BONIFICACIÓN\nRef. Boleta N° 4501", "4501"),
        ("BOLETA DE VENTAS Y SERVICIOS NO AFECTOS O EXENTOS DE IVA ELECTRÓNICA N° 4501", "4501"),
        ("BOLETA ELECTRÓNICA N° 45O1", None),
        ("BOLETA ELECTRÓNICA\nN° 45 O1", None),
        ("BOLETA ELECTRÓNICA\nN° 45.O1", None),
        ("BOLETA ELECTRÓNICA\nN° 45 01", None),
        ("BOLETA ELECTRÓNICA\nCLÍNICA DEMO\nN° 4501\nPago de Factura N° 100", "4501"),
        ("BOLETA ELECTRÓNICA\nCLÍNICA DEMO\nN° 4501\nSegún Boleta N° 100", "4501"),
        ("BOLETA ELECTRÓNICA\nCLÍNICA DEMO\nN° 4501\nFolio médico 777", "4501"),
        ("BOLETA ELECTRÓNICA\nCLÍNICA DEMO\nN° 4501\nFolio: 777", None),
        ("BOLETA ELECTRÓNICA\nCLÍNICA DEMO N° 4501\nFolio: 777", None),
        ("BOLETA ELECTRÓNICA\nN° 4501 SANTIAGO\nPago de Factura N° 100", "4501"),
        ("BOLETA ELECTRÓNICA\nAV. EJEMPLO 1234   N° 4501\nPago de Factura N° 100", None),
        ("BOLETA ELECTRÓNICA\nCENTRO MÉDICO\nN° 4501", "4501"),
        ("BOLETA ELECTRÓNICA N° 4501 - 05 de octubre de 2026", "4501"),
        ("BOLETA ELECTRÓNICA N°\n4501 CLÍNICA DEMO", "4501"),
        ("BOLETA ELECTRÓNICA N° 4501 12 HEMOGRAMA\nFolio: 777", None),
        ("N° 4501 SANTIAGO\nBOLETA ELECTRÓNICA\nFactura N° 100", None),
        ("CLÍNICA DEMO N° 4501\nBOLETA ELECTRÓNICA\nFolio: 777", None),
        ("AV. EJEMPLO N° 1234\nBOLETA ELECTRÓNICA\nFolio: 4501", "4501"),
        ("Presupuesto N° 777\nBOLETA ELECTRÓNICA\nFolio: 4501", "4501"),
        ("BOLETA ELECTRÓNICA\nFOLIO MÉDICO 777", None),
        ("BOLETA ELECTRÓNICA N°\n1 CONSULTA", None),
        ("BOLETA ELECTRÓNICA N°\n28.000", None),
        ("BOLETA ELECTRÓNICA N° 45_01", None),
        ("BOLETA ELECTRÓNICA N° 45-01", None),
        ("BOLETA ELECTRÓNICA N° 45. 01", None),
        ("BOLETA ELECTRÓNICA N° 450 1", None),
        ("BOLETA ELECTRÓNICA N° 4501 12 DE OCTUBRE DE 2026", "4501"),
        ("BOLETA ELECTRÓNICA N° 4501 10:30", "4501"),
        ("BOLETA ELECTRÓNICA\nPresupuesto\nN° 777", None),
        ("ORDEN MÉDICA N° 88\nSe solicita: Hemograma", "88"),
        ("ORDEN DE EXÁMENES N° 88\nSe solicita: Hemograma", "88"),
        ("INFORME DE LABORATORIO N° 88\nHemograma", "88"),
        ("INFORME DE RESULTADOS\nOrden de laboratorio N° 12\nInforme N° 88", "88"),
        ("BOLETA ELECTRÓNICA\nOrden de exámenes N° 777", None),
        ("BOLETA ELECTRÓNICA\nPSICÓLOGA\nReg. N° 777\nBOLETA N° 4501", "4501"),
    ],
)
def test_rules_folio_needs_a_document_context(text: str, expected: str | None) -> None:
    """Folios come from a document label; street, phone and office numbers are ignored."""
    result = extract_from_text(text)

    assert result.folio == expected


@pytest.mark.parametrize(
    "lines",
    [
        ["FECHA DE ATENCIÓN:", "PAGAR HASTA 04/11/2026"],
        ["FECHA DE ATENCIÓN:", "CONTROL 01/09/2026"],
        ["FECHA DE ATENCIÓN:", "F. NAC. 01/02/2001"],
        ["FECHA DE ATENCIÓN AGENDADA: 01/09/2026"],
        ["PROX FECHA ATENCIÓN: 01/09/2026"],
        ["VENCE 01/09/2026 FECHA ATENCIÓN"],
        ["FECHA DE ATENCIÓN: 05/11/2026"],
        ["FECHA ATENCIÓN ANTERIOR", "01/09/2026 CONSULTA"],
        ["PRIMERA FECHA DE ATENCIÓN: 01/09/2026"],
    ],
    ids=[
        "due-date",
        "control",
        "birth",
        "scheduled",
        "next",
        "date-before",
        "after-emission",
        "previous",
        "first",
    ],
)
def test_extract_date_keeps_emission_over_doubtful_atencion(lines: list[str]) -> None:
    """A date that may not be the fecha de atención never replaces the emission date."""
    norm_lines = [normalize_text(line) for line in ["FECHA EMISIÓN: 05/10/2026", *lines]]

    result = extract_date(norm_lines)

    assert result == date(2026, 10, 5)


@pytest.mark.parametrize(
    "lines",
    [
        ["VENCE 04/11/2026"],
        ["F. NAC. 01/02/2001"],
        ["FECHA DE NACIMIENTO", "01/02/2001"],
        ["VENCIMIENTO FECHA EMISION", "05/11/2026 05/10/2026"],
        ["FECHA EMISION:", "FECHA VENCIMIENTO:", "05/10/2026", "05/11/2026"],
        ["FECHA: L5/10/2026"],
        ["FECHA: 1 5/10/2026"],
        ["FECHA: 05/10/20 26"],
        ["FECHA EMISION: 05/10/2026", "FECHA ATENCION DR. FICTICIO 01/10/2026"],
    ],
)
def test_extract_date_ignores_unrelated_or_broken_dates(lines: list[str]) -> None:
    """A due date, a birth date or a date broken by OCR leaves the fecha empty."""
    result = extract_date(lines)

    assert result is None


def test_rules_folio_label_padded_with_spaces() -> None:
    """Column padding around labels neither hides the number nor stalls the regexes."""
    pad = " " * 5000
    text = f"N°{pad}X\nRUT 76.123.456-0\nBOLETA ELECTRÓNICA{pad}\nFOLIO{pad}N°{pad}4501"

    result = extract_from_text(text)

    assert result.folio == "4501"


@pytest.mark.parametrize(
    "lines",
    [
        ["FECHA EMISIÓN: 05/10/2026", "FECHA ATENCIÓN: 01/10/2026"],
        ["FECHA EMISIÓN: 05/10/2026 FECHA DE ATENCIÓN: 01/10/2026"],
        ["FECHA EMISIÓN  FECHA ATENCIÓN", "05/10/2026  01/10/2026"],
        ["FECHA: 05/10/2026", "FECHA Y HORA DE LA PRESTACIÓN:", "01/10/2026 10:30"],
        ["FECHA ATENCIÓN: JUEVES 01/10/2026", "FECHA EMISIÓN: 05/10/2026"],
        ["FECHA ATENCIÓN (DD/MM/AAAA): 01/10/2026", "FECHA EMISIÓN: 05/10/2026"],
        ["PACIENTE SOLICITANTE FECHA ATENCIÓN 01/10/2026", "FECHA EMISIÓN: 05/10/2026"],
        ["CLÍNICA NACIONAL FECHA ATENCIÓN: 01/10/2026", "FECHA EMISIÓN: 05/10/2026"],
        ["PACIENTE DE PRUEBA FECHA ATENCIÓN: 01/10/2026", "FECHA EMISIÓN: 05/10/2026"],
        [
            "FECHA ATENCIÓN  PRESTACIÓN  VALOR",
            "01/10/2026  CONSULTA  $ 28.000",
            "FECHA EMISIÓN: 05/10/2026",
        ],
        ["FECHA ATENCIÓN:", "FECHA EMISIÓN: 01/10/2026"],
        ["FECHA EMISIÓN: 01/10/2026", "FECHA ATENCIÓN:", "Res. Ex. N° 83 de 30/08/2004"],
        ["FECHA EMISIÓN: 01/10/2026", "PRÓXIMA  FECHA DE ATENCIÓN: 20/11/2026"],
        ["IMPRESO 07/10/2026", "FECHA EMISIÓN  VENCIMIENTO", "01/10/2026  VENCE 05/11/2026"],
    ],
    ids=[
        "two-lines",
        "one-line",
        "table",
        "split-label",
        "weekday",
        "format-hint",
        "requesting-patient",
        "clinic-before",
        "patient-before",
        "table-with-other-columns",
        "empty-atencion",
        "atencion-then-resolution",
        "next-appointment",
        "due-date-column",
    ],
)
def test_extract_date_prefers_atencion(lines: list[str]) -> None:
    """The fecha de atención wins over an earlier emission date, which remains the fallback."""
    norm_lines = [normalize_text(line) for line in lines]

    result = extract_date(norm_lines)

    assert result == date(2026, 10, 1)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("SEGURO ACCIDENTAL", None),
        ("ZONA OCCIDENTAL", None),
        ("CORINA EJEMPLO", None),
        ("Atención dental", TipoPrestacion.DENTAL),
        ("Tratamientos dentales", TipoPrestacion.DENTAL),
        ("Orina completa", TipoPrestacion.EXAMENES_LABORATORIO),
        ("0309022ORINA COMPLETA", TipoPrestacion.EXAMENES_LABORATORIO),
        ("CLINICADENTAL", TipoPrestacion.DENTAL),
        ("Fisiokinesiterapia", TipoPrestacion.OTROS_PROFESIONALES),
        ("0301HEMOGRAMA", TipoPrestacion.EXAMENES_LABORATORIO),
        ("Neuropsicóloga", TipoPrestacion.OTROS_PROFESIONALES),
        ("Teleconsulta", TipoPrestacion.CONSULTA_MEDICA),
    ],
)
def test_suggest_prestacion_matches_whole_words(line: str, expected: TipoPrestacion | None) -> None:
    """Keywords inside unrelated words are ignored; plurals and compounds still count."""
    result = suggest_prestacion(normalize_text(line), DocType.BOLETA_ELECTRONICA)

    assert result == expected


def test_rules_empty_text_is_otro() -> None:
    """Documents without text (e.g. failed OCR) are classified as ``otro`` with 0 confidence."""
    result = extract_from_text("   \n  ")

    assert result.doc_type == DocType.OTRO
    assert result.confidence == 0.0


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("FECHA: 03/10/2026", [date(2026, 10, 3)]),
        ("FECHA: 2026-07-02", [date(2026, 7, 2)]),
        ("20 DE SEPTIEMBRE DE 2026", [date(2026, 9, 20)]),
        ("31/02/2026", []),
    ],
)
def test_find_dates(line: str, expected: list[date]) -> None:
    """Numeric, ISO and Spanish long dates are parsed; impossible dates are skipped."""
    result = find_dates(line)

    assert result == expected


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["Total Honorarios $: 40.000", "10,75% Impto. Retenido: 4.300", "Total: 35.700"], 40000),
        (["Total Honorarios: 40.000"], 40000),
        (["Total Honorarios", "$ 40.000"], 40000),
        (["Total Honorarios $:", "40.000", "Impto. Retenido:", "5.500"], 40000),
        (["Retención: $ 5.500", "Líquido a pagar: $ 34.500", "Total Honorarios $ 40.000"], 40000),
        (["Monto:", "RUT: 22.333.444-K"], None),
        (["Total Honorarios S40.000", "Impto. Retenido: 5.500", "Total: 34.500"], None),
        (["Total Honorarios: 40000", "Impto. Retenido: 5.500", "Total: 34.500"], 40000),
        (["Total Honorarios $:", "40000", "Impto. Retenido: 5500", "Total: 34500"], None),
    ],
    ids=[
        "sii-inline",
        "no-currency",
        "split-label",
        "split-with-retention",
        "net-first",
        "rut",
        "ocr-letter",
        "no-dots",
        "no-dots-net",
    ],
)
def test_extract_amount_honorarios(lines: list[str], expected: int | None) -> None:
    """The gross Total Honorarios is the amount; retention, líquido and RUTs are ignored."""
    norm_lines = [normalize_text(line) for line in lines]

    total, _ = extract_amount(norm_lines, DocType.BOLETA_HONORARIOS)

    assert total == expected


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["Total honorarios médicos $ 300.000", "Total a pagar $ 1.200.000"], 1200000),
        (["Líquido a pagar $ 50.000"], 50000),
        (["Prestación Cant. Monto Bonificación", "Consulta 1 $ 40.000 $ 16.800"], 40000),
    ],
    ids=["honorarios-line-in-factura", "liquido", "table-header"],
)
def test_extract_amount_other_documents(lines: list[str], expected: int) -> None:
    """Outside boletas de honorarios the largest total wins and líquido still counts."""
    norm_lines = [normalize_text(line) for line in lines]

    total, _ = extract_amount(norm_lines, DocType.FACTURA)

    assert total == expected


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["Total $ 28,000"], 28000),
        (["Total $ 28 000"], 28000),
        (["Total 28,000"], 28000),
        (["Total $ 1,250,000"], 1250000),
        (["Total $ 28.000,00"], 28000),
        (["Total $ 28.000.-"], 28000),
        (["Total $ 28.O00"], None),
        (["Total $ 28.0O0"], None),
        (["Consulta $ 40.000", "Total $ 28.O00"], None),
        (["Consulta $ 40.000", "Total", "$ 28.O00"], None),
        (["Subtotal $ 40.000", "Descuento $ 12.000", "Total $ 28.000"], 28000),
        (["Sub total: 40.000", "Total: 28.000"], 28000),
        (["Subtotal $ 40.000"], 40000),
        (["S. Total $ 40.000", "Total $ 28.000"], 28000),
        (["Total descuento $ 12.000", "Total $ 8.000"], 8000),
        (["Subtotal 40.000 Descuento 12.000 Total 28.000"], 28000),
        (["Consulta $ 40.000", "Total menos descuento $ 28.000"], 28000),
        (["Consulta $ 40.000", "Monto pagado $ 28.000"], 28000),
        (["Consulta $ 40.000", "Total S28.000"], None),
        (["Consulta $ 40.000", "Total a pagar 28.O00"], None),
        (["Mi total: 45012", "Total $ 28.000"], 28000),
        (["Consulta $ 40.000", "Total 28000"], 28000),
        (["Subtotal 40000", "Descuento 12000", "Total 28000"], 28000),
        (["Subtotal 40000", "Total a pagar 28000"], 28000),
        (["Consulta $ 28.000", "Puntos total: 1200"], 28000),
        (["Precio Descuento Total $ 40.000 $ 12.000 $ 28.000"], 28000),
        (["Total $ 990 105 puntos"], None),
        (["Total $ 28. 000"], None),
        (["Total $ 28'000"], None),
        (["Total $ 28-000"], None),
        (["Total $ 28*000"], None),
        (["Precio Descuento Total", "$ 40.000 $ 12.000 $ 28.000"], 28000),
        (["Total $ Z8.000"], None),
        (["Total $ 1.250 000"], None),
        (["Detalle Total $ Observaciones", "Total $ 28.000"], 28000),
        (["Total $ 28.000", "Monto autorizado, cod. 123 456"], 28000),
        (["Monto neto $ 23.5Z9", "IVA $ 4.471", "Monto total $ 28.000"], 28000),
        (["Monto total $ 28.000", "Monto exento $ O.-"], 28000),
        (["Monto neto $ 23.5Z9", "IVA $ 4.471"], None),
        (["Monto neto $ 23.5Z9", "Total IVA $ 4.471", "T0TAL $ 28.000"], None),
        (["Monto exento a pagar $ 28.O00", "Total ahorro $ 5.000"], None),
        (["Total neto $ 23.529", "Total $ 28.O00"], None),
        (["Monto exento $ 5.000", "Monto afecto $ 23.O00"], None),
        (["Monto neto $ 23.5Z9", "Monto total 28000"], 28000),
        (["Monto neto $ 19.328", "Monto exento $ 5.000", "Total 28000"], 28000),
        (["Monto neto $ 19.3Z8", "Monto exento $ 5.000", "Total 28000"], 28000),
        (["Monto neto $ 19.328", "IVA $ 3.672", "Monto exento $ 5.000"], None),
        (["Monto neto $ 23.5Z9", "Total 28000", "Total ahorro $ 5.000"], None),
        (["Monto exento $ 28.000"], 28000),
        (["Monto neto $ 28.000", "Servicio de Impuestos Internos"], 28000),
        (["Monto neto $ 23.529", "IVA $ 4.471", "Bonificación $ 10.000"], None),
        (["Total 2026", "Consulta $ 40.000", "Bonificación $ 28.000"], None),
        (["Consulta $ 40.000", "Abono $ 30.000", "A pagar 10000"], None),
        (["Consulta $ 40.000", "Copago $ 12.000", "Total a pagar 12000"], None),
        (["Consulta $ 40.000", "Aporte Isapre $ 30.000", "Total a pagar 10000"], None),
        (["Consulta $ 40.000", "A pagar 10000"], None),
        (["Consulta $ 40.000", "Total a pagar 10000"], None),
        (["Convenio Isapre", "Consulta $ 40.000", "A pagar 10000"], None),
        (["Consulta $ 40.000 Bonificación $ 28.000 Copago $ 12.000"], 40000),
        (["Valor $ 40.000 Bonificación $ 10.000", "A pagar 30000"], None),
        (["Total 2026", "Consulta $ 40.000", "A pagar 10000"], None),
        (["Consulta $ 40.000", "Descuento $ 12.000", "A pagar 28000"], 28000),
        (["Monto neto $ 23.529", "IVA $ 4.471", "Bonificación $ 25.000"], None),
        (["Total 2026", "Bonificación $ 28.000"], None),
        (["Bonificación $ 28.000", "A pagar 12000"], None),
        (["Bonificación $ 28.000", "Copago $ 12.000"], None),
        (["Neto $ 23.5Z9", "Consulta $ 40.000", "A pagar 10000"], None),
        (["Monto neto $ 0", "IVA $ 0", "Monto exento $ 28.000"], 28000),
    ],
)
def test_extract_amount_is_never_truncated(lines: list[str], expected: int | None) -> None:
    """Every thousands separator counts, subtotals lose, and an unreadable total stays empty."""
    norm_lines = [normalize_text(line) for line in lines]

    total, _ = extract_amount(norm_lines, DocType.BOLETA_ELECTRONICA)

    assert total == expected


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["Monto neto $ 23.529", "IVA $ 4.471", "Total 28000"], 28000),
        (["Neto $ 23.529", "IVA 19% $ 4.471", "Total $ 28.000"], 28000),
        (["Monto neto $ 23.529", "IVA $ 4.471"], None),
        (["Consulta $ 20.000", "Examen $ 8.000", "Total 28000.-"], 28000),
        (["Consulta $ 20.000", "Examen $ 8.000", "Total a pagar 28000"], 28000),
        (["Consulta $ 20.000", "Examen $ 8.000", "Total 28.000.-"], 28000),
        (["Total 2026", "$ 28.000"], 28000),
        (["Total 2026", "Descuento $ 12.000", "Consulta $ 40.000"], None),
        (["Total 2026"], None),
        (["Consulta $ 28.000", "Neto $ 23.529", "19% IVA $ 4.471"], 28000),
        (["Neto $ 23.529", "Impuesto (19%) $ 4.471"], None),
        (["Neto $ 28.000", "IVA $ 0"], 28000),
        (["Total 2050", "Efectivo $ 5.000", "Vuelto $ 2.950"], None),
        (["Examen $ 3.000", "Dcto. $ 950", "Total 2050"], None),
        (["Total 28.000.- Efectivo 30.000.-"], None),
    ],
)
def test_extract_amount_ignores_net_amounts_and_years(
    lines: list[str], expected: int | None
) -> None:
    """The total beats net amounts, priced lines and years; when in doubt there is no monto."""
    norm_lines = [normalize_text(line) for line in lines]

    monto, _ = extract_amount(norm_lines, DocType.BOLETA_ELECTRONICA)

    assert monto == expected


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("BOLETA ELECTRÓNICA (39) N° 4501", "4501"),
        ("BOLETA NO AFECTA O EXENTA ELECTRÓNICA (41) N° 4501", "4501"),
        ("FACTURA ELECTRÓNICA (33)\nN° 4501", "4501"),
        ("BOLETA ELECTRÓNICA (N° 39)", "39"),
        ("DETALLE FACTURA ELECTRÓNICA (33) N° 77\nBOLETA ELECTRÓNICA N° 4501", None),
        ("BOLETA ELECTRÓNICA (39)\nN° 80 DEL 22-08-2014", None),
        ("BOLETA ELECTRÓNICA (39)", None),
        ("BOLETA ELECTRÓNICA N° (39)", None),
    ],
)
def test_rules_folio_skips_the_sii_code(title: str, expected: str | None) -> None:
    """The SII document code beside the title neither hides the folio nor becomes it."""
    text = f"CLÍNICA DEMO\nRUT: 77.654.321-7\n{title}\nTOTAL $ 28.000"

    result = extract_from_text(text)

    assert result.folio == expected


def test_extract_amount_honorarios_and_retention_on_one_line() -> None:
    """A flattened line keeps the gross amount before the retention label."""
    norm_lines = [normalize_text("Total Honorarios: $ 40.000   Retención: $ 5.500")]

    total, _ = extract_amount(norm_lines, DocType.BOLETA_HONORARIOS)

    assert total == 40000


def test_rules_glosa_ignores_a_following_amount_label() -> None:
    """An empty glosa does not borrow the next line when it is a total."""
    text = "BOLETA DE HONORARIOS\nPor atención profesional:\nTotal Honorarios $: 40.000"

    result = extract_from_text(text)

    assert "descripcion" not in result.extras


def test_rules_accept_unicode_minus_in_ruts() -> None:
    """RUTs written with a typographic minus sign (as in SII PDFs) are recognised."""
    text = "BOLETA DE HONORARIOS\nRUT: 22.333.444\u2212K\nSeñor(es): RUT: 11.111.111\u2212 1"

    result = extract_from_text(text)

    assert result.provider_rut == "22333444-K"
    assert result.patient_rut == "11111111-1"


@pytest.mark.parametrize(("raw", "expected"), [("45.000", 45000), ("1.250.000", 1250000)])
def test_parse_amount(raw: str, expected: int) -> None:
    """CLP amounts with dot thousands separators are parsed as integers."""
    result = parse_amount(raw)

    assert result == expected


def test_extract_text_from_pdf(tmp_path: Path) -> None:
    """Embedded PDF text is extracted with pypdf, without OCR."""
    path = tmp_path / "boleta.pdf"
    path.write_bytes(render_pdf(fixture_text("boleta_laboratorio")))

    text, method = extract_text(path, "application/pdf")

    assert method == "pdf_text"
    assert "BOLETA ELECTR" in text


def test_parse_llm_payload_validates_fields() -> None:
    """Invalid RUTs and dates from the model are dropped; valid values are normalised."""
    payload: dict[str, Any] = {
        "doc_type": "boleta_electronica",
        "provider_name": "Laboratorio Demo",
        "provider_rut": "76.123.456-0",
        "patient_rut": "11.111.111-2",
        "fecha": "2026-13-40",
        "monto_total": 24000,
        "monto_bonificado": None,
        "folio": "000981",
        "tipo_prestacion": "examenes_laboratorio",
        "confidence": 1.7,
    }

    result = parse_llm_payload(payload)

    assert result.doc_type == DocType.BOLETA_ELECTRONICA
    assert result.provider_rut == "76123456-0"
    assert result.patient_rut is None
    assert result.fecha is None
    assert result.folio == "981"
    assert result.confidence == 1.0
    assert result.classifier == "llm"


def test_parse_llm_payload_keeps_descripcion() -> None:
    """The service description returned by the model is stored as an extra."""
    payload: dict[str, Any] = {"doc_type": "boleta_honorarios", "descripcion": " Psicoterapia "}

    result = parse_llm_payload(payload)

    assert result.extras["descripcion"] == "Psicoterapia"


def test_parse_llm_payload_unknown_enum_values() -> None:
    """Unknown doc types and prestaciones fall back to safe defaults."""
    payload: dict[str, Any] = {"doc_type": "pasaporte", "tipo_prestacion": "spa"}

    result = parse_llm_payload(payload)

    assert result.doc_type == DocType.OTRO
    assert result.tipo_prestacion is None


@pytest.fixture
def pdf_input(tmp_path: Path) -> RecognitionInput:
    """A recognition input backed by a synthetic boleta PDF."""
    text = fixture_text("boleta_laboratorio")
    path = tmp_path / "doc.pdf"
    path.write_bytes(render_pdf(text))
    return RecognitionInput(path=path, mime="application/pdf", text=text)


def test_llm_classifier_uses_model_output(
    mocker: MockerFixture, pdf_input: RecognitionInput
) -> None:
    """The LLM classifier parses the JSON returned by the API."""
    payload = {"doc_type": "factura", "monto_total": 1000, "confidence": 0.9}
    api = mocker.Mock()
    api.messages.create.return_value = SimpleNamespace(
        stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(payload))]
    )
    classifier = AnthropicClassifier(api_key="test", fallback=RuleBasedClassifier(), client=api)

    result = classifier.classify(pdf_input)

    assert result.doc_type == DocType.FACTURA
    assert result.monto == 1000
    kwargs = api.messages.create.call_args.kwargs
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["messages"][0]["content"][0]["type"] == "document"


def test_llm_classifier_falls_back_on_error(
    mocker: MockerFixture, pdf_input: RecognitionInput
) -> None:
    """API failures fall back to the rule-based classifier."""
    api = mocker.Mock()
    api.messages.create.side_effect = RuntimeError("boom")
    classifier = AnthropicClassifier(api_key="test", fallback=RuleBasedClassifier(), client=api)

    result = classifier.classify(pdf_input)

    assert result.classifier == "rules"
    assert result.doc_type == DocType.BOLETA_ELECTRONICA


@pytest.mark.parametrize(("mode", "key"), [("rules", "sk-test"), ("auto", None), ("llm", None)])
def test_build_classifier_uses_rules(mocker: MockerFixture, mode: str, key: str | None) -> None:
    """Without an API key (or when forced) the rule-based classifier is used."""
    mocker.patch.object(factory, "anthropic_api_key", return_value=key)

    result = factory.build_classifier(mode)

    assert result.name == "rules"


def test_build_classifier_uses_llm_with_key(mocker: MockerFixture) -> None:
    """With an API key available, ``auto`` selects the LLM classifier."""
    mocker.patch.object(factory, "anthropic_api_key", return_value="sk-test")
    mocker.patch("anthropic.Anthropic")

    result = factory.build_classifier("auto")

    assert result.name == "llm"


def test_rule_classifier_ignores_path(tmp_path: Path) -> None:
    """The rule classifier works from text only."""
    doc = RecognitionInput(path=tmp_path / "x.pdf", mime="application/pdf", text="RECETA MEDICA")

    result = RuleBasedClassifier().classify(doc)

    assert isinstance(result, Extraction)
    assert result.doc_type == DocType.RECETA
