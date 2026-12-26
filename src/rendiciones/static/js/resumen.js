// Resumen view: yearly totals, insurers, tipos and providers from GET /api/summary.

import { $, $$, api, el, fmtMoney, fmtRut, keepFocus, plural, tipoLabel } from "./core.js";
import { announce } from "./feedback.js";
import { parseHash } from "./rendiciones/store.js";

const PENDING = {
  por_enviar: "por enviar", en_revision: "en revisión", error: "con error, por resolver",
  sin_informar: "aprobado sin monto informado",
};
const UNCOVERED = {
  no_cubierto: "no cubierto por los seguros", rechazada: "rechazado", sin_chubb: "Chubb está fuera de tu flujo",
};
const EXCLUDED = {
  borrador: ["borrador", "borradores"],
  reabierta: ["borrador reabierto después de un envío", "borradores reabiertos después de un envío"],
  por_confirmar: ["rendición con el monto por confirmar", "rendiciones con el monto por confirmar"],
  sin_monto: ["rendición sin monto", "rendiciones sin monto"],
  sin_fecha: ["rendición sin una fecha de atención válida, así que no tiene año", "rendiciones sin una fecha de atención válida, así que no tienen año"],
};

const days = (n) => (n == null ? "—" : n < 1 ? "Menos de 1 día"
  : n === 1 ? "1 día" : `${n.toLocaleString("es-CL")} días`);

const share = (part, total) =>
  `${(total ? (part / total) * 100 : 0).toLocaleString("es-CL", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} %`;

// A table that does not fit can be scrolled with the keyboard and says so.
const fit = new ResizeObserver((entries) => {
  for (const { target } of entries) {
    const scrolls = target.scrollWidth > target.clientWidth;
    target.parentElement.classList.toggle("scrolls", scrolls);
    if (scrolls) target.tabIndex = 0;
    else target.removeAttribute("tabindex");
  }
});

const listLink = (key, ids, text) => el("a", {
  href: `#rendiciones?view=todas&ids=${ids.join(",")}`, "data-focus-key": `sum-${key}`,
}, text);

const detail = (labels, amounts) => Object.entries(labels)
  .filter(([key]) => amounts[key])
  .map(([key, label]) => el("span", { class: "sub" }, `${fmtMoney(amounts[key])} ${label}`));

function table(label, columns, rows, footer) {
  const cells = (row) => row.map((value, i) => el(i ? "td" : "th", i ? {} : { scope: "row" }, value));
  const box = el("div", { class: "sum-scroll", role: "region", "aria-label": label, "data-focus-key": `sum-${label}` },
    el("table", { class: "sum-table" },
      el("thead", {}, el("tr", {}, columns.map((c) => el("th", { scope: "col" }, c)))),
      el("tbody", {}, rows.map((row) => el("tr", {}, cells(row)))),
      footer && el("tfoot", {}, el("tr", {}, cells(footer)))));
  fit.observe(box);
  return el("div", {}, el("p", { class: "sum-hint", "aria-hidden": "true" }, "Desliza la tabla para ver todas las columnas →"), box);
}

function totalsPanel(data) {
  const t = data.total;
  const row = (name, part, extra = []) => {
    const fill = el("span");
    fill.style.width = `${t.gastado ? (part / t.gastado) * 100 : 0}%`;
    return el("tr", {},
      el("th", { scope: "row" }, name, el("div", { class: "sum-bar", "aria-hidden": "true" }, fill), extra),
      el("td", {}, fmtMoney(part)), el("td", {}, share(part, t.gastado)));
  };
  return el("section", { class: "panel", "aria-labelledby": "sum-total-title" },
    el("h3", { id: "sum-total-title" }, `En qué quedó lo gastado en ${data.year}`),
    el("p", { class: "sum-total" }, el("strong", {}, fmtMoney(t.gastado)), `gastado en ${plural(t.cantidad, "rendición", "rendiciones")}`),
    el("table", { class: "sum-table sum-buckets" },
      el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Parte"),
        el("th", { scope: "col" }, "Monto"), el("th", { scope: "col" }, "Del total"))),
      el("tbody", {},
        row("Aprobado por Colmena", t.colmena),
        row("Aprobado por Chubb", t.chubb),
        row("Pendiente", t.pendiente, detail(PENDING, data.pendiente)),
        row("De tu bolsillo", t.bolsillo, detail(UNCOVERED, data.bolsillo)))));
}

function insurersPanel(data) {
  const rows = data.aseguradoras.map((a) => [
    a.label, fmtMoney(a.aprobado), fmtMoney(a.en_banco), fmtMoney(a.sin_confirmar), fmtMoney(a.no_llego),
    [days(a.mediana_dias), a.respuestas ? el("span", { class: "sub" }, plural(a.respuestas, "respuesta", "respuestas")) : null],
  ]);
  const unchecked = data.aseguradoras.filter((a) => !a.verifica_banco).map((a) => a.label);
  return el("section", { class: "panel" },
    el("h3", {}, "Aprobado y recibido"),
    table("Aprobado y recibido por aseguradora",
      ["Aseguradora", "Aprobado", "Llegó al banco", "Sin confirmar", "No llegó a tiempo", "Mediana hasta la respuesta"], rows),
    unchecked.length ? el("p", { class: "muted small-print" },
      `Los abonos de ${unchecked.join(" y ")} no se buscan en el banco: `,
      el("a", { href: "#flujo" }, "agrégalos en Flujo"), " para confirmarlos.") : null,
    el("p", { class: "muted small-print" },
      "La respuesta se cuenta desde el envío hasta que la app la vio, en días corridos."));
}

