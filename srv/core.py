"""Shared app state and the helpers every router leans on.

`app`, the Library/profile singletons, the single generation lock, the
engine cache, and the SSE pump live here. `_cfg` is REBOUND whenever
settings change, so routers must read it as `core._cfg`, never bind it
at import time."""
from __future__ import annotations

import contextlib
import copy
import json
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import FastAPI
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.responses import StreamingResponse
from coderain import features
from coderain import templates
from coderain.aids import clean_quick_actions, clean_regex_rules
from coderain.config import ROOT as DATA_ROOT
from coderain.config import load_config
from coderain.engine import Engine
from coderain.memory import Library
from coderain.memory import MemoryStore
from coderain.memory import safe_output_regex
from coderain.profiles import CharacterProfiles
from coderain.profiles import PieceLibrary

# Data (saves/scenarios/config/.env) lives in the user's home dir — the
# repo root in dev, %LOCALAPPDATA%\Coderain in the frozen desktop build
# (see config._home_dir). Assets (webapp/) come from the bundle dir.
ROOT = DATA_ROOT

OLLAMA_TAGS = "http://localhost:11434/api/tags"

HOSTED_KEY_ENV = "HOSTED_API_KEY"

app = FastAPI(title="Coderain")

lib = Library(ROOT)
# seed the bundled world on a fresh install
lib.scenarios.ensure_default()

characters = CharacterProfiles(ROOT)

pieces_lib = PieceLibrary(ROOT)

_cfg = load_config()

_engines: dict[str, Engine] = {}

# The local GPU (and most single-key plans) can't run turns in parallel —
# one generation at a time, app-wide.
_gen_lock = threading.Lock()

# Cooperative cancel for the Stop button. Only one generation runs at a time
# (the lock), so a single flag is enough. The stream pump checks it between
# chunks/stages and bails; closing the inner generator then runs turn()'s
# cleanup, so a stopped turn leaves no orphan behind.
_cancel = threading.Event()

# Background memory folds (D-077): at most one at a time. While one is in flight (asking the model or writing), edits to a
# story are refused as during a turn, but turns, retries, swipes and undo go ahead. It takes the generation lock only to read
# what it will summarize and to write the answer, so a request that finds the lock held by that wait for it, which
# `_turn_active` (a streamed turn holds the lock) tells apart from a second turn.
_fold_busy = threading.Event()
_turn_active = threading.Event()
# The memory catch-up (D-088) also takes the lock only to read or write, for a moment. Set while it holds it, so a request
# that arrives just then waits for it instead of being told a turn is generating. It blocks no edits (unlike _fold_busy).
_memory_hold = threading.Event()
FOLD_WAIT_S = 600      # a fold's write can include planning the next chapter, a model call

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@app.middleware("http")
async def _same_origin_only(request, call_next):
    """Refuse mutating requests that came from another site's page.

    We bind to localhost, but that is NOT a security boundary: a browser tab on
    any website can POST here. CORS does not help, because a *simple* request is
    sent without a preflight — and both `multipart/form-data` uploads and POSTs
    with no body are simple. Without this guard, any page you visit while
    Coderain runs could rewrite instructions/writer-rules.md (the system prompt
    every story inherits), wipe turns via /undo, or loop /opening to burn hosted
    API credits. Requests with no Origin/Referer (curl, the desktop shell, the
    test client) are allowed — only a *foreign* origin is rejected.
    """
    if request.method not in _SAFE_METHODS:
        source = request.headers.get("origin") or request.headers.get("referer") or ""
        if source:
            try:
                origin_host = urlsplit(source).netloc.lower()
            except ValueError:
                origin_host = "invalid"
            if origin_host != (request.headers.get("host") or "").lower():
                return JSONResponse(
                    {"detail": "cross-origin request refused"}, status_code=403)
    return await call_next(request)


def _guard_slug(slug: str) -> str:
    """Reject a slug that isn't a clean id (a real slug equals slugify(slug)) — a
    boundary guard against path traversal on any endpoint that maps slug -> disk."""
    if not slug or slug != templates.slugify(slug):
        raise HTTPException(400, "invalid id")
    return slug

_MODEL_ERROR_TEXT = {
    "connection": "Can't reach the model. If you're running it locally, start "
                  "Ollama first; if you're using an API, check the base URL in "
                  "Settings.",
    "auth": "The API key was rejected. Re-enter it in Settings.",
    "timeout": "The model took too long to answer. Try again, or choose a "
               "smaller/faster model.",
    "context": "This story is longer than the model's context window. Lower the "
               "context budget in Settings, or branch to a shorter history.",
    "rate_limit": "The provider is rate-limiting this key. Wait a moment, then "
                  "retry.",
    "busy": "A turn is already generating. Wait for it to finish.",
    "unknown": "The model call failed.",
}


