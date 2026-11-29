/* The world builder: premise, pieces, custom lore types.
   Shared by scenarios and by a save's own copy of its world. */
import {$, api, chipInput, esc, guard, sse, toast, view, whileBusy} from "./util.js";
import {CHIPS, STAT_BOXES, TRAIT_HINT, TRAIT_LABEL, TRAIT_LIMIT, composeStats, csv, fieldsFor, joinLines, mergeFill,
  parseStats, splitLines, unmanaged} from "./pieceform.js";
import {
  closeModal,
  confirmModal,
  modalCard,
  openModal,
  promptModal
} from "./modal.js";
import {clearDirty, registerDirty} from "./nav.js";
import {loreWebModal} from "./loreweb.js";
import {render} from "./app.js";

/* ---------- world builder (#world/<slug>) ---------- */
export const PIECE_LABELS = {
  "characters.md": "Characters", "locations.md": "Locations",
  "items.md": "Items", "factions.md": "Factions", "threads.md": "Threads",
  "events.md": "Events (when X, then Y)",
};

export const PIECE_KIND = rel => {
  const base = rel.replace(".md", "");
  return {"characters": "character", "locations": "location",
          "items": "item", "factions": "faction", "threads": "thread",
          "events": "event"}[base] || base;
};

export const KIND_REL = kind => ({
  character: "characters.md", location: "locations.md", item: "items.md",
  faction: "factions.md", thread: "threads.md", event: "events.md",
}[kind] || kind + ".md");

const AUTOSAVE_MS = 1200;            // how long the author pauses before the main fields are saved

