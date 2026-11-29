/* The quick-action buttons and the Play aids dialog: quick actions, output cleanup rules (ST-30, ST-31) and fate (D-045). */
import {$, api, esc, guard} from "./util.js";
import {closeModal, openModal} from "./modal.js";
import {gen} from "./playstate.js";

export function wireAids({slug, send, actions}) {
  // ST-30: quick-action buttons — a canned action fills the composer and sends.
  const renderQuickBar = actions => {
    const bar = $("#quick-bar");
    if (!bar) return;
    bar.innerHTML = (actions || []).map((a, i) =>
      `<button class="qa" data-i="${i}">${esc(a)}</button>`).join("");
    bar.querySelectorAll(".qa").forEach(b => b.addEventListener("click", () => {
      if (gen.busy) return;
      $("#action").value = actions[Number(b.dataset.i)] || "";
      send();
    }));
  };
  renderQuickBar(actions);

  $("#aids-btn").addEventListener("click", async () => {          // ST-30 + ST-31
    const aids = await api(`/api/saves/${slug}/aids`);
    const fate = await api(`/api/saves/${slug}/fate`);          // D-045
    openModal(`
      <h1>Play aids</h1>
      <label for="aid-length">Reply length <span class="muted">(this story)</span></label>
      <select id="aid-length">
        <option value="">Same as Settings</option>
        <option value="short">Short: 1 or 2 paragraphs</option>
        <option value="medium">Medium</option>
        <option value="long">Long: 4 to 6 paragraphs</option>
      </select>
      <label>Quick actions <span class="muted">(this story, one per line)</span></label>
      <textarea id="qa-list" rows="4"
        placeholder="Look around&#10;Check my inventory&#10;Wait and listen"
        >${esc((aids.quick_actions || []).join("\n"))}</textarea>
      <label>Output cleanup rules <span class="muted">(regex find &rarr; replace,
      applied to narration &amp; saved)</span></label>
      <div id="rx-rows"></div>
      <button id="rx-add" class="mini">+ rule</button>
      <label>Fate <span class="muted">(a hidden D20 nudges where the next turn goes)</span></label>
      <select id="fate-mode" ${fate.blocked ? "disabled" : ""}>
        <option value="off">Off</option>
        <option value="preview">Preview: roll and show the idea, send nothing</option>
        <option value="on">On: steer the story</option>
      </select>
      <label class="chk"><input type="checkbox" id="fate-die" ${fate.blocked ? "disabled" : ""}> Show the roll after each turn</label>
      ${fate.blocked ? `<p class="muted">${esc(fate.blocked)}.</p>` : ""}
      <div class="modal-actions">
        <button id="aids-cancel">Cancel</button>
        <button class="primary" id="aids-save">Save</button>
      </div>`);
    const rxRows = $("#rx-rows");
    const addRow = r => {
      const div = document.createElement("div");
      div.className = "rx-row row";
      div.innerHTML =
        `<input class="rx-find" placeholder="find (regex)" value="${esc(r.find || "")}">`
        + `<input class="rx-repl" placeholder="replace" value="${esc(r.replace || "")}">`
        + `<input class="rx-flags" placeholder="ims" style="max-width:4.5em" value="${esc(r.flags || "")}">`
        + `<button class="rx-del mini">✕</button>`;
      div.querySelector(".rx-del").addEventListener("click", () => div.remove());
      rxRows.appendChild(div);
    };
    (aids.regex_rules || []).forEach(addRow);
    $("#fate-mode").value = fate.mode || "off";
    $("#fate-die").checked = !!fate.show_die;
    $("#aid-length").value = aids.reply_length || "";
    $("#rx-add").addEventListener("click", () => addRow({}));
    $("#aids-cancel").addEventListener("click", closeModal);
    $("#aids-save").addEventListener("click", async () => {
      const quick = $("#qa-list").value.split("\n").map(t => t.trim()).filter(Boolean);
      const rules = [...rxRows.querySelectorAll(".rx-row")].map(r => ({
        find: r.querySelector(".rx-find").value,
        replace: r.querySelector(".rx-repl").value,
        flags: r.querySelector(".rx-flags").value,
      })).filter(r => r.find.trim());
      const fm = $("#fate-mode").value, fd = $("#fate-die").checked;
      if (!fate.blocked && (fm !== fate.mode || fd !== !!fate.show_die)) {
        const saved = await guard(
          () => api(`/api/saves/${slug}/fate`, {method: "PUT", body: {mode: fm, show_die: fd}}),
          "Couldn't save the fate setting");
        if (saved === undefined) return;       // keep the modal + their edits
      }
      const ok = await guard(
        () => api(`/api/saves/${slug}/aids`,
                  {method: "PUT", body: {quick_actions: quick, regex_rules: rules, reply_length: $("#aid-length").value}}),
        "Couldn't save your quick actions");
      if (ok === undefined) return;          // keep the modal + their edits
      closeModal();
      const fresh = await guard(() => api(`/api/saves/${slug}`), "Couldn't reload");
      if (fresh) renderQuickBar(fresh.quick_actions);
    });
  });
}
