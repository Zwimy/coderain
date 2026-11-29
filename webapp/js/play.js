/* The play view: transcript, composer, sheet, and what opens over them. Its parts are their own modules (D-056 item 19):
   playturns.js (the transcript), playswipes.js (alternative versions), playrun.js (generating a turn), playstatus.js (the sheet
   and events), playaids.js, playmemory.js, playnote.js, talk.js; the chapter plan, context inspector and fold review were
   already apart (outline.js, context.js, folds.js). */
import {$, api, esc, guard, toast, view} from "./util.js";
import {canonModal} from "./canon.js";
import {attachFind} from "./find.js";
import {displayModal} from "./display.js";
import {outlineModal} from "./outline.js";
import {contextModal} from "./context.js";
import {promptModal} from "./modal.js";
import {gen} from "./playstate.js";
import {createStatus} from "./playstatus.js";
import {createTurns} from "./playturns.js";
import {createSwipes} from "./playswipes.js";
import {createRunner} from "./playrun.js";
import {wireAids} from "./playaids.js";
import {wireMemory} from "./playmemory.js";
import {wireNote} from "./playnote.js";
import {talkDrawer} from "./talk.js";

/* ---------- play ---------- */
let _playKeys = null;          // the play view's keydown handler, so it can be swapped

export async function renderPlay(slug) {
  const s = await api(`/api/saves/${slug}`);
  s.companions = s.companions || [];        // never deref undefined (play head + Talk)
  view.innerHTML = `<div id="play" data-view="story">
    ${s.rpg ? `<div id="view-tabs" role="tablist" aria-label="Story or character sheet">
      <button role="tab" id="tab-story" aria-selected="true" aria-controls="story-col">Story</button>
      <button role="tab" id="tab-sheet" aria-selected="false" tabindex="-1" aria-controls="sheet">Sheet</button>
    </div>` : ""}
    <div id="story-col">
      <div id="play-head">
        <button id="back">← Library</button>
        <div class="title">${esc(s.title)}</div>
        <div class="clock">${esc(s.clock || "")}</div>
        <button id="edit-btn" title="edit this story's characters, lore &amp; world"
          >Edit</button>
        <button id="note-btn" title="author's note: steer tone &amp; pacing"
          >Note</button>
        <button id="mem-btn" title="inspect &amp; repair what the story remembers"
          >Memory</button>
        <button id="plan-btn" title="the rolling chapter plan: steer the story ahead"
          >Plan</button>
        <button id="ctx-btn" title="what the model actually receives this turn"
          >Context</button>
        <button id="canon-btn" title="what the story remembers about each person, and your corrections to it"
          >Canon</button>
        <button id="talk-btn" ${s.companions.length ? "" : "disabled"}
          title="${s.companions.length ? "private companion chat"
                 : "no companions yet"}">Talk</button>
        <button id="find-btn" aria-expanded="false" aria-controls="find-bar"
          title="find a word in this story">Find</button>
        <button id="display-btn" aria-label="Display settings" title="text size and background rain">Aa</button>
      </div>
      <!-- Outside #transcript on purpose: the pen and retry address a turn by its position in it, so nothing may be added there. -->
      <div id="find-bar" role="search" aria-label="Find in the story" hidden>
        <input id="find-q" type="search" placeholder="Find in the story" aria-label="Find in the story" autocomplete="off">
        <span id="find-count" role="status" aria-live="polite"></span>
        <button id="find-prev" aria-label="Previous match">↑</button>
        <button id="find-next" aria-label="Next match">↓</button>
        <button id="find-close" aria-label="Close find">✕</button>
      </div>
      <div id="transcript" aria-label="Story"></div>
      <!-- role=status announces progress WITHOUT stealing focus. Deliberately
           NOT on #transcript: role=status implies aria-atomic, so a live region
           around streaming prose would re-announce the whole passage on every
           chunk. The turn itself carries aria-busy while it streams. -->
      <div id="stageline" role="status" aria-live="polite"></div>
      <div id="eventbar"></div>
      <div id="composer">
        <div id="play-actions">
          <button id="continue">Continue</button>
          <button id="undo">Undo</button>
          <button id="retry">Retry</button>
          <button id="branch">Branch…</button>
          <button id="aids-btn" title="this story's reply length, quick actions, output cleanup rules and fate"
            >Play aids</button>
          <button id="stop" class="hidden" title="stop generating">■ Stop</button>
        </div>
        <div id="quick-bar"></div>
        <div id="composer-inner">
          <button id="suggest" title="let the AI draft your next action" aria-label="Draft my next action with AI">✍</button>
          <textarea id="action" placeholder="What do you do?"></textarea>
          <button class="primary" id="send">Send</button>
        </div>
      </div>
    </div>
    ${s.rpg ? '<aside id="sheet"></aside>' : ""}
  </div>`;

  const transcript = $("#transcript");
  attachFind({transcript, bar: $("#find-bar"), button: $("#find-btn")});
  // Below 900px the story and the character sheet do not fit side by side: the sheet is a tab (above that the tabs are hidden and
  // both show). The sheet used to be display:none there, so an RPG story on a phone had no way to see its own sheet.
  const tabs = $("#view-tabs");
  if (tabs) {
    const showTab = which => {
      $("#play").dataset.view = which;
      for (const b of tabs.querySelectorAll("[role=tab]")) {
        const on = b.id === `tab-${which}`;
        b.setAttribute("aria-selected", String(on));
        b.tabIndex = on ? 0 : -1;
      }
    };
    tabs.addEventListener("click", ev => {
      const tab = ev.target.closest("[role=tab]");
      if (tab) showTab(tab.id.replace("tab-", ""));
    });
    tabs.addEventListener("keydown", ev => {
      if (ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") return;
      ev.preventDefault();
      const next = $("#play").dataset.view === "story" ? "sheet" : "story";
      showTab(next);
      $(`#tab-${next}`).focus();
    });
  }
  $("#display-btn").addEventListener("click", displayModal);
  const stage = $("#stageline");
  const evbar = $("#eventbar");

  // What the modules share about this view. The swipe state is the server's (it knows which version is showing, ST-02).
  const ctx = {slug, transcript, stage, evbar, swipe: s.swipes || {count: 1, idx: 0}, aborter: null};
  ctx.status = createStatus(ctx);
  ctx.turns = createTurns(ctx);
  ctx.swipes = createSwipes(ctx);
  ctx.runner = createRunner(ctx);
  const {addTurn, resync} = ctx.turns;
  const {setSheet, setEvents} = ctx.status;
  const {run, resume} = ctx.runner;
  const renderSwipeBar = () => ctx.swipes.render();
  const swipeMove = dir => ctx.swipes.move(dir);

  s.turns.forEach(t => addTurn(t.role, t.text));
  setSheet(s.sheet || []);
  renderSwipeBar();

  resume();

  $("#suggest").addEventListener("click", async () => {
    if (gen.busy) return;
    const b = $("#suggest"); b.disabled = true; const was = b.textContent;
    b.textContent = "…";
    // Capture THIS view's composer, and check it is still on screen when the
    // model answers. $("#action") is a document-wide lookup resolved after a
    // round-trip, so opening another story mid-suggest wrote story A's action
    // into story B's composer — one Enter away from committing it to B.
    const composer = $("#action");
    try {
      const out = await api(`/api/saves/${slug}/impersonate`, {method: "POST"});
      if (composer.isConnected) { composer.value = out.text; composer.focus(); }
    } catch (e) { toast(e.message); }
    if (b.isConnected) { b.disabled = false; b.textContent = was; }
  });

  const send = async () => {
    const text = $("#action").value.trim();
    if (!text || gen.busy) return;
    $("#action").value = "";
    await run(`/api/saves/${slug}/turn`, {text}, text);
  };
  $("#send").addEventListener("click", send);
  $("#action").addEventListener("keydown", ev => {
    // isComposing: without it, Japanese/Chinese/Korean users fire a turn while
    // still composing a word with the IME.
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault(); send();
    }
  });

  /* Keyboard shortcuts. There were none beyond Enter-to-send; SillyTavern users
     in particular expect arrow-key swiping. Ignored while typing or in a modal. */
  const playKeys = ev => {
    if (!document.body.contains(transcript)) return;      // view changed
    if (!$("#modal-root").classList.contains("hidden")) return;
    const t = ev.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA"
              || t.isContentEditable)) return;
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (ev.key === "ArrowLeft") { ev.preventDefault(); swipeMove(-1); }
    else if (ev.key === "ArrowRight") { ev.preventDefault(); swipeMove(1); }
    else if (ev.key === "r" && !gen.busy) { ev.preventDefault(); $("#retry").click(); }
    else if (ev.key === "u" && !gen.busy) { ev.preventDefault(); $("#undo").click(); }
    else if (ev.key === "Escape" && gen.busy && ctx.aborter) {
      ev.preventDefault(); $("#stop").click();
    }
  };
  // Replace, never stack: renderPlay runs again on every story switch.
  if (_playKeys) document.removeEventListener("keydown", _playKeys);
  _playKeys = playKeys;
  document.addEventListener("keydown", playKeys);

  wireAids({slug, send, actions: s.quick_actions});

  $("#back").addEventListener("click", () => { location.hash = "#library"; });
  $("#continue").addEventListener("click", () => {
    if (!gen.busy) run(`/api/saves/${slug}/continue`);
  });
  $("#undo").addEventListener("click", async () => {
    if (gen.busy) return;
    const out = await guard(() => api(`/api/saves/${slug}/undo`, {method: "POST"}),
                            "Couldn't undo");
    if (out && out.ok) {
      // Repaint from the server, not by counting DOM children — an error card is
      // also a child, so the old count-based removal could drop a real turn or
      // leave a stale one.
      await resync();
      setSheet(out.sheet || []);
      setEvents(["undone. Try a different action"]);
    } else if (out) {
      toast("Nothing to undo yet.");
    }
  });
  $("#retry").addEventListener("click", async () => {
    if (gen.busy) return;
    if (!store_turn_count()) return;
    // Do NOT prune the DOM up front: if the server's rollback never happens
    // (409, model down) the transcript would be two turns shorter than the
    // store, and turn indices come from DOM position — a later edit would
    // rewrite the wrong turn. run() repaints from server truth instead.
    // Only on SUCCESS. run()'s failure path resyncs and then appends the
    // "That turn didn't go through / Try again" card; resyncing again here
    // wiped it (resync rebuilds the transcript from scratch), so a retry whose
    // model call failed destroyed the last exchange and said nothing at all.
    if (await run(`/api/saves/${slug}/retry`, undefined, undefined, true)) {
      await resync();
    }
  });
  // The true turn count lives on the server; .turn divs in the DOM can be out of
  // step with it (error cards, mid-stream nodes), so ask rather than count.
  const store_turn_count = () =>
    transcript.querySelectorAll(".turn").length;
  $("#branch").addEventListener("click", async () => {
    const info = await guard(() => api(`/api/saves/${slug}`), "Couldn't read the story");
    if (!info) return;
    const total = (info.turns || []).length;
    const n = await promptModal("Branch this story", {
      placeholder: `1 to ${total}`, okLabel: "Branch",
      hint: `Copies the story and rewinds it to that turn. It has ${total} so far.`});
    if (!n) return;
    try {
      const out = await api(`/api/saves/${slug}/branch`,
                            {method: "POST", body: {turn: Number(n)}});
      if (out.warnings && out.warnings.length) toast(out.warnings.join("\n"));
      location.hash = `#play/${out.slug}`;
    } catch (e) { toast(e.message); }
  });
  wireMemory({slug, resync});

  $("#plan-btn").addEventListener("click", () => outlineModal(slug));
  $("#ctx-btn").addEventListener("click", () => contextModal(slug));
  $("#canon-btn").addEventListener("click", () => canonModal(slug));
  $("#talk-btn").addEventListener("click", () => talkDrawer(slug, s.companions));
  $("#edit-btn").addEventListener("click", () => { location.hash = `#edit/${slug}`; });
  wireNote(slug);

  // A brand-new save generates its opening now that every control is wired — so
  // the quick-action bar / Aids / composer are all live while it streams.
  if (!s.turns.length) await run(`/api/saves/${slug}/opening`);
}
