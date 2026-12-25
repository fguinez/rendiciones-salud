// Two rendiciones with one orden médica: side by side, so a person says they are different expenses.

import { api, docLabel, el, fmtDate, fmtMoney, icon, tipoLabel } from "../core.js";
import { announce, busy, toast } from "../feedback.js";
import { isShared } from "./share.js";
import { comparisonsOf, pendingComparisons, refresh } from "./store.js";

const PORTAL = { colmena: "Colmena", chubb: "Chubb" };

function facts(d) {
  return el("dl", { class: "facts" },
    el("dt", {}, "Folio"), el("dd", {}, d.folio || "sin dato"),
    el("dt", {}, "Fecha"), el("dd", {}, fmtDate(d.fecha)),
    el("dt", {}, "Monto"), el("dd", {}, fmtMoney(d.monto)),
    el("dt", {}, "Prestador"), el("dd", {}, d.provider_name || "—"));
}

function sideColumn(side, ids, preview) {
  const common = (d) => isShared(d) && ids.every((id) => d.used_in.includes(id));
  const own = side.documents.filter((d) => !common(d));
  const orders = side.documents.filter(common);
  const id = `compare-${side.rendicion_id}`;
  return el("section", { class: "compare-side", "aria-labelledby": id },
    el("h3", { id }, `#${side.rendicion_id} · ${tipoLabel(side.tipo_prestacion) || "Sin tipo"}`),
    el("p", { class: "compare-total" }, `${fmtDate(side.fecha_atencion)} · ${fmtMoney(side.monto)}`),
    own.map((d) => el("article", { class: "compare-doc" },
      el("h4", {}, d.original_name), el("p", { class: "muted small-print" }, docLabel(d.doc_type)),
      facts(d), preview(d))),
    own.length ? null : el("p", {}, "No tiene otro documento que la orden."),
    orders.length ? el("p", { class: "muted small-print" }, `Orden compartida: ${orders.map((d) => d.original_name).join(", ")}`) : null);
}

async function openCompareDialog(r, otherId, preview) {
  const url = `/api/rendiciones/${r.id}/comparisons/${otherId}`;
  let data;
  try {
    data = await api("GET", url);
  } catch (err) {
    toast("No se pudo comparar: " + err.message, "error");
    return;
  }
  const dialog = el("dialog", { class: "compare", "aria-labelledby": "compare-title", "aria-describedby": "compare-help" });
  const error = el("p", { class: "field-error", role: "alert", id: "compare-error" });
  const confirm = el("input", { type: "checkbox", name: "distinct", "aria-describedby": "compare-error" });
  const save = el("button", { class: "button", type: "submit" }, icon("check"), "Confirmar que son distintos");
  const body = el("div", { class: "dialog-body" });
  const fill = () => body.replaceChildren(
    el("p", { id: "compare-help" }, `Las dos usan la misma orden médica. Mira los archivos completos: si alguna boleta está en las dos, enviarla a ${PORTAL[data.portal]} sería cobrarla dos veces.`),
    data.warnings.length ? el("div", { class: "callout warn", role: "group", "aria-label": "Por qué podrían ser el mismo gasto" },
      el("p", { class: "callout-title" }, "Podrían ser el mismo gasto"),
      el("ul", {}, data.warnings.map((text) => el("li", { class: "warn" }, icon("alert"), el("span", {}, text))))) : "",
    el("div", { class: "compare-sides" }, data.sides.map((side) => sideColumn(side, [r.id, otherId], preview))));
  const close = () => {
    dialog.close();
    dialog.remove();
    (document.querySelector(`[data-focus-key="compare-${r.id}-${otherId}"]`) || document.querySelector("#panel-title"))?.focus();
  };
  fill();
  const form = el("form", { novalidate: true },
    el("h2", { id: "compare-title", class: "dialog-title", tabindex: "-1" }, `¿#${r.id} y #${otherId} son gastos distintos?`),
    body,
    data.confirmed ? el("p", { class: "compare-done" }, icon("check"), "Ya confirmaste que son distintos.") : el("label", { class: "share-confirm" }, confirm,
      el("span", {}, "Miré los archivos completos de las dos: son gastos distintos y ninguna boleta está en ambas.")),
    error,
    el("div", { class: "dialog-actions" },
      el("button", { class: "button secondary", type: "button", onclick: close }, data.confirmed ? "Cerrar" : "Cancelar"),
      data.confirmed ? null : save));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    error.textContent = "";
    if (data.confirmed) return;
    if (!confirm.checked) { error.textContent = "Confirma que miraste los archivos"; confirm.focus(); return; }
    busy(save, async () => {
      try {
        await api("POST", url, { token: data.token });
      } catch (err) {
        if (err.status === 409) {
          confirm.checked = false;
          try { data = await api("GET", url); fill(); } catch { /* the message below already explains it */ }
        }
        error.textContent = err.message;
        error.scrollIntoView({ block: "nearest" });
        return;
      }
      await refresh();
      close();
      const text = `#${r.id} y #${otherId} quedaron como gastos distintos`;
      announce(text);
      toast(text, "ok");
    });
  });
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); close(); });
  dialog.append(form);
  document.body.append(dialog);
  dialog.showModal();
  dialog.querySelector("#compare-title").focus();
}

/** What is left to compare before sending ``r``, and what was already told apart. Null if nothing. */
export function comparisonsBox(r, preview) {
  const all = comparisonsOf(r);
  if (!all.length) return null;
  const button = (c, label) => el("button", {
    class: c.confirmed ? "link-button" : `button small${c.required ? "" : " secondary"}`, type: "button", "data-focus-key": `compare-${r.id}-${c.rendicion_id}`,
    onclick: (e) => busy(e.currentTarget, () => openCompareDialog(r, c.rendicion_id, preview)),
  }, label);
  const open = all.filter((c) => !c.confirmed);
  const done = all.filter((c) => c.confirmed);
  const text = pendingComparisons(r).length
    ? "No se envía hasta que confirmes que es un gasto distinto de otro ya enviado con la misma orden médica, salvo que el portal lo haya rechazado."
    : "Usa la misma orden médica que otra rendición. Cuando una se envíe, la otra espera a que confirmes que son gastos distintos.";
  return el("div", { class: "callout info compare-box", role: "group", "aria-label": "Comparar gastos" },
    open.length ? [el("p", {}, text), el("div", { class: "compare-buttons" }, open.map((c) => button(c, `Comparar con #${c.rendicion_id}`)))] : null,
    done.length ? el("p", {}, "Confirmaste que es un gasto distinto de ", done.flatMap((c, i) => [i ? ", " : null, button(c, `#${c.rendicion_id}`)]), ".") : null);
}
