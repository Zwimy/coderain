/* The private companion chat. It never enters the story. */
import {$, esc, sse} from "./util.js";
import {watchLabels} from "./a11y.js";

export function talkDrawer(slug, companions) {
  if ($("#talk-drawer")) { $("#talk-drawer").remove(); return; }
  const d = document.createElement("div");
  d.id = "talk-drawer";
  // It lives on <body>, outside the view and the dialog the labels are watched in, so it names itself and is watched below.
  d.setAttribute("role", "complementary");
  d.setAttribute("aria-label", "Talk to a companion");
  d.innerHTML = `
    <div class="row" style="align-items:center">
      <select id="talk-who" aria-label="Who to talk to">${companions.map(c =>
        `<option>${esc(c)}</option>`).join("")}</select>
      <button id="talk-close" style="flex:0" aria-label="Close the chat">✕</button>
    </div>
    <div id="talk-log" role="log" aria-label="The conversation">(This chat stays between you two. It never enters
the story transcript.)\n</div>
    <div id="talk-row">
      <input id="talk-input" placeholder="Say something…">
      <button class="primary" id="talk-send" style="flex:0">Send</button>
    </div>`;
  document.body.appendChild(d);
  watchLabels(d);
  const log = $("#talk-log");
  let sending = false;                  // drawer-local; the server lock guards the rest
  const send = async () => {
    const text = $("#talk-input").value.trim();
    const who = $("#talk-who").value;
    if (!text || sending) return;
    $("#talk-input").value = "";
    log.textContent += `\nYou → ${who}: ${text}\n${who}: `;
    sending = true;
    try {
      await sse(`/api/saves/${slug}/talk`, {name: who, text}, {
        chunk: m => { log.textContent += m.text;
                      log.scrollTop = log.scrollHeight; },
        error: m => { log.textContent += `[error: ${m.text}]`; },
      });
    } catch (e) { log.textContent += `[error: ${e.message}]`; }
    log.textContent += "\n";
    sending = false;
  };
  $("#talk-send").addEventListener("click", send);
  $("#talk-input").addEventListener("keydown", ev => {
    // Shift+Enter for a newline (there was no way to write a multi-line message
    // to a companion), and never send mid-IME-composition.
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault(); send();
    }
  });
  $("#talk-close").addEventListener("click", () => d.remove());
}
