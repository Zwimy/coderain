/* The Memory panel: inspect and repair what the story remembers. Without it a bad fold, a wrong summary or a false
   "fact", was permanent, because the engine re-reads these files every turn. */
import {$, api, esc, guard, toast} from "./util.js";
import {closeModal, openModal} from "./modal.js";
import {catchUpModal} from "./catchup.js";
import {retconModal} from "./retcon.js";
import {duplicatesModal} from "./duplicates.js";
import {loreWebModal} from "./loreweb.js";
import {foldReview} from "./folds.js";

export function wireMemory({slug, resync}) {
  $("#mem-btn").addEventListener("click", async () => {
    const data = await guard(() => api(`/api/saves/${slug}/files`),
                             "Couldn't read this story's memory");
    if (!data) return;
    const LABEL = {
      "memory/scenes.md": "Scene summaries", "memory/arc.md": "Story so far",
      "memory/timeline.md": "Timeline", "memory/facts.md": "Facts",
      "memory/companion-chat.md": "Companion chats",
      "memory/character-memories.md": "What characters remember",
      "memory/author-changes.md": "Facts you changed",
      "transcript.md": "Transcript (raw)", "state.json": "World state + sheet",
      "writer-rules.md": "Writer rules", "memory-rules.md": "Memory rules",
      "rpg-rules.md": "RPG rules", "custom-instructions.md": "Custom instructions",
    };
    const pick = data.files.filter(f => f.exists || f.is_rule);
    openModal(`<h2>Memory</h2>
      <p class="muted">What this story remembers. Fix a wrong summary or a false
        fact here and the next turn picks it up.</p>
      <label>File</label>
      <select id="mem-file">${pick.map(f =>
        `<option value="${esc(f.rel)}">${esc(LABEL[f.rel] || f.rel)}</option>`
      ).join("")}</select>
      <div id="mem-layer" class="muted"></div>
      <textarea id="mem-text" rows="14" spellcheck="false" aria-label="Contents of the chosen file"></textarea>
      <div class="modal-actions">
        <button id="mem-dups" title="find the same person written under two names, and merge them">Duplicates…</button>
        <button id="mem-web" title="see how entries point at each other, and add or remove connections">Lore web…</button>
        <button id="mem-catch" title="read earlier turns for what characters will remember">Memories…</button>
        <button id="mem-change" title="say what is true now, over anything older">Change a fact…</button>
        <button id="mem-folds" title="review the scene summaries the folds wrote"
          >Recent folds…</button>
        <button id="mem-override" class="hidden"></button>
        <span style="flex:1"></span>
        <button id="mem-cancel">Close</button>
        <button class="primary" id="mem-save">Save</button>
      </div>`);
    $("#mem-dups").addEventListener("click", () => duplicatesModal(slug));
    $("#mem-web").addEventListener("click", () => loreWebModal(`/api/saves/${slug}`));
    $("#mem-catch").addEventListener("click", () => catchUpModal(slug));
    $("#mem-change").addEventListener("click", () => retconModal(slug));
    $("#mem-folds").addEventListener("click",
      () => foldReview(slug, {onDemand: true}));

    const sel = $("#mem-file"), area = $("#mem-text"), layer = $("#mem-layer");
    const ovr = $("#mem-override");
    let current = null;
    const load = async () => {
      const rel = sel.value;
      const got = await guard(() => api(
        `/api/saves/${slug}/files/${rel}`), "Couldn't open that file");
      if (!got) return;
      current = got;
      area.value = got.text;
      if (got.is_rule) {
        const own = got.layer === "save";
        layer.textContent = own
          ? "This story has its own copy. Edits affect only this story."
          : `Shared (${got.layer}): editing this changes EVERY story that uses it.`;
        ovr.classList.remove("hidden");
        ovr.textContent = own ? "Revert to shared" : "Make a copy for this story";
      } else {
        layer.textContent = "";
        ovr.classList.add("hidden");
      }
    };
    sel.addEventListener("change", load);
    ovr.addEventListener("click", async () => {
      const rel = sel.value;
      const own = current && current.layer === "save";
      const ok = await guard(() => api(
        `/api/saves/${slug}/rules/${rel}/override`,
        {method: own ? "DELETE" : "POST"}), "Couldn't change the rule scope");
      if (ok === undefined) return;
      toast(own ? "Back to the shared rules." : "This story now has its own copy.",
            "ok");
      await load();
    });
    $("#mem-cancel").addEventListener("click", closeModal);
    $("#mem-save").addEventListener("click", async () => {
      const ok = await guard(() => api(`/api/saves/${slug}/files/${sel.value}`,
        {method: "PUT", body: {text: area.value}}), "Couldn't save");
      if (ok === undefined) return;      // keep the editor open with their text
      toast("Saved. The next turn will use it.", "ok");
      closeModal();
      // Repaint from server truth. UNCONDITIONALLY, not just for transcript.md —
      // narrowing this is the cleverness that generates the next defect.
      //
      // The server does everything right on this route (snapshot, forget the
      // cached exchange, clamp the ledger, trim the folds) and then never told
      // the client. Cut one exchange in "Transcript (raw)" and the DOM stayed
      // two turns ahead of the store — and turn indices are DOM POSITION, so
      // the next ✎ PUT its edit to a neighbouring index and overwrote a
      // DIFFERENT turn. It returns 200, and the bubble then repaints with the
      // new text, so the screen agrees with the lie. update_turn takes no
      // snapshot and there is no restore path in the UI, so the overwritten
      // prose is simply gone. Undo/Send/Retry all self-correct through
      // reconcile()/resync(); the pen is the one writer that cannot.
      await resync();
    });
    await load();
  });
}
