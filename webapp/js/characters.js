/* Saved characters and the reusable piece library. */
import {$, api, esc, guard, view} from "./util.js";
import {confirmModal} from "./modal.js";
import {KIND_REL, pieceModal} from "./builder.js";
import {render} from "./app.js";

/* ---------- characters ---------- */
// A library character is edited by the same editor as a world's characters (pieceModal, D-084); these say where it is saved.
const characterLib = c => ({
  id: (c && c.id) || "", type: "character",
  save: entry => api("/api/characters/from-entry", {method: "POST", body: {entry, id: (c && c.id) || ""}}),
  remove: () => api(`/api/characters/${c.id}`, {method: "DELETE"}),
});
const editCharacter = c => pieceModal("", "characters.md", c ? c.entry : null, characterLib(c));

export let charFilter = "all";        // playable/npc sub-filter (Characters chip)

export let libType = "character";     // active Library type chip

export async function renderCharacters() {
  const [data, libd] = await Promise.all([
    api("/api/characters"), api("/api/library")]);
  const baseTypes = ["character", "location", "item", "faction", "thread",
                     "event"];
  const types = [...baseTypes,
                 ...libd.types.filter(t => !baseTypes.includes(t))];
  if (!types.includes(libType)) libType = "character";
  const chips = types.map(t => `<button data-v="${esc(t)}"
    ${libType === t ? 'class="on"' : ""}>${esc(t)}${
    t.endsWith("s") ? "" : "s"}</button>`).join("");
  const isChar = libType === "character";

  let cards, subFilter = "", newLabel;
  if (isChar) {
    newLabel = "+ New character";
    subFilter = `<div class="seg" id="ch-filter">
      ${["all", "playable", "npc"].map(v => `<button data-v="${v}"
        ${charFilter === v ? 'class="on"' : ""}>${v}</button>`).join("")}
    </div>`;
    const shown = data.characters.filter(c =>
      charFilter === "all" || (c.kind || "playable") === charFilter);
    cards = shown.map(c => `
      <div class="card" data-id="${esc(c.id)}">
        <div class="title">${esc(c.name)}</div>
        <div class="meta"><span class="chip ${
          (c.kind || "playable") === "playable" ? "rpg" : ""}">${
          esc(c.kind || "playable")}</span></div>
        <div class="muted">${esc(c.description || "")}</div>
        <div class="meta">${data.stats.map(s =>
          `<span class="chip">${s.slice(0, 3)} ${esc(c.stats?.[s] ?? 1)}</span>`)
          .join("")}</div>
        <div class="actions">
          <button data-act="edit">Edit</button>
          <button data-act="delete" class="danger">Delete</button>
        </div>
      </div>`).join("");
  } else {
    newLabel = `+ New ${libType}`;
    const shown = libd.pieces.filter(p => p.type === libType);
    cards = shown.map(p => `
      <div class="card" data-pid="${esc(p.id)}">
        <div class="title">${esc(p.entry.title)}</div>
        <div class="meta"><span class="chip">imp ${esc(p.entry.importance)}
          </span>${p.entry.attrs && p.entry.attrs.weight
          ? `<span class="chip">${esc(p.entry.attrs.weight)}</span>` : ""}</div>
        <div class="muted">${esc((p.entry.body || "").slice(0, 120))}</div>
        <div class="actions">
          <button data-act="edit">Edit</button>
          <button data-act="delete" class="danger">Delete</button>
        </div>
      </div>`).join("");
  }

  view.innerHTML = `<div class="page">
    <div class="page-head">
      <h1>Piece library</h1>
      <button class="primary" id="new-piece">${newLabel}</button>
    </div>
    <p class="muted">Your reusable pieces. Drop any of them into a world from
    its builder ("From library…"), or send a world's piece here with
    "Save to library". <b>Playable</b> characters can be the protagonist of a
    story.</p>
    <div class="seg" id="lib-types">${chips}</div>
    ${subFilter}
    <div class="cards" style="margin-top:14px">${cards ||
      `<p class="muted">Nothing here yet.</p>`}</div>
  </div>`;

  $("#lib-types").addEventListener("click", ev => {
    if (!ev.target.dataset.v) return;
    libType = ev.target.dataset.v;
    render();
  });
  const chf = $("#ch-filter");
  if (chf) chf.addEventListener("click", ev => {
    if (!ev.target.dataset.v) return;
    charFilter = ev.target.dataset.v;
    render();
  });
  $("#new-piece").addEventListener("click", () => {
    if (isChar) editCharacter(null);
    else pieceModal("", KIND_REL(libType), null, {id: "", type: libType});
  });
  view.querySelectorAll(".card[data-id]").forEach(card => {
    card.addEventListener("click", async ev => {
      const act = ev.target.dataset && ev.target.dataset.act;
      const c = data.characters.find(x => x.id === card.dataset.id);
      if (act === "delete") {
        if (!await confirmModal(`Delete ${c.name}? Worlds already using them keep their copy.`))
          return;
        if (await guard(() => api(`/api/characters/${c.id}`, {method: "DELETE"}), "Couldn't delete the character") !== undefined) render();
      } else if (act === "edit" || !act) {
        editCharacter(c);
      }
    });
  });
  view.querySelectorAll(".card[data-pid]").forEach(card => {
    card.addEventListener("click", async ev => {
      const act = ev.target.dataset && ev.target.dataset.act;
      const p = libd.pieces.find(x => x.id === card.dataset.pid);
      if (act === "delete") {
        if (!await confirmModal(`Delete '${p.entry.title}' from the library? Worlds `
                     + "already using it keep their copy.")) return;
        if (await guard(() => api(`/api/library/${p.id}`, {method: "DELETE"}), "Couldn't delete the piece") !== undefined) render();
      } else if (act === "edit" || !act) {
        pieceModal("", KIND_REL(p.type), p.entry, {id: p.id, type: p.type});
      }
    });
  });
}