def _model_error_kind(exc: BaseException) -> str:
    """Classify a generation failure so the UI can say something actionable
    instead of showing a raw SDK string like 'Connection error.'"""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "connect" in name or "connect" in text or "refused" in text:
        return "connection"
    if "auth" in name or "401" in text or "unauthorized" in text \
            or "api key" in text or "invalid_api_key" in text:
        return "auth"
    if "timeout" in name or "timed out" in text:
        return "timeout"
    if "429" in text or "rate limit" in text or "ratelimit" in name:
        return "rate_limit"
    if "context" in text and ("length" in text or "window" in text
                              or "token" in text):
        return "context"
    return "unknown"


def _model_error_text(exc: BaseException) -> str:
    """A plain-language message. Never the raw exception: it can carry absolute
    filesystem paths, and 'Connection error.' tells a new user nothing."""
    return _MODEL_ERROR_TEXT[_model_error_kind(exc)]


@contextlib.contextmanager
def _exclusive(edits: bool = True):
    """Run a save-mutating (non-streaming) op under the single generation lock,
    failing fast with 409 rather than blocking if a turn is in flight — so an
    edit/undo/delete never races a generation nor hangs on a stuck stream.

    `edits` (the default) is refused while a background fold is in flight (D-077): a
    summary made from the old text must not overwrite a change made meanwhile. Undo,
    swipe and turn edits pass False; the fold checks the transcript before writing."""
    if edits and _fold_busy.is_set():
        raise HTTPException(409, "a memory summary is still being written, try again in a moment")
    if not _gen_lock.acquire(blocking=False) and not _wait_for_fold_write():
        raise HTTPException(409, "a turn is generating, try again in a moment")
    try:
        yield
    finally:
        _gen_lock.release()


def _held_by_memory() -> bool:
    """Is the lock held by a background fold or a memory catch-up, reading or writing, rather than by a turn?"""
    return (_fold_busy.is_set() or _memory_hold.is_set()) and not _turn_active.is_set()


def _wait_for_fold_write() -> bool:
    """When the lock is held by a background fold's write or a memory catch-up rather than by a turn, wait for it.
    -> the lock is ours."""
    return _held_by_memory() and _gen_lock.acquire(timeout=FOLD_WAIT_S)


def _start_background_fold(eng: Engine) -> bool:
    """Start the due folds on their own thread (D-077). Called with the generation lock held, after a turn."""
    if _fold_busy.is_set() or not eng.summarizer.due():
        return False
    _fold_busy.set()
    threading.Thread(target=_fold_in_background, args=(eng,), daemon=True, name="coderain-fold").start()
    return True


def _fold_in_background(eng: Engine) -> None:
    """Run the due folds: read under the lock, ask the model without it, write under it. A step whose story changed while
    the model answered is dropped (and said so); it is made again after a later turn."""
    try:
        llm = copy.copy(eng.llm)        # its own stage label, so a turn running meanwhile is not billed as the fold
        snapped = False
        while True:
            with _gen_lock:
                if not eng.summarizer.due():
                    return
                eng.fold_events += eng.summarizer.prepare(snapped)
                snapped = True
                step = eng.summarizer.next_step()
            if step is None:
                return
            answer = eng.summarizer.ask(step, llm=llm)            # the slow part, with the lock free
            with _gen_lock:
                got = eng.summarizer.apply_step(step, answer)
                if got is not None:
                    eng.fold_events += got
            if got is None:
                eng.store.log_degraded("fold", "the story changed while a background summary was written; it was dropped "
                                               "and will be made again")
                return
    except Exception as e:  # noqa: BLE001 - a background thread must not die silently
        eng.store.log_degraded("fold", f"background summary failed: {type(e).__name__}: {e}"[:400])
    finally:
        _fold_busy.clear()


def _engine(slug: str) -> Engine:
    _guard_slug(slug)
    if slug not in _engines:
        try:
            store = lib.saves.store(slug)
        except FileNotFoundError:
            raise HTTPException(404, f"no such save: {slug}")
        eng = Engine(_cfg, store)
        if eng.canon_shadow is not None:
            eng.canon_shadow.busy = _gen_lock.locked    # shadow mode yields to a turn
        _engines[slug] = eng
    return _engines[slug]


def _reload_config() -> None:
    global _cfg
    try:
        new = load_config()               # a bad persisted config must not kill
    except SystemExit as e:               # the running server — keep the last good
        raise HTTPException(400, f"config not applied: {e}")
    _cfg = new
    _engines.clear()          # engines rebuild lazily against the new config


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _quick_actions_for(store: MemoryStore) -> list[str]:
    """ST-30: the global quick actions (config) followed by this save's own, deduped."""
    merged = _clean_quick_actions(_cfg.raw.get("quick_actions"))
    for a in _clean_quick_actions(store.world_state().get("quick_actions")):
        if a not in merged:
            merged.append(a)
    return merged


def _save_payload(slug: str) -> dict:
    eng = _engine(slug)
    store = eng.store
    turns = store.turns()
    return {
        "slug": slug,
        "title": store.title,
        "mode": store.mode(),
        "rpg": store.rpg_enabled(),
        "turns": turns,
        "sheet": _sheet_lines(eng),
        "companions": eng.companions(),
        "clock": store.clock_str(),
        "quick_actions": _quick_actions_for(store),
        # which version of the last reply is showing (a retry keeps the text it replaced as a variant)
        "swipes": _swipe_state(eng),
    }