function groupPanel(title, column, rows, total) {
  const cells = (name, b) => [
    name, b.cantidad, fmtMoney(b.gastado), fmtMoney(b.colmena), fmtMoney(b.chubb), fmtMoney(b.pendiente), fmtMoney(b.bolsillo),
  ];
  return el("section", { class: "panel" }, el("h3", {}, title),
    table(title, [column, "Rendiciones", "Gastado", "Colmena", "Chubb", "Pendiente", "De tu bolsillo"],
      rows.map(([name, b]) => cells(name, b)), cells("Total", total)));
}

function providerName(p) {
  if (p.varios) return "Varios prestadores en una rendición";
  if (!p.nombre) return p.rut ? `RUT ${fmtRut(p.rut)}` : "Sin prestador";
  return p.rut ? [p.nombre, el("span", { class: "sub" }, fmtRut(p.rut))] : p.nombre;
}

function notesPanel(data) {
  const out = Object.entries(EXCLUDED).filter(([key]) => data.excluidas[key].length).map(([key, [one, many]]) => {
    const ids = data.excluidas[key];
    return el("li", {}, ids.length === 1 ? "No se suma: " : "No se suman: ", listLink(key, ids, `${ids.length} ${ids.length === 1 ? one : many}`), ".");
  });
  const { monto, ids } = data.exceso;
  return el("section", { class: "panel" }, el("h3", {}, "Qué incluye este resumen"),
    el("ul", { class: "sum-notes" }, out,
      monto ? el("li", {}, `Las aseguradoras aprobaron ${fmtMoney(monto)} más que el monto de `,
        listLink("exceso", ids, plural(ids.length, "rendición", "rendiciones")), ". Ese exceso no se suma: revisa el monto.") : null,
      el("li", {}, "No incluye los excedentes de Colmena, aunque hayan llegado en la misma transferencia: ",
        "se leen del PDF del comprobante, no de su respuesta. Parte de «De tu bolsillo» puede haberse pagado con ellos."),
      el("li", {}, "«Aprobado» es lo que respondió la aseguradora, haya llegado o no al banco. ",
        "Lo que sigue por enviar, en revisión o con error es «Pendiente», no una pérdida.")));
}

function render(data) {
  const box = $("#summary");
  fit.disconnect();
  if (!data.total.cantidad) {
    box.replaceChildren(
      el("section", { class: "panel empty-state" }, el("h3", {}, `Sin gastos que sumar en ${data.year}`),
        el("p", { class: "muted" }, "Aquí aparecen las rendiciones listas o enviadas, según su fecha de atención."),
        el("a", { href: "#rendiciones" }, "Ir a Rendiciones")),
      notesPanel(data));
    return;
  }
  box.replaceChildren(
    totalsPanel(data),
    insurersPanel(data),
    groupPanel("Por tipo de prestación", "Tipo", data.por_tipo.map((b) => [tipoLabel(b.tipo) || "Sin tipo", b]), data.total),
    groupPanel("Por prestador", "Prestador", data.por_prestador.map((b) => [providerName(b), b]), data.total),
    notesPanel(data));
}

/** Redraw without losing the focus or how far each table was scrolled. */
function redraw(data) {
  const offsets = new Map($$(".sum-scroll").map((box) => [box.dataset.focusKey, box.scrollLeft]));
  keepFocus(() => {
    render(data);
    for (const box of $$(".sum-scroll")) {
      if (box.scrollWidth > box.clientWidth) box.tabIndex = 0; // focusable before the observer runs
      box.scrollLeft = offsets.get(box.dataset.focusKey) || 0;
    }
  });
}

let latest = 0;
let shown = "";
let shownYear = null;

function setYear(year, years) {
  const sorted = [...new Set([year, ...years])].sort((a, b) => b - a);
  const select = $("#summary-year");
  select.replaceChildren(...sorted.map((y) => el("option", { value: y }, y)));
  select.value = String(year);
}

/** Keep the figures on screen when they are the ones that failed to refresh; else clear them. */
function showError(message, year) {
  if (year && year !== shownYear) {
    setYear(year, [...$("#summary-year").options].map((option) => Number(option.value)));
    $("#summary").replaceChildren();
    shown = "";
    shownYear = null;
  }
  const box = $("#summary-error");
  box.textContent = `No se pudo cargar el resumen${year ? ` de ${year}` : ""}: ${message}`;
  box.hidden = false;
}

/** Load the year in the URL, else the last one shown, else the one the server picks. */
export async function showSummary() {
  const asked = Number(parseHash().params.get("year") || $("#summary-year").value);
  const year = Number.isInteger(asked) && asked >= 1900 && asked <= 9999 ? asked : null;
  const request = ++latest;
  try {
    const data = await api("GET", `/api/summary${year ? `?year=${year}` : ""}`);
    if (request !== latest || $("#view-resumen").hidden) return;
    history.replaceState(null, "", `#resumen?year=${data.year}`);
    setYear(data.year, data.years);
    const failed = !$("#summary-error").hidden;
    $("#summary-error").hidden = true;
    const fresh = JSON.stringify(data);
    if (fresh === shown) return;
    redraw(data);
    if (shown || failed) announce(`Resumen de ${data.year}: ${fmtMoney(data.total.gastado)} gastado`);
    shown = fresh;
    shownYear = data.year;
  } catch (err) {
    if (request === latest) showError(err.message, year);
  }
}

export function initSummary() {
  $("#summary-year").addEventListener("change", (e) => { location.hash = `#resumen?year=${e.target.value}`; });
  window.addEventListener("focus", () => { if (!$("#view-resumen").hidden) showSummary(); });
}
