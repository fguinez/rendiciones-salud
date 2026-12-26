// "Qué falta antes de enviar": what the server finds in a rendición that can still be edited.

import { api, el, icon, keepFocus } from "../core.js";
import { blockers, state } from "./store.js";

const BOX = "panel-checklist";
const LABEL = "Qué falta antes de enviar";
const LIMITS = "La app solo revisa lo que ve aquí. Cada portal hace sus propias revisiones y puede pedir otra cosa.";

const STOPS = new Set(["falta", "bad", "amount"]); // an unconfirmed monto is not sent either

let shown = { id: null, source: null, items: null, error: null }; // source: the data it was asked for
let goTo = () => {};

async function load(id) {
  const asked = { id, source: state.items, items: shown.id === id ? shown.items : null, error: null };
  shown = asked;
  const url = `/api/rendiciones/${id}/checklist`;
  let quick = null;
  try {
    // Opening the documents may take seconds: show the rest first, with what was known of them.
    quick = await api("GET", `${url}?files=false`);
    if (shown !== asked) return; // something changed meanwhile and it was asked again
    asked.items = [...quick, ...(asked.items || []).filter((i) => i.from_file)];
    redraw(id);
    asked.items = await api("GET", url);
  } catch (err) {
    asked.items = quick; // what did not need the documents still holds
    asked.error = err.message;
  }
  if (shown !== asked) return;
  asked.done = true;
  redraw(id);
}

function redraw(id) {
  const box = document.getElementById(BOX);
  const r = state.byId.get(id);
  if (!box || !r) return;
  const hadFocus = box.contains(document.activeElement);
  keepFocus(() => box.replaceWith(content(r)));
  // The focused line may be solved: stay in the panel.
  if (hadFocus && document.activeElement === document.body) document.querySelector("#panel-title")?.focus({ preventScroll: true });
}

function line(r, { level, text, target }) {
  const tone = STOPS.has(level) ? "bad" : "warn";
  return el("li", { class: tone }, icon("alert"), target
    ? el("button", { class: "link-button", type: "button", "data-focus-key": `check-${target.document_id ?? ""}-${text}`, onclick: () => goTo(r, target) }, text)
    : el("span", {}, text));
}

function group(title, r, items) {
  if (!items.length) return null;
  return [el("p", { class: "callout-title" }, title), el("ul", { "aria-label": title }, items.map((i) => line(r, i)))];
}

function content(r) {
  const { items, error, done } = shown;
  const attrs = { id: BOX, role: "group", "aria-label": LABEL, "aria-busy": done ? null : "true" };
  if (!error && !(done || items?.length)) return el("div", { ...attrs, class: "callout" }, el("span", {}, "Revisando qué falta…"));
  // The server already covers some of the blockers of the list.
  const all = [...(items || []), ...blockers(r).filter((b) => !items || !b.checked)];
  const stops = (i) => STOPS.has(i.level);
  const onlyChubb = (i) => stops(i) && i.portal === "chubb";
  if (!all.length && !error) {
    return el("div", { ...attrs, class: "callout info" }, icon("search"),
      el("span", {}, `No encontramos nada pendiente. ${LIMITS}`));
  }
  return el("div", { ...attrs, class: "callout warn checklist" },
    error ? el("p", {}, `No se pudo revisar todo lo que falta: ${error}`) : null,
    group("Falta resolver para poder enviarla", r, all.filter((i) => stops(i) && !onlyChubb(i))),
    group("Impide solo el envío a Chubb", r, all.filter(onlyChubb)),
    group("Conviene revisar", r, all.filter((i) => !stops(i))),
    done || error ? null : el("p", {}, "Revisando los archivos…"),
    el("p", { class: "small-print" }, LIMITS));
}

/** The checklist of ``r``, asked again whenever the data changed; ``onGo`` opens what a line names. */
export function checklistBox(r, onGo) {
  goTo = onGo;
  if (shown.id !== r.id || shown.source !== state.items) load(r.id);
  return content(r);
}
