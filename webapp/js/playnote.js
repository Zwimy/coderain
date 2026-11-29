/* The author's note (ST-21): standing guidance woven into the prompt. */
import {$, api, esc, guard} from "./util.js";
import {closeModal, openModal} from "./modal.js";

export function wireNote(slug) {
  $("#note-btn").addEventListener("click", async () => {          // ST-21 author's note
    const an = await api(`/api/saves/${slug}/authors-note`);
    openModal(`
      <h1>Author's note</h1>
      <p class="muted">Standing guidance woven into the prompt: tone, pacing,
      style. Never shown to the reader.</p>
      <textarea id="an-content" rows="5"
        placeholder="e.g. Keep the tone noir and terse; end scenes on a hook."
        >${esc(an.content)}</textarea>
      <label>Placement</label>
      <div class="seg" id="an-depth">
        <button data-v="system" ${an.depth === "system" ? 'class="on"' : ""}>
          System prompt</button>
        <button data-v="tail" ${an.depth === "tail" ? 'class="on"' : ""}>
          Near the action (binds harder)</button>
      </div>
      <label>Inject every N turns</label>
      <input id="an-every" type="number" min="1" value="${an.every || 1}">
      <div class="modal-actions">
        <button id="an-cancel">Cancel</button>
        <button class="primary" id="an-save">Save</button>
      </div>`);
    let depth = an.depth;
    $("#an-depth").addEventListener("click", ev => {
      if (!ev.target.dataset.v) return;
      depth = ev.target.dataset.v;
      $("#an-depth").querySelectorAll("button").forEach(b =>
        b.classList.toggle("on", b.dataset.v === depth));
    });
    $("#an-cancel").addEventListener("click", closeModal);
    $("#an-save").addEventListener("click", async () => {
      // Guarded: this 409s while a turn is generating. Unguarded it threw, the
      // modal froze open, nothing was written and nothing was said — the note
      // the user just typed was gone.
      const ok = await guard(
        () => api(`/api/saves/${slug}/authors-note`, {method: "PUT", body: {
          content: $("#an-content").value, depth,
          every: Number($("#an-every").value) || 1}}),
        "Couldn't save the author's note");
      if (ok === undefined) return;          // keep the modal + their text
      closeModal();
    });
  });
}