export async function renderBuilder(slug, scope = "scenario") {
  const isSave = scope === "save";
  const base = isSave ? `/api/saves/${slug}/world` : `/api/scenarios/${slug}`;
  const backHash = isSave ? `#play/${slug}` : "#library";
  const w = await api(`${base}/full`);
  // A story's characters carry what they remember (D-087); the editor shows it on their card.
  for (const p of w.pieces["characters.md"] || []) {
    p.memories = (w.memories || {})[p.slug] || [];
    p.voices = (w.voices || {})[p.slug] || [];
  }
  const field = (id, label, rows, val, ph) => `
    <div class="setting-panel">
      <div class="field-head">
        <h2 style="margin:0">${label}</h2>
        <span style="flex:1"></span>
        <button class="mini" data-seed="${id}">✨ Seed from idea</button>
        <button class="mini" data-improve="${id}">Improve with AI</button>
        <button class="mini" data-undo-ai="${id}" aria-label="Undo the AI text in ${esc(label)}" hidden>Undo AI</button>
      </div>
      <textarea id="${id}" rows="${rows}"
        placeholder="${esc(ph)}">${esc(val)}</textarea>
    </div>`;

  const groups = Object.keys(w.pieces).map(rel => `
    <div class="setting-panel" data-group="${esc(rel)}">
      <div class="field-head">
        <h2 style="margin:0">${esc(PIECE_LABELS[rel] ||
          rel.replace(".md", "").replace(/-/g, " "))}
          <span class="muted">(${w.pieces[rel].length})</span></h2>
        <span style="flex:1"></span>
        <button class="mini" data-fromlib="${esc(rel)}">From library…</button>
        <button class="mini" data-exportsec="${esc(rel)}">Export</button>
        ${PIECE_LABELS[rel] ? "" :
          `<button class="mini danger" data-deltype="${esc(rel)}">Remove type</button>`}
        <button class="mini" data-newpiece="${esc(rel)}">+ New</button>
      </div>
      <div class="piece-row">${w.pieces[rel].map(p => `
        <button class="piece-chip" data-piece="${esc(rel)}|${esc(p.slug)}">
          ${esc(p.title)}${p.attrs && p.attrs.playable ? " ★" : ""}
          ${p.attrs && p.attrs.hidden === "true" ? " 🕯" : ""}
        </button>`).join("") ||
        '<span class="muted">none yet</span>'}</div>
    </div>
    ${rel === "characters.md" ? `<div style="margin:-6px 0 14px">
      <button class="mini" id="b-addtype">+ Add lore type…</button>
    </div>` : ""}`).join("");

  view.innerHTML = `<div class="page" id="builder">
    <div class="page-head">
      <button id="back">${isSave ? "← Story" : "← Library"}</button>
      <h1 style="margin:0">${isSave ? "Edit this story" : "World builder"}</h1>
      <span style="flex:1"></span>
      <label style="display:flex;align-items:center;gap:6px;margin:0;
                    text-transform:none;font-size:13px">
        <input type="checkbox" id="b-improve" style="width:auto">
        Use prompt improver on seeds
      </label>
      <span id="b-status" class="muted" role="status" aria-live="polite"></span>
      <button id="b-web" title="see how entries point at each other, and add or remove connections">Lore web…</button>
      <button class="primary" id="b-save">${isSave ? "Save changes"
        : "Save world"}</button>
      ${isSave ? "" : '<button id="b-tolib" title="copy every character, '
        + 'location, item &amp; faction here into your reusable Pieces library"'
        + '>Add all to library</button>'}
    </div>
    ${isSave ? `<p class="muted">These are THIS story's own live files: edits
      apply from your next turn. They started as copies of the world and have
      been evolving as you play.</p>` : ""}
    <div class="setting-panel">
      <h2 style="margin-top:0">Main details</h2>
      <div class="row">
        <div><label>Name</label><input id="b-title" value="${esc(w.title)}"></div>
        ${isSave ? "" : `<div><label>Description (card blurb)</label>
          <input id="b-desc" value="${esc(w.description)}"></div>`}
      </div>
    </div>
    ${field("b-premise", "Premise", 5, w.premise,
            isSave ? "The situation this story is set in (always in context)."
                   : "The situation every story in this world drops into.")}
    ${isSave ? "" : field("b-intro",
            "Introduction: the first message of every story", 6,
            w.introduction,
            "Second person, present tense. Blank = improvised per story.")}
    ${field("b-world", "World details", 8, w.world,
            "History, geography, factions, magic/technology, tone.")}
    ${groups}
    ${isSave ? "" : `<div class="setting-panel">
      <div class="field-head">
        <h2 style="margin:0">Generate the rest with AI</h2>
      </div>
      <p class="muted">Fills only what's empty (premise, introduction, world
      details, and lore groups up to the counts below). Everything you wrote
      is kept and new pieces are written to fit it.</p>
      <div class="row">
        <div><label>Type</label><input id="b-type" placeholder="optional"></div>
        <div><label>Tone</label><input id="b-tone" placeholder="optional"></div>
      </div>
      <div class="row">
        <div><label>NPCs</label>
          <input id="b-npcs" type="number" min="0" max="20" value="5"></div>
        <div><label>Locations</label>
          <input id="b-locs" type="number" min="0" max="20" value="5"></div>
        <div><label>Items</label>
          <input id="b-items" type="number" min="0" max="20" value="5"></div>
      </div>
      <pre class="table hidden" id="b-log"></pre>
      <div class="modal-actions" style="justify-content:flex-start">
        <button class="primary" id="b-complete">Generate the rest</button>
      </div>
    </div>`}
  </div>`;

  // The fields of THIS page, held now. A lookup by id later finds whatever page is showing then: the pause timer of a builder that was
  // left can fire while another world's builder is open, and it would have read that page's text and saved it to this world.
  const fieldEl = {title: $("#b-title"), desc: $("#b-desc"), premise: $("#b-premise"), intro: $("#b-intro"), world: $("#b-world")};
  const mainFields = () => ({
    title: fieldEl.title.value.trim(),
    description: fieldEl.desc ? fieldEl.desc.value.trim() : "",
    premise: fieldEl.premise.value.trim(),
    ...(fieldEl.intro ? {introduction: fieldEl.intro.value.trim()} : {}),
    world: fieldEl.world.value.trim(),
  });
  let cleanState = JSON.stringify(mainFields());
  const saveMain = async () => {
    const body = mainFields();
    const out = await api(`${base}/main`, {method: "PUT", body});
    cleanState = JSON.stringify(body);          // now matches what's on disk
    return out;
  };
  // Autosave while typing (D-056 item 20): a pause of AUTOSAVE_MS after the last keystroke saves the main fields, so a closed laptop
  // or a crashed tab loses seconds, not the whole sitting. One save at a time (an edit made during a save saves again after it),
  // nothing while the title is blank (the route would blank the world's name), nothing once the page is left, and a failure is a
  // line next to the Save button that the next edit retries. Leaving the page still saves what is pending (registerDirty below).
  const status = $("#b-status");
  let saveTimer = null, saving = false, saveAgain = false;
  const setStatus = (text, kind = "") => {
    if (!document.body.contains(status)) return;
    status.textContent = text;
    status.dataset.kind = kind;
  };
  const autosave = async () => {
    const title = fieldEl.title;
    if (!document.body.contains(title)) return;                         // this page was left (another may be showing)
    if (saving) { saveAgain = true; return; }
    if (!title.value.trim()) { setStatus("Give it a title and it saves by itself."); return; }
    if (JSON.stringify(mainFields()) === cleanState) { setStatus("Saved"); return; }    // typed back to what is on disk
    saving = true;
    setStatus("Saving…");
    try {
      await saveMain();
      setStatus("Saved");
    } catch (e) {
      setStatus(`Couldn't save: ${e.message}`, "error");
    } finally {
      saving = false;
      if (saveAgain) { saveAgain = false; scheduleSave(); }
    }
  };
  const scheduleSave = () => {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(autosave, AUTOSAVE_MS);
  };
  for (const el of Object.values(fieldEl)) if (el) el.addEventListener("input", scheduleSave);
  // Navigating away (topbar, browser Back, tab close) no longer loses the text.
  registerDirty(() => document.body.contains(fieldEl.title)
                       && JSON.stringify(mainFields()) !== cleanState, saveMain);

  $("#back").addEventListener("click", async () => {
    await guard(saveMain, "Couldn't save this world");
    clearDirty();
    location.hash = backHash;
  });
  $("#b-save").addEventListener("click", async () => {
    if (await guard(saveMain, "Couldn't save this world") === undefined) return;
    const label = isSave ? "Save changes" : "Save world";
    $("#b-save").textContent = "Saved ✓";
    setTimeout(() => {
      if ($("#b-save")) $("#b-save").textContent = label;
    }, 1500);
  });
  $("#b-web").addEventListener("click", () => loreWebModal(isSave ? `/api/saves/${slug}` : `/api/scenarios/${slug}`));
  const tolib = $("#b-tolib");
  if (tolib) tolib.addEventListener("click", async () => {
    await guard(saveMain, "Couldn't save first");   // mirror the saved state
    const out = await guard(
      () => api(`/api/scenarios/${slug}/to-library`, {method: "POST"}),
      "Couldn't add to the library");
    if (!out) return;
    const a = out.added || {};
    toast(`Added ${a.characters || 0} characters + ${a.pieces || 0} pieces to your `
          + "library.", "ok");
  });

  const FIELD_KIND = {"b-premise": "premise", "b-intro": "introduction",
                      "b-world": "world"};
  // One level of undo per field (the piece form has its own): the text the last AI answer replaced. It is dropped when the author
  // types into the field (Undo would throw their own words away with the AI's) and when it is used; a second answer replaces it.
  const undoText = {};
  const assist = async (id, mode) => {
    const ta = $("#" + id);
    let text = ta.value.trim();
    if (mode === "seed") {
      // Multiline: this is a creative prompt, and a single-line native dialog
      // was the worst possible widget for "describe your idea".
      text = await promptModal("Seed this from an idea", {
        multiline: true, okLabel: "Generate",
        placeholder: "A rain-soaked frontier town on the edge of a haunted forest…",
        hint: "Leave it blank to let the AI decide."});
      if (text === null) return;
    } else if (!text) {
      toast("Nothing to improve yet. Write something or seed it first.");
      return;
    }
    // The status goes NEXT TO the field, never into it. The field's value is what Back, Save and every navigation write
    // to disk (mainFields), so a placeholder put in the value was saved over the author's own premise whenever they left
    // the page while the model was still working. The request is the only thing that may replace the text, and only when
    // it succeeds.
    const before = ta.value;                // what a good answer will replace, kept for Undo AI
    ta.disabled = true;
    ta.setAttribute("aria-busy", "true");
    const status = document.createElement("div");
    status.className = "muted assist-status";
    status.setAttribute("role", "status");
    status.textContent = mode === "seed" ? "✨ generating…" : "✨ improving…";
    ta.insertAdjacentElement("afterend", status);
    try {
      const out = await api("/api/assist", {method: "POST", body: {
        kind: FIELD_KIND[id], mode, text, scenario: slug,
        improve: $("#b-improve").checked,
      }});
      ta.value = out.text;
      scheduleSave();                       // a script sets the value: no input event, so say so
      undoText[id] = before;
      $(`[data-undo-ai="${id}"]`).hidden = false;
    } catch (e) {
      toast(e.message);
    } finally {
      status.remove();
      ta.removeAttribute("aria-busy");
      ta.disabled = false;
    }
  };
  view.querySelectorAll("[data-seed]").forEach(b => b.addEventListener(
    "click", () => assist(b.dataset.seed, "seed")));
  view.querySelectorAll("[data-improve]").forEach(b => b.addEventListener(
    "click", () => assist(b.dataset.improve, "improve")));
  view.querySelectorAll("[data-undo-ai]").forEach(b => b.addEventListener("click", () => {
    const id = b.dataset.undoAi;
    if (!(id in undoText)) return;
    const ta = $("#" + id);
    ta.value = undoText[id];
    scheduleSave();
    delete undoText[id];
    b.hidden = true;
    ta.focus();
  }));
  for (const id of Object.keys(FIELD_KIND)) {
    const ta = $("#" + id);
    if (ta) ta.addEventListener("input", () => {
      delete undoText[id];
      $(`[data-undo-ai="${id}"]`).hidden = true;
    });
  }

  // World vocabulary for the chip autocompletes: every card (title+slug) and
  // every trait already used anywhere in this world.
  const allPieces = Object.values(w.pieces).flat();
  const vocab = {
    entities: allPieces.map(p => ({title: p.title, slug: p.slug})),
    traits: [...new Set(allPieces.flatMap(p =>
      String((p.attrs && p.attrs.traits) || "").split(",")
        .map(s => s.trim()).filter(Boolean)))].sort(),
  };
  view.querySelectorAll("[data-newpiece]").forEach(b => b.addEventListener(
    "click", () => pieceModal(slug, b.dataset.newpiece, null, null, base, vocab)));
  view.querySelectorAll("[data-piece]").forEach(b => b.addEventListener(
    "click", () => {
      const [rel, pslug] = b.dataset.piece.split("|");
      const p = w.pieces[rel].find(x => x.slug === pslug);
      pieceModal(slug, rel, p, null, base, vocab);
    }));

  view.querySelectorAll("[data-fromlib]").forEach(b => b.addEventListener(
    "click", async () => {
      const rel = b.dataset.fromlib;
      const isChar = rel === "characters.md";
      let items;
      if (isChar) {
        const data = await api("/api/characters");
        items = data.characters.map(c => ({
          id: c.id, title: c.name, tag: c.kind || "playable",
          blurb: c.description || ""}));
      } else {
        const data = await api(`/api/library?type=${PIECE_KIND(rel)}`);
        items = data.pieces.map(p => ({
          id: p.id, title: p.entry.title, tag: "",
          blurb: p.entry.body || ""}));
      }
      if (!items.length) {
        toast("Nothing of this type in your library yet. Save a piece to "
              + "it first (piece editor → 'Save to library').");
        return;
      }
      openModal(`
        <h1>From your library</h1>
        <div class="cards">${items.map(it => `
          <div class="card" data-lib="${esc(it.id)}">
            <div class="title">${esc(it.title)}</div>
            ${it.tag ? `<div class="meta"><span class="chip ${
              it.tag === "playable" ? "rpg" : ""}">${esc(it.tag)}</span></div>`
              : ""}
            <div class="muted">${esc(it.blurb.slice(0, 90))}</div>
          </div>`).join("")}</div>
        <div class="modal-actions"><button id="lib-cancel">Cancel</button></div>`);
      $("#lib-cancel").addEventListener("click", closeModal);
      modalCard.querySelectorAll("[data-lib]").forEach(card =>
        card.addEventListener("click", () => whileBusy(card, async () => {
          const ok = await guard(() => api(isChar ? `${base}/from-library`
                                                   : `${base}/from-piece-library`,
                                           {method: "POST", body: {id: card.dataset.lib}}), "Couldn't add it");
          if (ok === undefined) return;          // the picker stays open; the reason (often "already here") is in the toast
          closeModal();
          await saveMain();
          render();
        })));
    }));

  view.querySelectorAll("[data-exportsec]").forEach(b => b.addEventListener(
    "click", () => {
      window.location.href =
        `${base}/pieces/${b.dataset.exportsec}/export`;
    }));

  view.querySelectorAll("[data-deltype]").forEach(b => b.addEventListener(
    "click", async () => {
      const rel = b.dataset.deltype;
      if (!await confirmModal(`Remove the '${rel.replace(".md", "")}' lore type? Its `
                   + "pieces are deleted with it.")) return;
      await saveMain();
      if (await guard(() => api(`${base}/types/${rel}`, {method: "DELETE"}), "Couldn't remove the lore type") === undefined) return;
      render();
    }));

  $("#b-addtype").addEventListener("click", async () => {
    const name = await promptModal("New lore type", {
      placeholder: "Races", okLabel: "Create",
      hint: "A new registry alongside Characters and Locations, e.g. Races, "
            + "Factions, Technology."});
    if (!name) return;
    try {
      await api(`${base}/types`, {method: "POST", body: {name}});
      await saveMain();
      render();
    } catch (e) { toast(e.message); }
  });

  const completeBtn = $("#b-complete");
  if (completeBtn) completeBtn.addEventListener("click", async () => {
    await saveMain();
    const log = $("#b-log");
    log.classList.remove("hidden");
    log.textContent = "starting…\n";
    $("#b-complete").disabled = true;
    try {
      await sse(`/api/scenarios/${slug}/complete`, {
        type: $("#b-type").value.trim(),
        tone: $("#b-tone").value.trim(),
        improve: $("#b-improve").checked,
        n_npcs: Number($("#b-npcs").value),
        n_locations: Number($("#b-locs").value),
        n_items: Number($("#b-items").value),
      }, {
        stage: m => { log.textContent += "· " + m.text + "\n";
                      log.scrollTop = log.scrollHeight; },
        done: m => { log.textContent += "✓ done\n"
                       + (m.events || []).map(x => "! " + x + "\n").join(""); },
        error: m => { log.textContent += "error: " + m.text + "\n"; },
      });
      setTimeout(render, 1200);
    } catch (e) {
      log.textContent += "error: " + e.message + "\n";
      $("#b-complete").disabled = false;
    }
  });
}

