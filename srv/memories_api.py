"""Catching up characters' memories on turns folded before they were collected (D-088).

Runs on its own request and never on its own: each part is one model call, so the owner starts it. It reads and writes the
story under the turn lock and asks the model without it, like a background fold (D-077), so play and editing go on beside
it. It keeps going if the browser stops listening, and a stop takes effect between parts; what was read stays."""
from __future__ import annotations

import copy
import threading

from fastapi import APIRouter, HTTPException

from .core import _engine, _gen_lock, _memory_hold, _model_error_text

router = APIRouter()
LOCK_WAIT_S = 600           # for a turn to finish before a part is read or written
_runs: dict[str, dict] = {}                # slug -> the run's progress, kept after it ends until the next one starts
_runs_lock = threading.Lock()


def _status(slug: str) -> dict:
    eng = _engine(slug)
    parts = eng.summarizer.memory_gaps()
    run = _runs.get(slug)
    return {"enabled": eng.character_memories, "parts": len(parts), "turns": sum(b - a + 1 for a, b in parts),
            "run": {k: v for k, v in run.items() if k != "stop"} if run else None}


def _locked(fn):
    if not _gen_lock.acquire(timeout=LOCK_WAIT_S):
        raise TimeoutError("a reply kept the story busy for ten minutes")
    _memory_hold.set()                  # a request arriving now waits for this moment (core._held_by_memory)
    try:
        return fn()
    finally:
        _memory_hold.clear()
        _gen_lock.release()


def _run(eng, run: dict) -> None:
    try:
        llm = copy.copy(eng.llm)            # its own stage label, so a turn running meanwhile is not billed as this
        while True:
            if run["stop"].is_set():
                run["state"] = "stopped"
                return
            step = _locked(eng.summarizer.catch_up_step)
            if step is None:
                run["state"] = "done"
                return
            run["now"] = f"turns {step['first']} to {step['last']}"
            answer, why = eng.summarizer.ask_memories(step, llm=llm)
            if answer is None:
                # emit_json_ex says "model call failed" when no reply came at all; anything else is a reply it could not read
                what = ("The model could not be reached: check that it is running, or look at Settings."
                        if why.startswith("model call failed") else "The model did not give an answer the app can read.")
                run.update(state="failed", error=f"{what} What was read before is kept; run it again to go on.")
                return
            got = _locked(lambda: eng.summarizer.apply_catch_up(step, answer))
            if got is None:
                run.update(state="failed", error="The story changed while it was being read. Run it again to go on.")
                return
            run["read"] += 1
            run["events"] = (run["events"] + got)[-50:]
    except Exception as e:  # noqa: BLE001 - a background thread must not die silently
        eng.store.log_degraded("memories", f"catch-up failed: {type(e).__name__}: {e}"[:400])
        run.update(state="failed", error=_model_error_text(e))


@router.get("/api/saves/{slug}/memories/catch-up")
def catch_up_status(slug: str):
    return _status(slug)


@router.post("/api/saves/{slug}/memories/catch-up")
def catch_up_start(slug: str):
    eng = _engine(slug)
    if not eng.character_memories:
        raise HTTPException(400, "Characters' memories are switched off in Settings.")
    with _runs_lock:
        if any(r["state"] == "running" for r in _runs.values()):
            raise HTTPException(409, "Memories are already being read. Wait for that to finish, or stop it.")
        run = {"state": "running", "read": 0, "now": "", "events": [], "error": "", "stop": threading.Event()}
        _runs[slug] = run
    threading.Thread(target=_run, args=(eng, run), daemon=True, name="coderain-memories").start()
    return _status(slug)


@router.post("/api/saves/{slug}/memories/catch-up/stop")
def catch_up_stop(slug: str):
    run = _runs.get(slug)
    if run and run["state"] == "running":
        run["stop"].set()
    return _status(slug)
