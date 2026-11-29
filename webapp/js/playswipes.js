/* ST-02: the alternative versions of the last reply (◄ ►), and writing a new one. */
import {$, api, sse} from "./util.js";
import {gen} from "./playstate.js";

export function createSwipes(ctx) {
  const {slug, transcript, stage} = ctx;
  const {bodyOf, paint, lastNarrator, domTurns, resync, showTurnError} = ctx.turns;
  const {setSheet, setEvents} = ctx.status;
  const setBusy = on => ctx.runner.setBusy(on);

  // ST-02: swipe control on the last narrator turn
  const renderSwipeBar = () => {
    transcript.querySelectorAll(".swipebar").forEach(b => b.remove());
    const d = lastNarrator();
    if (!d) return;
    const bar = document.createElement("div");
    bar.className = "swipebar";
    // Labelled: "◄ 1/1 ►" gave no clue that ► GENERATES a new alternative.
    bar.innerHTML =
      `<button class="mini swl" title="previous version (left arrow)"
         aria-label="Previous version" ${ctx.swipe.idx ? "" : "disabled"}>◄</button>`
      + `<span ${ctx.swipe.count > 1 ? 'title="Earlier versions are kept until your next move."' : ""}
           >Version ${ctx.swipe.idx + 1} of ${ctx.swipe.count}</span>`
      + `<button class="mini swr" aria-label="Next or new version"
           title="next version: at the end, writes a new one (right arrow)"
           >►</button>`
      + `<span class="hint muted">${ctx.swipe.idx + 1 === ctx.swipe.count
          ? "› writes a new one" : ""}</span>`;
    d.appendChild(bar);
    bar.querySelector(".swl").onclick = () => swipeMove(-1);
    bar.querySelector(".swr").onclick = () => swipeMove(1);
  };
  let swiping = false;                  // serialize ◄/► so fast clicks can't race
  const swipeMove = async dir => {
    if (gen.busy || swiping) return;
    swiping = true;
    try {
      if (dir < 0) {
        if (ctx.swipe.idx === 0) return;
        const out = await api(`/api/saves/${slug}/swipe`,
                              {method: "POST", body: {dir: -1}});
        paint(lastNarrator(), out.text); ctx.swipe = {count: out.count, idx: out.idx};
        renderSwipeBar();
      } else if (ctx.swipe.idx + 1 < ctx.swipe.count) {
        const out = await api(`/api/saves/${slug}/swipe`,
                              {method: "POST", body: {dir: 1}});
        paint(lastNarrator(), out.text); ctx.swipe = {count: out.count, idx: out.idx};
        renderSwipeBar();
      } else {
        await swipeGen();               // past the end → generate a new one
      }
    } finally { swiping = false; }
  };
  const swipeGen = async () => {
    const d = lastNarrator();
    if (!d || gen.busy) return;
    setBusy(true); stage.textContent = "Thinking…";
    gen.slug = slug;
    $("#stop").classList.remove("hidden");
    $("#stop").disabled = false;          // Stop works here too: the exchange is put back, so it cannot lose anything (D-057)
    const body = bodyOf(d); body.textContent = ""; d.classList.add("pending");
    transcript.querySelectorAll(".swipebar, .turn-error, .turn-note").forEach(b => b.remove());
    let failedSwipe = null;
    // Only a COMPLETED generation becomes a variant. The `done` frame is the
    // signal, not the first chunk: Stop mid-stream leaves prose on screen that
    // the server never stored, and counting that enabled a ◄ pointing at a
    // variant which does not exist — which then wrote it over a real turn.
    let serverTurns = null;
    const before = domTurns();
    try {
      await sse(`/api/saves/${slug}/swipe-gen`, undefined, {
        stage: m => { stage.textContent = m.text; },
        chunk: m => { d.classList.remove("pending"); body.textContent += m.text;
                      transcript.scrollTop = transcript.scrollHeight; },
        done: m => { serverTurns = m.turns;
                     setEvents(m.events); setSheet(m.sheet || []);
                     $(".clock").textContent = m.clock || "";
                     if (m.text != null) body._settle = m.text; stage.textContent = ""; },
        error: m => { failedSwipe = m; },
      });
    } catch (e) { failedSwipe = {code: "network", text: e.message}; }
    d.classList.remove("pending");
    stage.textContent = "";
    $("#stop")?.classList.add("hidden");
    // The store's turn COUNT decides, not the arrival of a `done` frame. `done`
    // also fires when the regeneration produced nothing: the server has already
    // deleted the exchange and dropped its swipe state, so counting a variant
    // there left a ghost bubble reading "Version 2 of 2" over a transcript two
    // turns shorter, and the next ◄ painted the previous exchange's prose into
    // it — the same text twice on screen, and ✎ addressing turns that are gone.
    // Also when NOTHING streamed. The count is not sufficient on its own: if
    // the tail is not a narrator turn (a quad turn whose Director applied
    // deltas but whose Writer wrote nothing keeps the player turn and stores no
    // narration), swipe_generate refuses and returns without doing anything —
    // so the count matches, and this fell through to paint the buffer it had
    // just cleared OVER a real stored turn, under a bar advertising a variant
    // that does not exist.
    if (serverTurns !== before || !body.textContent.trim()) {
      gen.slug = null;
      setBusy(false);
      await resync();                       // the server put the exchange back, so this shows it
      if (failedSwipe) {
        failedSwipe.restored = domTurns() === before;
        showTurnError(failedSwipe, null);
      }
      for (const hook of [...gen.onEnd]) { gen.onEnd.delete(hook); hook(); }
      return;
    }
    if (body._settle && body.textContent) body.textContent = body._settle;
    paint(d, body.textContent);
    ctx.swipe = {count: ctx.swipe.count + 1, idx: ctx.swipe.count};
    gen.slug = null;
    setBusy(false); renderSwipeBar();
    for (const hook of [...gen.onEnd]) { gen.onEnd.delete(hook); hook(); }
  };

  return {render: renderSwipeBar, move: swipeMove};
}