/* The piece editor: shared by the builder (writes to the world) and the Library page (lib = {id, type}: writes to
   /api/library instead, or through lib.save / lib.remove). It is also the ONE character editor (D-084): a library
   character comes in as a characters.md entry, with lib.save writing it back to the character library. */
export function pieceModal(slug, rel, piece, lib = null, base = null, vocab = null) {
  base = base || `/api/scenarios/${slug}`;
  vocab = vocab || {traits: [], entities: []};
  const kind = PIECE_KIND(rel);
  const isChar = rel === "characters.md";
  const newLibraryChar = !piece && Boolean(lib) && isChar;       // as before: playable unless unticked, and importance 4
  const a = (piece && piece.attrs) || (newLibraryChar ? {playable: "true"} : {});
  const gone = lib ? "Worlds already using it keep their copy." : "This removes it from this world.";
  const isEvent = rel === "events.md";
  const remembers = isChar && !lib && base.startsWith("/api/saves/");    // only a story has a history to remember
  const seenMemories = (piece && piece.memories) || [];
  const isItem = rel === "items.md";
  const isThread = rel === "threads.md";
  const check = (id, label, on) => `
    <label style="display:flex;align-items:center;gap:6px;text-transform:none">
      <input type="checkbox" id="${id}" style="width:auto" ${on ? "checked" : ""}>
      ${label}</label>`;
  openModal(`
    <h1>${piece ? "Edit" : "New"} ${esc(kind)}</h1>
    <div class="row" style="align-items:flex-end">
      <div style="flex:2"><label>${isChar ? "Name" : "Title"}</label>
        <input id="p-title" maxlength="200" value="${esc(piece ? piece.title : "")}"></div>
      <div><button class="mini" id="p-seed" style="width:100%">✨ Seed from idea</button></div>
      <div><button class="mini" id="p-improve" style="width:100%"
        ${piece ? "" : "disabled"}>Improve with AI</button></div>
      <div><button class="mini" id="p-undo-ai" style="width:100%" hidden>Undo AI</button></div>
    </div>
    <!-- The idea is asked for HERE, not in a second dialog: there is one modal host, so a second dialog replaced this whole
         form (the seed handler then looked for a button that was gone and threw, and Cancel threw the form away). -->
    <div id="p-seed-row" class="row" hidden style="align-items:flex-end">
      <div style="flex:3"><label for="p-idea">Describe the idea (leave it blank to let the AI decide)</label>
        <textarea id="p-idea" rows="2" placeholder="A grim knight bound by a blood-oath…"></textarea></div>
      <div><button class="mini primary" id="p-seed-go">Generate</button></div>
      <div><button class="mini" id="p-seed-cancel">Cancel</button></div>
    </div>
    <div class="row">
      <div><label>Importance 1-5</label>
        <input id="p-imp" type="number" min="1" max="5"
          value="${esc(piece ? piece.importance : newLibraryChar ? 4 : 3)}"></div>
      <div><label>Weight</label>
        <select id="p-weight">${["", "minor", "supplementary", "standard",
          "important", "critical"].map(v => `<option ${v === (a.weight || "")
          ? "selected" : ""}>${v}</option>`).join("")}</select></div>
      <div><label>Aliases (comma)</label>
        <input id="p-aliases" value="${esc((piece && piece.aliases || []).join(", "))}"></div>
    </div>
    <label>Traits / tags</label>
    <div id="p-traits-chips"></div>
    <label>Triggers (extra activation keywords, comma)</label>
    <input id="p-triggers" value="${esc(a.triggers || "")}">
    <div class="row">
      ${check("p-pinned", "Pinned (always in context)", a.pinned === "true")}
      ${check("p-hidden", "Hidden (secret lore)", a.hidden === "true")}
      ${isChar ? check("p-playable", "Playable ★ (can be the story's protagonist)", a.playable === "true") : ""}
      ${isEvent ? check("p-once", "Fires once", a.once === "true") : ""}
    </div>
    ${isChar ? `<label>Wants (their goal right now: what they are trying to get)</label>
      <input id="p-wants" value="${esc(a.wants || "")}"
             placeholder="e.g. win the qualifier without revealing her handler">
      <label>Motivation (why they want it: the driver underneath)</label>
      <input id="p-motivation" value="${esc(a.motivation || "")}"
             placeholder="e.g. her sister's debt is owed to the people running it">
      <p class="muted">The story keeps these current: as the fiction changes what a
        character is after, the memory pass rewrites them. A character with no goal
        gets one filled in the next time they appear in a scene.</p>
      <label>Skills ("name (stat), …")</label>
      <input id="p-skills" value="${esc(a.skills || "")}" placeholder="lockpicking (agility), old tongues (knowledge)">
      <fieldset class="stat-set"><legend>Stats</legend>
        <div class="stat-grid">${STAT_BOXES.map(s => `<div><label>${esc(s)}</label>
          <input type="number" min="-5" max="10" data-stat="${esc(s)}"></div>`).join("")}</div>
        <div ${lib ? "hidden" : ""}><!-- the character library keeps the six boxes only, so nothing else is offered there -->
          <label>Other stats (for a story with its own rules)</label>
          <input id="p-stats-other" placeholder="luck 2">
        </div>
        <input type="hidden" id="p-stats" value="${esc(a.stats || "")}">
      </fieldset>
    ${["strengths", "weaknesses", "personality", "goals"].map(f => `
      <label>${esc(TRAIT_LABEL[f])} <span class="muted">${esc(TRAIT_HINT[f])}</span></label>
      ${f === "personality"
        ? `<input id="p-${f}" maxlength="${TRAIT_LIMIT[f]}" value="${esc(a[f] || "")}">`
        : `<textarea id="p-${f}" rows="2" maxlength="${TRAIT_LIMIT[f]}">${esc(a[f] || "")}</textarea>`}`).join("")}
    <label for="p-voice">Lines they say <span class="muted">(one per line, in their own voice)</span></label>
    <textarea id="p-voice" rows="3">${esc(splitLines(a.voice_lines))}</textarea>
    ${piece && piece.voices && piece.voices.length ? `<p class="muted">Picked from the story (used when "Match each
      character's voice" is on in Settings):</p>
      <ul class="muted voice-picked">${piece.voices.map(v => `<li>"${esc(v)}"</li>`).join("")}</ul>` : ""}` : ""}
    ${isItem ? `<label>Rarity</label>
      <select id="p-rarity">${["", "common", "uncommon", "rare", "epic",
        "legendary"].map(v => `<option ${v === (a.rarity || "") ? "selected"
        : ""}>${v}</option>`).join("")}</select>` : ""}
    ${isThread ? `<label>Objectives (semicolon-separated)</label>
      <input id="p-objectives" value="${esc(a.objectives || "")}">` : ""}
    <label>${isChar ? "Description" : "Content"}</label>
    <textarea id="p-body" rows="8">${esc(piece ? piece.body : "")}</textarea>
    ${remembers ? `<label for="p-memories">What they remember <span class="muted">(one per line)</span></label>
    <textarea id="p-memories" rows="6">${esc(seenMemories.join("\n"))}</textarea>
    <p class="muted">Collected from the story as it goes: who hurt, helped or loved them, what was promised or lost, and what
      happened to them. A line that starts with a [T..] tag came from those turns and goes if you branch or undo past them.
      A line you write yourself is always kept.</p>` : ""}
    <details class="adv">
      <summary>Activation (advanced)</summary>
      <p class="muted">Fine control over when this entry enters context. Blank =
        the normal keyword behaviour.</p>
      <div class="row">
        <div><label>Group</label>
          <input id="p-group" value="${esc(a.group || "")}"
                 placeholder="only one of a group fires"></div>
        <div><label>Chance %</label>
          <input id="p-chance" type="number" min="1" max="100"
                 value="${esc(a.chance || "")}" placeholder="100"></div>
      </div>
      <div class="row">
        <div><label>Delay (turns)</label>
          <input id="p-delay" type="number" min="0"
                 value="${esc(a.delay || "")}" placeholder="0"></div>
        <div><label>Sticky (turns)</label>
          <input id="p-sticky" type="number" min="0"
                 value="${esc(a.sticky || "")}" placeholder="0"></div>
        <div><label>Cooldown (turns)</label>
          <input id="p-cooldown" type="number" min="0"
                 value="${esc(a.cooldown || "")}" placeholder="0"></div>
      </div>
      <div class="row">
        <div><label>Requires ALL of (comma)</label>
          <input id="p-triggers-all" value="${esc(a.triggers_all || "")}"></div>
        <div><label>Blocked by (comma)</label>
          <input id="p-triggers-not" value="${esc(a.triggers_not || "")}"></div>
      </div>
      <div>
        <label>Linked cards (connect to other characters, places, factions…)</label>
        <div id="p-links-chips"></div>
      </div>
      <div class="row">
        ${check("p-semantic", "Semantic match (meaning, not just keywords)",
                a.semantic === "true")}
        ${check("p-recurse", "Recursive (may trigger other entries)",
                a.recurse === "true")}
      </div>
    </details>
    <div class="modal-actions">
      ${lib ? "" : '<button id="p-tolib">Save to library</button>'}
      ${piece && (!lib || lib.id)
        ? '<button id="p-delete" class="danger">Delete</button>' : ""}
      <span style="flex:1"></span>
      <button id="p-cancel">Cancel</button>
      <button class="primary" id="p-save">Save piece</button>
    </div>`);

  // Traits autocomplete from every trait already used in this world; links
  // autocomplete from every card in the world (show title, store slug), and this
  // card is excluded so it can't link to itself.
  const selfSlug = piece ? piece.slug : "";
  const chips = {
    traits: chipInput($("#p-traits-chips"), {
      value: csv(a.traits), suggestions: vocab.traits,
      placeholder: "brave, merchant, undead…"}),
    links: chipInput($("#p-links-chips"), {
      value: csv(a.links),
      suggestions: (vocab.entities || []).filter(e => e.slug !== selfSlug)
        .map(e => ({label: e.title, value: e.slug})),
      placeholder: "link a character, place, faction…"}),
  };
  // The stat boxes show the hidden `stats` field and write it back only when one of them is changed, so a line nobody
  // touched is saved exactly as it was.
  const statBoxes = isChar ? [...modalCard.querySelectorAll("input[data-stat]")] : [];
  const showStats = () => {
    if (!isChar) return;
    const {boxes, other} = parseStats($("#p-stats").value);
    for (const el of statBoxes) el.value = boxes[el.dataset.stat] ?? "";
    $("#p-stats-other").value = other;
  };
  const readStats = () => {
    $("#p-stats").value = composeStats(Object.fromEntries(statBoxes.map(el => [el.dataset.stat, el.value])),
                                       $("#p-stats-other").value);
  };
  for (const el of [...statBoxes, ...(isChar ? [$("#p-stats-other")] : [])]) el.addEventListener("input", readStats);
  showStats();
  // Attributes the form does not manage ride along untouched, so an entry's extra
  // header lines survive an edit (and an AI result replaces the ones it states).
  let carried = unmanaged(a);
  const fields = fieldsFor(rel);

  // ONE table (pieceform.js) drives both directions, so a field cannot be read
  // but not written, which is what made "Improve with AI" drop traits, links,
  // wants, motivation and the activation controls.
  const collect = () => {
    const attrs = {...carried};
    for (const f of fields) {
      const el = $("#" + f.id);
      if (!el) continue;
      attrs[f.attr] = f.kind === "check" ? (el.checked ? "true" : "") : f.kind === "lines" ? joinLines(el.value)
        : el.value.trim();
    }
    for (const c of CHIPS) attrs[c] = chips[c].get().join(", ");
    return {
      title: $("#p-title").value.trim(),
      slug: piece ? piece.slug : "",
      importance: Number($("#p-imp").value) || 3,
      aliases: $("#p-aliases").value.split(",").map(s => s.trim())
        .filter(Boolean),
      attrs,
      body: $("#p-body").value.trim(),
    };
  };
  const apply = entry => {
    $("#p-title").value = entry.title || "";
    $("#p-imp").value = entry.importance || 3;
    $("#p-aliases").value = (entry.aliases || []).join(", ");
    $("#p-body").value = entry.body || "";
    const ea = entry.attrs || {};
    for (const f of fields) {
      const el = $("#" + f.id);
      if (!el) continue;
      if (f.kind === "check") el.checked = ea[f.attr] === "true";
      else el.value = f.kind === "lines" ? splitLines(ea[f.attr]) : ea[f.attr] || "";
    }
    for (const c of CHIPS) chips[c].set(csv(ea[c]));
    carried = unmanaged(ea);
    showStats();
  };
  // What an AI answer changes is decided in pieceform.js: everything it states, nothing it leaves out.
  const fill = entry => apply(mergeFill(collect(), entry));
  // The form this function wired. The model answers a moment later, and by then the dialog can have been closed and ANOTHER
  // piece's form opened into the same host with the same element ids: looking the fields up by id then wrote the answer into
  // that other piece. The title box of THIS form is detached the moment any dialog replaces it, so it tells the two apart.
  const thisForm = $("#p-title");
  const formOpen = () => thisForm.isConnected;
  const droppedAnswer = () => toast("That form was closed before the AI answered, so its answer was not used.", "info");
  // One level of undo for the last AI result, until the piece is saved or the form closed.
  let undo = null;
  const applyAI = entry => {
    undo = collect();
    fill(entry);
    $("#p-undo-ai").hidden = false;
  };
  $("#p-undo-ai").addEventListener("click", () => {
    if (!undo) return;
    apply(undo);
    undo = null;
    $("#p-undo-ai").hidden = true;
  });

  $("#p-cancel").addEventListener("click", closeModal);
  $("#p-save").addEventListener("click", ev => whileBusy(ev.currentTarget, async () => {
    const entry = collect();
    if (!entry.title) {
      toast(isChar ? "A character needs a name." : "A piece needs a title.");
      $("#p-title").focus();
      return;
    }
    // The memories are sent only when changed, with what the form showed: one a fold added meanwhile is then kept.
    const memories = remembers ? $("#p-memories").value.split("\n").map(s => s.trim()).filter(Boolean) : null;
    const changed = memories && memories.join("\n") !== seenMemories.join("\n")
      ? {memories, memories_seen: seenMemories} : {};
    // Guarded: a 409 (turn generating) used to close nothing, save nothing and
    // say nothing, losing everything typed into the form.
    const ok = await guard(() => lib
      ? (lib.save ? lib.save(entry) : api("/api/library", {method: "POST", body: {
          type: lib.type, entry, id: lib.id || ""}}))
      : api(`${base}/pieces/${rel}`, {method: "PUT", body: {
          entry, old_slug: piece ? piece.slug : "", ...changed}}),
      isChar ? "Couldn't save the character" : "Couldn't save this piece");
    if (ok === undefined) return;            // keep the form open
    closeModal();
    render();
  }));
  const del = $("#p-delete");
  if (del) del.addEventListener("click", async () => {
    if (!await confirmModal(`Delete “${piece.title}”?`, gone)) return;
    const ok = await guard(() => lib
      ? (lib.remove ? lib.remove() : api(`/api/library/${lib.id}`, {method: "DELETE"}))
      : api(`${base}/pieces/${rel}/${piece.slug}`, {method: "DELETE"}),
      "Couldn't delete this piece");
    if (ok === undefined) return;
    closeModal();
    render();
  });
  const tolib = $("#p-tolib");
  if (tolib) tolib.addEventListener("click", async () => {
    const ok = await guard(() => isChar
      ? api("/api/characters/from-entry", {method: "POST", body: {entry: collect()}})
      : api("/api/library", {method: "POST", body: {type: kind, entry: collect()}}),
      "Couldn't save to the library");
    if (ok !== undefined) tolib.textContent = "Saved to library ✓";
  });

  const seedRow = $("#p-seed-row");
  $("#p-seed").addEventListener("click", () => {
    seedRow.hidden = false;
    $("#p-idea").focus();
  });
  $("#p-seed-cancel").addEventListener("click", () => {
    seedRow.hidden = true;
    $("#p-seed").focus();
  });
  $("#p-seed-go").addEventListener("click", async () => {
    const idea = $("#p-idea").value;
    // The buttons of THIS form, held now: a lookup by id after the answer would find another form's.
    const goBtn = $("#p-seed-go"), seedBtn = $("#p-seed");
    goBtn.disabled = true;
    seedBtn.disabled = true;
    seedBtn.textContent = "✨ generating…";
    try {
      const out = await api("/api/assist", {method: "POST", body: {
        kind, mode: "seed", text: idea, scenario: slug,
        improve: Boolean($("#b-improve") && $("#b-improve").checked),
      }});
      if (formOpen()) {
        applyAI(out.entry);
        seedRow.hidden = true;
      } else droppedAnswer();
    } catch (e) { toast(e.message); }
    // The modal can have been closed while the model worked: touch only what is still on screen.
    if (goBtn.isConnected) goBtn.disabled = false;
    if (seedBtn.isConnected) { seedBtn.disabled = false; seedBtn.textContent = "✨ Seed from idea"; }
  });
  $("#p-improve").addEventListener("click", async () => {
    const btn = $("#p-improve");
    btn.disabled = true;
    btn.textContent = "✨ improving…";
    try {
      const out = await api("/api/assist", {method: "POST", body: {
        kind, mode: "improve", text: JSON.stringify(collect()),
        scenario: slug,
      }});
      if (formOpen()) applyAI(out.entry);
      else droppedAnswer();
    } catch (e) { toast(e.message); }
    if (btn.isConnected) {
      btn.disabled = false;
      btn.textContent = "Improve with AI";
    }
  });
}
