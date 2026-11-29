/* Running a turn: the stream, Stop, the errors and the empty results, and what a view opened mid-turn does. */
import {$, api, sse, toast} from "./util.js";
import {gen} from "./playstate.js";

export function createRunner(ctx) {
  const {slug, transcript, stage, evbar} = ctx;
  const {addTurn, bodyOf, paint, domTurns, reconcile, resync, showTurnError} = ctx.turns;
  const {setSheet, setEvents} = ctx.status;
  const renderSwipeBar = () => ctx.swipes.render();

  const setBusy = on => {
    // The FLAG is app-wide and must always be written, even for a detached
    // view. Returning early here latched `gen.busy` on forever when the user left
    // the play view mid-stream: every control looked enabled and did nothing
    // for the rest of the session, with no error, and only a reload recovered.
    gen.busy = on;
    // The NODES, though, belong to a page that may no longer be on screen — a
    // still-pending run must not toggle the new page's controls.
    if (!document.body.contains(transcript)) return;
    ["send", "continue", "undo", "retry", "branch", "suggest"].forEach(id => {
      const b = $("#" + id); if (b) b.disabled = on;
    });
    transcript.querySelectorAll(".swipebar button, .turn-edit")
      .forEach(b => b.disabled = on);
  };
  /* `ownsRepaint`: the caller repaints from server truth itself, so run() must
     not claim the turn was discarded when the DOM and the store differ. Retry
     deliberately leaves the old exchange on screen while it regenerates (see its
     handler), so a SUCCESSFUL retry ends this function one turn ahead — which is
     not a rollback and must not be reported as one. */
  const run = async (path, body, playerText, ownsRepaint) => {
    if (gen.busy) return;
    setBusy(true);
    gen.slug = slug;
    evbar.innerHTML = "";
    transcript.querySelectorAll(".turn-error, .turn-note").forEach(b => b.remove());
    transcript.querySelectorAll(".swipebar").forEach(b => b.remove());
    // Elapsed time + a hint once the wait passes Nielsen's 10s attention limit:
    // a 30s+ planner stage under a static "Thinking…" reads as a hang.
    const t0 = Date.now();
    let label = "Thinking…";
    stage.textContent = label;
    const ticker = setInterval(() => {
      const s = Math.round((Date.now() - t0) / 1000);
      const hint = s >= 10 ? ". The planning stage can take a while on local models" : "";
      stage.textContent = `${label} ${s}s${hint}`;
    }, 1000);
    ctx.aborter = new AbortController();
    $("#stop").classList.remove("hidden");
    $("#stop").disabled = false;      // was disabled after a prior Stop click

    // BEFORE the optimistic bubbles go in. Taken after them, this counted the
    // in-flight nodes as stored turns, so `serverTurns < storeBefore` fired on
    // every SUCCESSFUL retry — the exact case the comment below claimed it had
    // stopped. Four commits have now touched this branch and the arithmetic is
    // the part that keeps going wrong, so it is measured where its name is true.
    const storeBefore = domTurns();
    const optimistic = playerText !== undefined ? addTurn("player", playerText) : null;
    const live = addTurn("narrator", "");
    const liveBody = bodyOf(live);
    live.classList.add("pending");   // blinking caret until prose streams in
    live.setAttribute("aria-busy", "true");
    let settled = null;                  // ST-31: the regex-cleaned stored text
    let serverTurns = null;              // the store's authoritative turn count
    let streamed = false;                // did any NON-EMPTY chunk arrive
    let failed = null;
    try {
      await sse(path, body, {
        stage: m => { label = m.text; },
        chunk: m => { if (m.text) streamed = true;   // an EMPTY chunk is not prose
                      live.classList.remove("pending");
                      liveBody.textContent += m.text;
                      transcript.scrollTop = transcript.scrollHeight; },
        done: m => { setEvents(m.events); setSheet(m.sheet || []);
                     // Optional chaining on EVERY document-wide lookup in this
                     // function, not just #stop. With the play view detached a
                     // null deref here throws inside the SSE callback, sse()
                     // rejects, and the failure path below then derefs #action
                     // — uncaught, so run() never reaches setBusy(false) and
                     // the app-wide gen.busy flag stays latched for the session.
                     const clk = $(".clock"); if (clk) clk.textContent = m.clock || "";
                     serverTurns = m.turns;
                     if (m.text != null) settled = m.text; },
        error: m => { failed = m; },
      }, ctx.aborter.signal);
    } catch (e) {
      failed = e.name === "AbortError"
        ? {code: "aborted", text: "You stopped this turn."}
        : {code: "network", text: e.message};
    }
    clearInterval(ticker);
    stage.textContent = "";
    // Optional chaining: when the stream ends while the user is on another
    // view, #stop is gone and this threw a TypeError that killed run() before
    // its terminal setBusy(false) — the second route to a permanently locked UI.
    $("#stop")?.classList.add("hidden");
    ctx.aborter = null;
    live.classList.remove("pending");
    live.removeAttribute("aria-busy");
    // ST-31: settle the raw streamed turn onto the cleaned, stored version. Only a
    // NON-EMPTY settle applies — an empty done.text must never wipe a good turn.
    if (settled && liveBody.textContent) liveBody.textContent = settled;
    if (!liveBody.textContent) live.remove();
    else paint(live, liveBody.textContent);   // ST-06: apply markdown

    if (failed) {
      // The server stored nothing, so the optimistic player bubble would leave
      // the DOM one turn AHEAD of the transcript.
      if (optimistic) optimistic.remove();
      // Repaint from server truth BEFORE showing the card — resync() rebuilds
      // the transcript, so a card appended first would be wiped out again.
      await resync();
      // NO "Try again" for a destructive path. /retry rolls the last exchange
      // back before it regenerates, so re-issuing it hits whatever exchange is
      // now last: after a failed retry the button destroyed a DIFFERENT,
      // healthy exchange, and on a one-exchange story it replaced the whole
      // story with a fresh opening. The retry hotkey is still there when the
      // reader actually wants that.
      const destructive = /\/(retry|swipe-gen)$/.test(path);
      // The server puts the exchange back when a retry fails, is stopped or comes back empty (D-057): say so when the
      // story on screen is the length it was.
      failed.restored = destructive && domTurns() === storeBefore;
      showTurnError(failed, destructive ? null
        : playerText !== undefined ? () => run(path, body, playerText)
        : () => run(path, body));
      const action = $("#action");
      if (playerText !== undefined && action && !action.value) {
        action.value = playerText;            // never lose what they typed
      }
    } else if (typeof serverTurns === "number" && serverTurns < storeBefore) {
      // The story is SHORTER than before this run — turns were rolled back and
      // not replaced. This branch exists for retry, which owns its repaint and
      // is therefore skipped by the one below: a retry whose regeneration came
      // back empty deleted the exchange in silence, and that is the one
      // destructive path that most needs to speak up.
      await resync();
      toast("That turn produced nothing and was discarded.", "info");
    } else if (!ownsRepaint && await reconcile(serverTurns)) {
      // Same length, but the screen is ahead of the store — the turn produced
      // nothing and its optimistic bubble has to go. Retry is exempt: it
      // legitimately ends one bubble ahead while it regenerates.
      toast("That turn produced nothing and was discarded.", "info");
    } else if (!streamed && domTurns() === storeBefore) {
      // Continue. It is the one caller with NEITHER property the two branches
      // above rely on: it appends no optimistic bubble (so the DOM never runs
      // ahead) and it stores nothing (so the story never gets shorter). An
      // empty Continue was therefore reported nowhere — the reader clicked,
      // watched "Thinking… 14s", and got back an unchanged screen in silence.
      // Keyed on the DOM, not on the done frame's count: an empty generation
      // does not always deliver one, and a branch that silently does nothing
      // when its input is null is how this was missed the first time. By here
      // the live bubble is already removed if it stayed empty, so domTurns()
      // is the store's count whenever nothing was stored.
      //
      // Added as a separate branch rather than by loosening one above, because
      // Send and retry are already caught earlier in this chain and must not
      // move: Send-empty keeps its optimistic bubble (so the DOM is ahead and
      // reconcile catches it) and retry-empty makes the story shorter.
      // Invariant 2: degrading is fine, degrading invisibly is not.
      toast("That turn produced nothing and was discarded.", "info");
    }
    // A fresh turn resets alternates. A retry keeps the old text as one, and its handler reads the real state from the server
    // (resync) once this returns. A FAILED run has just done that itself (a failed retry puts the old versions back): leave it.
    if (!failed) ctx.swipe = {count: 1, idx: 0};
    renderSwipeBar();
    gen.slug = null;
    setBusy(false);
    for (const hook of [...gen.onEnd]) { gen.onEnd.delete(hook); hook(); }   // views opened while this ran
    return !failed;                 // callers must not repaint over the error card
  };

  $("#stop").addEventListener("click", () => {
    toast("Stopping…", "info");
    $("#stop").disabled = true;
    // Cooperative cancel: the server sends a clean 'aborted' frame and drops the
    // half-written turn itself. Aborting the fetch instead would race that
    // cleanup and could leave the DOM out of step with the file. The stream
    // closes on its own once the server bails, and run()'s error path resyncs.
    api(`/api/saves/${slug}/cancel`, {method: "POST"}).catch(() => {});
  });

  /* Called once the view is painted. */
  const resume = () => {
    // A turn started in an earlier visit is still generating. Say so, keep this view's controls off until it ends, offer Stop
    // when it is THIS story's turn (Stop cancels the story this view shows), and repaint from the store when it is over: the
    // run that finishes paints into a view that is gone.
    if (gen.busy) {
      const mine = gen.slug === slug;
      setBusy(true);
      stage.textContent = mine ? "Still generating the turn you started…"
        : "A turn in another story is still generating…";
      if (mine) { $("#stop").classList.remove("hidden"); $("#stop").disabled = false; }
      gen.onEnd.add(async () => {
        if (!document.body.contains(transcript)) return;
        // Repaint BEFORE the controls come back. They used to come back first, so for the length of one request Send was live
        // over a transcript that still showed the half-finished exchange (a smoke case saw it about one run in ten). resync()
        // swallows its own errors, so the controls are released either way.
        if (mine) await resync();
        if (!document.body.contains(transcript)) return;       // the reader left while it repainted
        stage.textContent = "";
        $("#stop")?.classList.add("hidden");
        setBusy(false);
      });
    }
  };

  return {run, setBusy, resume};
}
