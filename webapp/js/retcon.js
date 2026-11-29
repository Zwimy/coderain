/* Change a fact (D-089): say what is true now, optionally replace the old wording in the story's memory, and undo it. The
   writer and every later summary are told the change; the story's own text is never rewritten. */
import {$, api, esc, guard, toast} from "./util.js";
import {closeModal, confirmModal, openModal} from "./modal.js";

const FILE_LABEL = {
  "premise.md": "Premise", "world-bible.md": "World", "player.md": "Player", "characters.md": "Characters",
  "locations.md": "Places", "factions.md": "Factions", "items.md": "Items", "canon-events.md": "Events",
  "threads.md": "Threads", "events.md": "Event rules", "memory/scenes.md": "Scene summaries",
  "memory/arc.md": "Story so far", "memory/timeline.md": "Timeline", "memory/facts.md": "Facts",
  "memory/character-memories.md": "What characters remember",
};

const past = list => list.length
  ? `<ul class="dup-backups">${list.map(c => `<li><span>${esc(c.text)}${c.old
      ? ` <span class="muted">(replaced "${esc(c.old)}" with "${esc(c.new)}" on ${c.lines} line${c.lines === 1 ? "" : "s"})</span>`
      : ""}</span>${c.undoable ? `<button data-undo="${esc(c.id)}">Undo</button>` : ""}</li>`).join("")}</ul>`
  : `<p class="hint">No changes yet.</p>`;

const render = list => `<h2>Change a fact</h2>
  <p class="muted">Say what is true now. The writer, and every later summary, is told this over anything older that disagrees,
    the recent turns included. For a character's looks, use the corrections in the Canon panel.</p>
  <label for="rc-text">What is true now</label>
  <textarea id="rc-text" rows="2" maxlength="300" placeholder="Hollis's brother is Bram, not Corwin."></textarea>
  <details class="adv">
    <summary>Also replace the old wording in the story's memory (optional)</summary>
    <p class="muted">Whole words only, in the story's cards, facts, summaries and memories. Names the app relies on are
      left alone, and the story's own text is not changed.</p>
    <div class="row">
      <div><label for="rc-old">Old wording</label><input id="rc-old" maxlength="200"></div>
      <div><label for="rc-new">New wording</label><input id="rc-new" maxlength="200"></div>
    </div>
    <div class="row"><button class="mini" id="rc-show">Show where</button></div>
    <div id="rc-found" aria-live="polite"></div>
  </details>
  <div class="row"><button class="primary" id="rc-save">Save change</button></div>
  <h3>Changes made</h3>
  <div id="rc-past">${past(list)}</div>
  <div class="modal-actions"><button id="rc-close">Close</button></div>`;

export async function retconModal(slug) {
  const base = `/api/saves/${slug}/changes`;
  const got = await guard(() => api(base), "Couldn't read the changes");
  if (!got) return;
  openModal(render(got.changes));
  const here = $("#rc-text");
  const open = () => here.isConnected;
  $("#rc-close").addEventListener("click", closeModal);
  $("#rc-show").addEventListener("click", async () => {
    const found = await guard(() => api(`${base}/preview`, {method: "POST",
      body: {old: $("#rc-old").value, new: $("#rc-new").value}}), "Couldn't look for the wording");
    if (!found || !open()) return;
    const more = found.count > found.matches.length ? `<p class="muted">and ${found.count - found.matches.length} more</p>` : "";
    $("#rc-found").innerHTML = found.count
      ? `<p>${found.count} line${found.count === 1 ? "" : "s"} would change:</p><ul class="rc-lines">${found.matches.map(h =>
          `<li><span class="muted">${esc(FILE_LABEL[h.file] || h.file)}</span> ${esc(h.before)}${h.after !== h.before
            ? `<br>&rarr; ${esc(h.after)}` : ""}</li>`).join("")}</ul>${more}`
      : `<p class="hint">That wording is not in the story's memory.</p>`;
  });
  const wire = () => $("#rc-past").querySelectorAll("[data-undo]").forEach(b => b.addEventListener("click", async () => {
    if (!await confirmModal("Undo this change?", "Lines it changed go back to what they said, unless they have changed again since.",
                            "Undo")) {
      return retconModal(slug);
    }
    const out = await guard(() => api(`${base}/${b.dataset.undo}`, {method: "DELETE"}), "Couldn't undo the change");
    if (out) {
      const kept = out.undone.kept.length;
      toast(`Undone: ${out.undone.restored} line(s) put back${kept ? `, ${kept} changed since and left as they are` : ""}.`, "ok");
    }
    return retconModal(slug);
  }));
  wire();
  $("#rc-save").addEventListener("click", async ev => {
    const button = ev.currentTarget;
    button.disabled = true;
    const out = await guard(() => api(base, {method: "POST", body: {
      text: $("#rc-text").value, old: $("#rc-old").value, new: $("#rc-new").value}}), "Couldn't save the change");
    button.disabled = false;
    if (!out || !open()) return;
    toast(out.made.lines ? `Saved, and ${out.made.lines} line(s) reworded.` : "Saved. The next reply is told.", "ok");
    $("#rc-text").value = $("#rc-old").value = $("#rc-new").value = "";
    $("#rc-found").innerHTML = "";
    $("#rc-past").innerHTML = past(out.changes);
    wire();
  });
}
