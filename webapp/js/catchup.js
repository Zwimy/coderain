/* Catching up characters' memories on turns summarised before they were collected (D-088). Each part is one model call, so
   it only starts when asked. It carries on if this dialog is closed, and the dialog shows where it is when opened again. */
import {$, api, esc, guard} from "./util.js";
import {closeModal, modalRoot, openModal} from "./modal.js";

const POLL_MS = 1500;
const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function progress(run) {
  if (!run) return "";
  if (run.state === "running") return `Reading ${run.now || "the story"}... ${count(run.read, "part")} done.`;
  if (run.state === "failed") return run.error;
  return `${run.state === "stopped" ? "Stopped." : "Done."} ${count(run.read, "part")} read.`;
}

const eventItems = run => ((run && run.events) || []).map(e => `<li>${esc(e.replace(/^memory: /, ""))}</li>`).join("");

function render(d) {
  const running = d.run && d.run.state === "running";
  let body = `<p>Characters' memories are switched off in Settings.</p>`;
  if (d.enabled && d.parts) {
    body = `<p id="catch-todo">${count(d.turns, "turn")} of earlier story ${d.turns === 1 ? "has" : "have"} not been read for memories. Reading
      ${d.turns === 1 ? "it" : "them"} takes up to ${count(d.parts, "model call")}. You can stop at any time, and what was
      read stays.</p>`;
  } else if (d.enabled) {
    body = `<p id="catch-todo">Every summarised turn has been read for memories.</p>`;
  }
  return `<h2>Catch up memories</h2>
    <p class="muted">New summaries note what characters will remember as the story goes. This reads the turns summarised
      without that.</p>
    ${body}
    <p role="status" id="catch-status">${esc(progress(d.run))}</p>
    <ul id="catch-events">${eventItems(d.run)}</ul>
    <div class="modal-actions">
      ${running ? '<button id="catch-stop">Stop</button>' : ""}
      ${!running && d.enabled && d.parts ? '<button class="primary" id="catch-go">Read them</button>' : ""}
      <span style="flex:1"></span><button id="catch-close">Close</button></div>`;
}

export async function catchUpModal(slug) {
  const base = `/api/saves/${slug}/memories/catch-up`;
  let d = await guard(() => api(base), "Couldn't look at the memories");
  if (!d) return;
  const open = el => el.isConnected && !modalRoot.classList.contains("hidden");
  const paint = () => {
    openModal(render(d), null, {guard: false});
    const mine = $("#catch-close");                  // this painting: a closed or replaced dialog stops polling
    mine.addEventListener("click", closeModal);
    const act = (id, path, said) => {
      const button = $(id);
      if (!button) return;
      button.addEventListener("click", async () => {
        button.disabled = true;
        const got = await guard(() => api(path, {method: "POST"}), said);
        if (!open(mine)) return;
        if (got) d = got;
        paint();
      });
    };
    act("#catch-go", base, "Couldn't start reading");
    act("#catch-stop", `${base}/stop`, "Couldn't stop");
    const poll = async () => {
      if (!open(mine)) return;
      const got = await api(base).catch(() => null);
      if (!open(mine)) return;
      if (got) d = got;
      if (d.run && d.run.state === "running") {     // only the words change while it runs, so focus stays put
        $("#catch-status").textContent = progress(d.run);
        $("#catch-events").innerHTML = eventItems(d.run);
        setTimeout(poll, POLL_MS);
      } else {
        paint();
      }
    };
    if (d.run && d.run.state === "running") setTimeout(poll, POLL_MS);
  };
  paint();
}
