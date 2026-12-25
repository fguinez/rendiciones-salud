// One orden médica in several rendiciones: the dialog to share it, and where else it is used.

import { api, el, fmtDate, fmtMoney, icon, plural, tipoLabel } from "../core.js";
import { announce, busy, confirmDialog, toast } from "../feedback.js";
import { isEditable, refresh, setQuery, state } from "./store.js";

/** Whether several rendiciones use this document (an orden médica). */
export const isShared = (d) => (d.used_in || []).length > 1;

const candidates = (d) => state.items
  .filter((o) => isEditable(o) && !o.documents.some((x) => x.id === d.id))
  .sort((a, b) => b.id - a.id);

const focusDoc = (d) => document.querySelector(`[data-focus-key="more-${d.id}"]`)?.focus();

function targetOption(o) {
  const detail = [fmtDate(o.fecha_atencion), fmtMoney(o.monto)].join(" · ");
  return el("li", {}, el("label", { class: "share-option" },
    el("input", { type: "checkbox", name: "rendicion", value: String(o.id) }),
    el("span", { class: "share-name" }, `#${o.id} · ${tipoLabel(o.tipo_prestacion) || "Sin tipo"}`),
    el("span", { class: "muted" }, detail)));
}

function openShareDialog(d, previewNode) {
  const dialog = el("dialog", { class: "share", "aria-labelledby": "share-title", "aria-describedby": "share-help" });
  const error = el("p", { class: "field-error", role: "alert", id: "share-error" });
  const confirm = el("input", { type: "checkbox", name: "confirmed", "aria-describedby": "share-error" });
  const save = el("button", { class: "button", type: "submit" }, icon("plus"), "Usar en las elegidas");
  const close = () => { dialog.close(); dialog.remove(); focusDoc(d); };
  const fail = (text, node) => { error.textContent = text; node.focus(); };
  const form = el("form", { novalidate: true },
    el("h2", { id: "share-title", class: "dialog-title", tabindex: "-1" }, "Usar esta orden en otras rendiciones"),
    el("div", { class: "dialog-body" },
      el("p", { id: "share-help" }, `«${d.original_name}» queda en todas las que elijas. Solo vale para órdenes médicas: una boleta se cobra una sola vez.`),
      previewNode,
      el("fieldset", {}, el("legend", {}, "Usar también en"),
        el("ul", { class: "share-list" }, candidates(d).map(targetOption))),
      el("label", { class: "share-confirm" }, confirm,
        el("span", {}, "Revisé el archivo completo: es una orden médica y no incluye ninguna boleta ni comprobante de pago.")),
      error),
    el("div", { class: "dialog-actions" },
      el("button", { class: "button secondary", type: "button", onclick: close }, "Cancelar"), save));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    error.textContent = "";
    const ids = [...form.querySelectorAll('[name="rendicion"]:checked')].map((n) => Number(n.value));
    if (!ids.length) { fail("Elige al menos una rendición", form.querySelector('[name="rendicion"]')); return; }
    if (!confirm.checked) { fail("Confirma que revisaste el archivo", confirm); return; }
    const before = ids.filter((id) => state.byId.get(id)?.status === "lista");
    busy(save, async () => {
      try {
        await api("POST", `/api/documents/${d.id}/uses`, { rendicion_ids: ids, confirmed_sha256: d.sha256 });
      } catch (err) {
        error.textContent = err.message;
        error.scrollIntoView({ block: "nearest" });
        return;
      }
      await refresh();
      close();
      const demoted = before.filter((id) => state.byId.get(id)?.status === "borrador").map((id) => `#${id}`);
      const text = `La orden ahora también está en ${ids.map((id) => `#${id}`).join(", ")}`
        + (demoted.length ? `. Volvieron a borrador: ${demoted.join(", ")}` : "");
      announce(text);
      toast(text, "ok");
    });
  });
  dialog.addEventListener("cancel", (e) => { e.preventDefault(); close(); });
  dialog.append(form);
  document.body.append(dialog);
  dialog.showModal();
  dialog.querySelector("#share-title").focus();
}

async function removeFrom(r, d) {
  const last = r.documents.length === 1;
  if (last && !await confirmDialog({
    title: `¿Quitar la orden y eliminar la rendición #${r.id}?`,
    body: "Es su único documento, así que la rendición se elimina. La orden sigue en las otras.",
    confirmLabel: "Quitar y eliminar", danger: true,
  })) return;
  try {
    await api("DELETE", `/api/documents/${d.id}/uses/${r.id}`);
  } catch (err) {
    toast("No se pudo completar: " + err.message, "error");
    return;
  }
  await refresh();
  const text = `Orden quitada de #${r.id}. Sigue en ${d.used_in.filter((id) => id !== r.id).map((id) => `#${id}`).join(", ")}`;
  announce(text);
  toast(text, "ok");
}

/** Menu entries to use a document in more rendiciones and to take a shared one out of this one. */
export function shareMenuItems(r, d, previewNode) {
  if (d.role !== "soporte") return [];
  const reason = d.doc_type !== "orden_medica" ? "Solo para órdenes médicas"
    : !candidates(d).length ? "No hay otra rendición en borrador o lista" : null;
  const items = [{ label: "Usar también en…", icon: "plus", disabled: Boolean(reason), reason, run: () => openShareDialog(d, previewNode()) }];
  if (isShared(d)) {
    items.push({ label: "Quitar de esta rendición", icon: "x", disabled: !isEditable(r), reason: "Solo en borradores o listas", run: () => removeFrom(r, d) });
  }
  return items;
}

/** "También en #2 y #3" under a shared document, or null. */
export function usesLine(r, d) {
  if (!isShared(d)) return null;
  const others = d.used_in.filter((id) => id !== r.id);
  return el("p", { class: "doc-uses" }, icon("file"),
    el("span", {}, `Orden compartida con ${plural(others.length, "rendición", "rendiciones")}: `,
      others.flatMap((id, i) => [i ? ", " : null, el("button", {
        class: "link-button", type: "button", "aria-label": `Abrir la rendición #${id}, que también usa ${d.original_name}`,
        "data-focus-key": `use-${d.id}-${id}`, onclick: () => setQuery({ r: id }, { push: true }),
      }, `#${id}`)])));
}
