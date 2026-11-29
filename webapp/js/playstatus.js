/* What a turn leaves beside the story: the character sheet and the event bar. A fold event opens the fold review. */
import {$, esc} from "./util.js";
import {foldReview} from "./folds.js";

export function createStatus(ctx) {
  const {slug, evbar} = ctx;
  const setSheet = lines => {
    const el = $("#sheet");
    if (el) el.innerHTML =
      '<div class="sheet-title">Character</div>' + esc(lines.join("\n"));
  };
  const setEvents = events => {
    // A fold event is the one worth acting on: ten turns just became a
    // paragraph, and from here on the model sees the paragraph. Make it a
    // button so the review is one click away at the moment it happens —
    // NOT a modal that interrupts reading every ten messages.
    evbar.innerHTML = (events || []).map(e => {
      const fold = e.startsWith("memory: folded scene");
      return fold
        ? `<button class="evt fold" data-fold="1"
             title="see what this fold wrote into memory">${esc(e)} ·
             review</button>`
        : `<span class="evt ${e.startsWith("validator:") ? "warn" : ""}">
             ${esc(e)}</span>`;
    }).join("");
    evbar.querySelectorAll("[data-fold]").forEach(b =>
      b.addEventListener("click", () => foldReview(slug)));
  };
  return {setSheet, setEvents};
}