def _swipe_state(eng) -> dict | None:
    eng.restore_swipes()                  # versions kept on disk from before a restart or a settings save, while they still fit the story
    sw = getattr(eng, "_swipes", None)
    return {"count": len(sw["variants"]), "idx": sw["idx"]} if sw else None


def _sheet_lines(eng: Engine) -> list[str]:
    store = eng.store
    if not store.rpg_enabled():
        return []
    try:
        rpg_mod = features.module("rpg")
        if rpg_mod is None:
            return []
        text = rpg_mod.render_sheet_lines(store.rpg_state(),
                                          store.world_state())
        return text.splitlines() if isinstance(text, str) else list(text)
    except Exception:  # noqa: BLE001 — the sheet must never kill a request
        return []


def _stream_generation(slug: str, run):
    """Shared SSE pump: `run(eng, notes)` returns the prose iterator. Stage
    notes are flushed between chunks so the UI shows pipeline progress live."""
    eng = _engine(slug)

    def gen():
        if not _gen_lock.acquire(blocking=False):
            waiting = _held_by_memory()
            if waiting:
                yield _sse({"t": "stage", "text": "Finishing the memory summary"})
            if not (waiting and _wait_for_fold_write()):
                yield _sse({"t": "error", "code": "busy",
                            "text": _MODEL_ERROR_TEXT["busy"]})
                return
        _turn_active.set()
        _cancel.clear()
        it = None
        try:
            notes: list[str] = []
            it = run(eng, notes)
            for piece in it:
                if _cancel.is_set():
                    # Stop pressed: bail before folding. The finally closes `it`,
                    # which runs turn()'s cleanup so no orphan turn is left.
                    yield _sse({"t": "error", "code": "aborted",
                                "text": "Stopped."})
                    return
                while notes:
                    yield _sse({"t": "stage", "text": notes.pop(0)})
                if piece:
                    yield _sse({"t": "chunk", "text": piece})
            while notes:
                yield _sse({"t": "stage", "text": notes.pop(0)})
            # The fold runs AFTER the prose has streamed and is the most
            # expensive call the engine makes, so doing it inline and silently
            # left the reader looking at finished text beside a dead UI —
            # reported as "turns get stuck after the text has generated".
            #
            # Run it on a worker and pump its stage notes out as they appear.
            # The turn lock is still held for the whole thing (a fold must not
            # race the next turn), so this changes what the reader SEES, not
            # when the request completes. With background folds (D-077) the reply
            # is handed over first, and the fold runs after it, beside the next turn.
            if eng.background_folds:
                events = eng.turn_events()
                if _start_background_fold(eng):
                    events.append("memory: writing a summary in the background")
            else:
                fold_out: dict = {}

                def _fold():
                    try:
                        fold_out["events"] = eng.maybe_fold(notes.append)
                    except Exception as exc:      # noqa: BLE001 — surfaced below
                        fold_out["error"] = exc

                worker = threading.Thread(target=_fold, daemon=True)
                worker.start()
                while worker.is_alive() or notes:
                    while notes:
                        yield _sse({"t": "stage", "text": notes.pop(0)})
                    if worker.is_alive():
                        worker.join(timeout=0.25)
                if "error" in fold_out:
                    raise fold_out["error"]
                events = fold_out.get("events", [])
            # ST-31: hand back the final STORED narrator text so the client can
            # settle the streamed (raw) turn onto the regex-cleaned version.
            tail = eng.store.turns()
            final = tail[-1]["text"] if tail and tail[-1]["role"] == "narrator" else None
            yield _sse({"t": "done", "events": events,
                        "sheet": _sheet_lines(eng),
                        "clock": eng.store.clock_str(),
                        "turns": len(eng.store.turns()),
                        "text": final})
        except Exception as e:  # noqa: BLE001 — surface, never hang the stream
            # Classified + plain-language: the raw exception can leak absolute
            # paths, and 'Connection error.' is meaningless to a new user. An
            # exception that brings its own reader-facing wording (RetryRestored)
            # keeps it.
            yield _sse({"t": "error", "code": getattr(e, "code", None) or _model_error_kind(e),
                        "text": getattr(e, "user_text", None) or _model_error_text(e)})
        finally:
            # Deterministically run the inner generator's cleanup (drop an orphan
            # player turn) rather than waiting for GC, then always free the lock.
            if it is not None:
                it.close()
            _turn_active.clear()
            _gen_lock.release()
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ---------- Tier 4 play aids: quick actions (ST-30) + regex rules (ST-31) ----------
# The bounds live in coderain.aids so the desktop UI applies exactly the same
# ones. Re-exported under the old private names: srv/settings.py and srv/world.py
# import them from here.
_clean_quick_actions = clean_quick_actions
_clean_regex_rules = clean_regex_rules

# ---------- exports ----------
_EXPORT_DIR = Path(tempfile.gettempdir()) / "coderain-exports"
