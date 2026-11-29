/* The transcript of the play view: painting turns, editing one, the per-turn menu, repainting from the store after a
   failed turn, and the error card. Turn numbers are positions in this element, so nothing else may be added to it. */
import {$, api, copyText, guard, esc, renderProse, toast} from "./util.js";
import {createTurnMenu} from "./turnmenu.js";
import {confirmModal} from "./modal.js";
import {gen} from "./playstate.js";

export function createTurns(ctx) {
  const {slug, transcript} = ctx;
  const renderSwipeBar = () => ctx.swipes.render();

  const bodyOf = d => d.querySelector(".turn-body");
  const paint = (d, text) => {         // set a turn's text (markdown for prose)
    d._raw = text;
    const b = bodyOf(d);
    if (d.classList.contains("narrator")) b.innerHTML = renderProse(text);
    else b.textContent = text;
  };
  const addTurn = (role, text) => {
    const d = document.createElement("div");
    d.className = `turn ${role}`;
    const body = document.createElement("span");
    body.className = "turn-body";
    d.appendChild(body);
    const pen = document.createElement("button");
    pen.className = "turn-edit"; pen.textContent = "✎"; pen.title = "edit";
    pen.setAttribute("aria-label", role === "player" ? "Edit your action" : "Edit this reply");   // a bare ✎ is read as a pencil, and there is one per turn
    pen.addEventListener("click", () => startEdit(d));   // ST-03
    d.appendChild(pen);
    d.appendChild(turnMenu.trigger(d));
    paint(d, text);
    transcript.appendChild(d);
    transcript.scrollTop = transcript.scrollHeight;
    return d;
  };
  const lastNarrator = () =>
    [...transcript.children].reverse().find(d =>
      d.classList.contains("narrator"));

  // ST-03: in-place message editor
  const startEdit = d => {
    if (gen.busy || d.querySelector(".turn-editor")) return;
    const idx = [...transcript.children].indexOf(d);
    const body = bodyOf(d);
    const ta = document.createElement("textarea");
    ta.className = "turn-editor"; ta.value = d._raw ?? body.textContent;
    const bar = document.createElement("div");
    bar.className = "turn-editbar";
    bar.innerHTML = '<button class="mini primary sv">Save</button>'
                  + '<button class="mini cx">Cancel</button>';
    body.style.display = "none";
    d.append(ta, bar); ta.focus();
    const close = () => { ta.remove(); bar.remove(); body.style.display = ""; };
    bar.querySelector(".cx").onclick = close;
    bar.querySelector(".sv").onclick = async () => {
      const text = ta.value.trim();
      try {
        await api(`/api/saves/${slug}/turns/${idx}`,
                  {method: "PUT", body: {text}});
      } catch (e) { toast(e.message); return; }
      paint(d, text); close();
    };
  };

  // The per-turn menu (D-056 item 11). Branching is offered on a reply only: a fork that ends on the player's own action has no
  // reply to continue from (D-006's snapshots are taken after a reply). Regenerating is offered on the last reply only, because
  // an earlier one cannot be rewritten without rewriting everything after it.
  const copyTurn = async d => {
    try { await copyText(d._raw ?? bodyOf(d).textContent); toast("Copied.", "ok"); }
    catch (_e) { toast("Couldn't copy. Select the text and copy it by hand."); }
  };
  const branchFrom = async d => {
    const n = [...transcript.querySelectorAll(".turn")].indexOf(d) + 1;
    if (!await confirmModal("Branch from here?",
        "Copies the story up to this reply and opens the copy. This story stays as it is.", "Branch")) return;
    const out = await guard(() => api(`/api/saves/${slug}/branch`, {method: "POST", body: {turn: n}}), "Couldn't branch");
    if (!out) return;
    if (out.warnings && out.warnings.length) toast(out.warnings.join("\n"));
    location.hash = `#play/${out.slug}`;
  };
  const turnMenu = createTurnMenu({transcript, itemsFor: d => {
    const reply = d.classList.contains("narrator");
    const wait = "Wait for the reply to finish.";
    const items = [
      {label: "Edit", run: () => startEdit(d), disabled: gen.busy, why: wait},
      {label: "Copy text", run: () => copyTurn(d)},
    ];
    if (reply) items.push({label: "Branch from here", run: () => branchFrom(d), disabled: gen.busy, why: wait});
    if (reply && d === lastNarrator()) {
      items.push({label: "Regenerate this reply", run: () => $("#retry").click(), disabled: gen.busy, why: wait});
    }
    return items;
  }});

  /* Repaint the transcript from the server's truth. After a failed turn the DOM
     and the store can disagree, and turn indices are derived from DOM position —
     so an edit would PUT to the wrong index and rewrite a different turn. */
  /* How many turns the DOM currently shows. Turn indices are DOM POSITION, so
     this must equal the store's count or ✎ edits and swipes address the wrong
     turn. Call it only once the in-flight bubbles have settled (an empty one is
     removed, a real one painted), which is when both are stored turns. */
  const domTurns = () => transcript.querySelectorAll(".turn").length;

  /* The `done` frame carries the store's authoritative turn count. Believing the
     stream instead was the bug: a generation that COMPLETES but stores nothing —
     prose-less output, deltas all rejected, or an ST-31 rule that empties the
     turn — sends `done`, not `error`, so the optimistic player bubble survived
     and the DOM went one turn ahead of the store. The next ✎ then PUT the edit
     to a neighbouring index and rewrote a different turn on disk, silently. */
  const reconcile = async (serverTurns) => {
    if (typeof serverTurns !== "number" || serverTurns === domTurns()) return false;
    await resync();
    return true;
  };

  const resync = async () => {
    try {
      const fresh = await api(`/api/saves/${slug}`);
      transcript.innerHTML = "";
      (fresh.turns || []).forEach(t => addTurn(t.role, t.text));
      ctx.swipe = fresh.swipes || {count: 1, idx: 0};
      renderSwipeBar();
    } catch (_e) { /* offline: leave what's on screen rather than blanking it */ }
  };

  /* An error the user can actually see and act on, in the transcript where the
     turn failed — the old 11.5px stageline was below the fold and had no retry. */
  const showTurnError = (msg, retryFn) => {
    if (msg.code === "aborted") {
      // The reader pressed Stop: that is what they asked for, not a failure. It used to be the red alert card with a
      // "Check settings" button.
      const note = document.createElement("div");
      note.className = "turn-note";
      note.setAttribute("role", "status");
      note.textContent = msg.restored ? "Stopped. Your earlier version is back." : "Stopped.";
      transcript.appendChild(note);
      transcript.scrollTop = transcript.scrollHeight;
      return;
    }
    const box = document.createElement("div");
    box.className = "turn-error";
    box.setAttribute("role", "alert");
    const title = msg.code === "busy" ? "Already generating"
      : msg.code === "auth" ? "The API key was rejected"
      : msg.code === "connection" ? "Can't reach the model"
      : msg.code === "context" ? "This story is too long for the model"
      : msg.code === "restored" ? "Nothing new came back"
      : msg.code === "aborted" ? "Stopped" : "That turn didn't go through";
    // "restored" already says it; any other failure of a retry or a swipe adds that the earlier version is back
    const back = msg.restored && msg.code !== "restored" ? " Your earlier version is back." : "";
    box.innerHTML = `<b>${esc(title)}</b><p>${esc((msg.text || "") + back)}</p>`;
    const row = document.createElement("div");
    row.className = "row";
    if (retryFn && msg.code !== "aborted") {
      const again = document.createElement("button");
      again.className = "primary"; again.textContent = "Try again";
      again.addEventListener("click", () => { box.remove(); retryFn(); });
      row.appendChild(again);
    }
    const settings = document.createElement("button");
    settings.textContent = "Check settings";
    settings.addEventListener("click", () => { location.hash = "#settings"; });
    row.appendChild(settings);
    box.appendChild(row);
    transcript.appendChild(box);
    transcript.scrollTop = transcript.scrollHeight;
  };

  return {addTurn, bodyOf, paint, lastNarrator, domTurns, reconcile, resync, showTurnError};
}
