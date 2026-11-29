"""A save's OWN copy of the world files, editable mid-play.

They diverge from the scenario as the story evolves. The engine reads the
Markdown fresh each turn, so an edit here goes live immediately."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi.responses import FileResponse
from coderain import charmemory
from coderain import fate
from coderain import voices
from coderain.memory import REPLY_LENGTHS
from coderain.generator import _split_premise_body
from coderain.generator import _write_premise_md
from coderain.profiles import entry_from_character

from .core import _clean_quick_actions
from .core import _clean_regex_rules
from .core import _exclusive
from .core import characters
from .core import lib
from .core import pieces_lib
from .pieces import _declare_type_in
from .pieces import _delete_type_in
from .pieces import _entry_dict
from .pieces import _entry_from_dict
from .pieces import _kind_to_rel
from .pieces import _piece_files
from .pieces import _refuse_clash
from .pieces import _save_store

router = APIRouter()


@router.get("/api/saves/{slug}/world/full")
def save_world_full(slug: str):
    store = _save_store(slug)
    meta = lib.saves.meta(slug)
    world = "\n".join(ln for ln in store.read("world-bible.md").splitlines()
                      if not ln.startswith("# ")).strip()
    files = _piece_files(store)
    return {
        "slug": slug,
        # Lines the story gave each character (D-090), shown in the editor so a good one can be made theirs.
        "voices": voices.picked(store.turns(), store.entries("characters.md")),
        # What each character remembers (D-087), as the editor shows it: one line per memory.
        "memories": {who: [m.line() for m in sheet.memories] for who, sheet in charmemory.load(store).items()},
        "title": meta.get("title", slug),
        "description": "",
        "premise": _split_premise_body(store.read("premise.md")),
        "introduction": store.opening_override(),
        "world": world,
        "pieces": {rel: [_entry_dict(e) for e in store.entries(rel)]
                   for rel in files},
    }


@router.get("/api/saves/{slug}/authors-note")
def get_authors_note(slug: str):
    store = _save_store(slug)
    an = store.world_state().get("authors_note")
    an = an if isinstance(an, dict) else {}
    depth = an.get("depth") if an.get("depth") in ("system", "tail") else "system"
    try:
        every = max(1, int(an.get("every", 1)))
    except (TypeError, ValueError):
        every = 1
    return {"content": store.custom_instructions(), "depth": depth, "every": every}


@router.put("/api/saves/{slug}/authors-note")
def put_authors_note(slug: str, body: dict):
    """ST-21: the per-save author's note — content + placement (depth/frequency)."""
    store = _save_store(slug)
    content = str(body.get("content", "") or "")
    depth = body.get("depth") if body.get("depth") in ("system", "tail") else "system"
    try:
        every = max(1, int(body.get("every", 1)))
    except (TypeError, ValueError):
        every = 1
    with _exclusive():                           # don't race a live turn's state write
        # Header-preserving write lives on the store so the desktop UI writes the
        # note identically; see MemoryStore.set_custom_instructions.
        store.set_custom_instructions(content)
        state = store.world_state()
        state["authors_note"] = {"depth": depth, "every": every}
        store.set_world_state(state)
    return {"ok": True}


@router.get("/api/saves/{slug}/aids")
def get_aids(slug: str):
    store = _save_store(slug)
    ws = store.world_state()
    return {"quick_actions": _clean_quick_actions(ws.get("quick_actions")),
            "regex_rules": _clean_regex_rules(ws.get("regex_rules")),
            "reply_length": store.reply_length()}


@router.put("/api/saves/{slug}/aids")
def put_aids(slug: str, body: dict):
    """ST-30 per-save quick actions + ST-31 persistent output regex rules, and the story's own reply length (D-086: ""
    follows the app's setting; a save without the key leaves it as it was)."""
    store = _save_store(slug)
    qa = _clean_quick_actions(body.get("quick_actions"))
    rules = _clean_regex_rules(body.get("regex_rules"))
    length = body.get("reply_length")
    if length is not None and length not in ("", *REPLY_LENGTHS):
        raise HTTPException(400, f"reply length must be one of {', '.join(REPLY_LENGTHS)}, or empty")
    with _exclusive():                           # don't race a live turn's state write
        state = store.world_state()
        state["quick_actions"] = qa
        state["regex_rules"] = rules
        if length is not None:
            if length:
                state["response_length"] = length
            else:
                state.pop("response_length", None)
        store.set_world_state(state)
    return {"ok": True}


@router.get("/api/saves/{slug}/fate")
def get_fate(slug: str):
    """Fate (D-045): the save's setting, and why it cannot run here when it cannot."""
    store = _save_store(slug)
    return {**fate.settings(store),
            "blocked": "RPG checks already roll the dice in this story" if store.rpg_enabled() else ""}


@router.put("/api/saves/{slug}/fate")
def put_fate(slug: str, body: dict):
    """Set fate to off, preview or on, and whether to show the die. Read fresh each turn, so no engine rebuild."""
    store = _save_store(slug)
    mode = body.get("mode")
    show = body.get("show_die")
    if mode is not None and str(mode).strip().lower() not in fate.MODES:
        raise HTTPException(400, f"mode must be one of {', '.join(fate.MODES)}")
    if show is not None and not isinstance(show, bool):
        raise HTTPException(400, "show_die must be true or false")
    with _exclusive():                           # don't race a live turn
        return fate.set_settings(store, mode, show)


MEMORY_LINES = 200          # more than a character keeps (charmemory.PER_CHARACTER), so the editor never loses a hand-written line


def _memory_lines(value, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MEMORY_LINES or not all(isinstance(x, str) and len(x) <= 600 for x in value):
        raise HTTPException(400, f"{name} must be a list of up to {MEMORY_LINES} lines of up to 600 characters")
    return value


@router.put("/api/saves/{slug}/world/main")
def save_world_main(slug: str, body: dict):
    store = _save_store(slug)
    premise = str(body.get("premise", "")).strip()
    world = str(body.get("world", "")).strip()
    title = str(body.get("title", "")).strip()
    with _exclusive():                           # don't race a live turn's state write
        # Preserve the opening unless the caller sends one: a live save's intro is
        # already in the transcript, and the builder hides that field for saves.
        intro = str(body.get("introduction", store.opening_override())).strip()
        _write_premise_md(store, premise, intro)
        store.write("world-bible.md", "# World bible\n\n"
                    + (world + "\n" if world else ""))
        if title:
            lib.saves.rename(slug, title)
    return {"ok": True}


@router.put("/api/saves/{slug}/world/pieces/{rel}")
def save_world_piece_put(slug: str, rel: str, body: dict):
    store = _save_store(slug)
    if rel not in _piece_files(store):
        raise HTTPException(400, f"not a lore file of this save: {rel}")
    entry = _entry_from_dict(body.get("entry") or {})
    old = str(body.get("old_slug", "")).strip()
    memories = _memory_lines(body.get("memories"), "memories")
    seen = _memory_lines(body.get("memories_seen"), "memories_seen")
    with _exclusive():                           # don't race a live turn's state write
        _refuse_clash(store, rel, entry, old)
        store.upsert_entry(rel, entry)
        if old and old != entry.slug:
            store.remove_entry(rel, old)
        if rel == "characters.md":
            if old and old != entry.slug:
                charmemory.move(store, old, entry.slug, entry.title)
            if memories is not None:             # sent only when the editor's list changed
                charmemory.replace(store, entry.slug, entry.title, memories, seen=seen)
    return {"ok": True, "slug": entry.slug}


@router.delete("/api/saves/{slug}/world/pieces/{rel}/{pslug}")
def save_world_piece_delete(slug: str, rel: str, pslug: str):
    store = _save_store(slug)
    if rel not in _piece_files(store):
        raise HTTPException(400, f"not a lore file of this save: {rel}")
    with _exclusive():                           # don't race a live turn's state write
        if not store.remove_entry(rel, pslug):
            raise HTTPException(404, f"no such piece: {pslug}")
        if rel == "characters.md":
            charmemory.remove(store, pslug)
    return {"ok": True}


@router.post("/api/saves/{slug}/world/types")
def save_world_add_type(slug: str, body: dict):
    _save_store(slug)                          # 404 guard
    with _exclusive():                           # meta.json write vs. a live turn
        return {"file": _declare_type_in(lib.saves.dir(slug), "meta.json",
                                         str(body.get("name", "")))}


@router.delete("/api/saves/{slug}/world/types/{fname}")
def save_world_delete_type(slug: str, fname: str):
    _save_store(slug)
    with _exclusive():                           # meta.json write vs. a live turn
        return _delete_type_in(lib.saves.dir(slug), "meta.json", fname)


@router.get("/api/saves/{slug}/world/pieces/{rel}/export")
def save_world_section_export(slug: str, rel: str):
    store = _save_store(slug)
    if rel not in _piece_files(store):
        raise HTTPException(400, f"not a lore file of this save: {rel}")
    path = lib.saves.dir(slug) / rel
    if not path.exists():
        raise HTTPException(404, f"{rel} has no content yet")
    return FileResponse(path, filename=f"{slug}-{rel}",
                        media_type="text/markdown")


@router.post("/api/saves/{slug}/world/from-library")
def save_world_insert_character(slug: str, body: dict):
    char = characters.get(str(body.get("id", "")).strip())
    if char is None:
        raise HTTPException(404, "no such character")
    store = _save_store(slug)
    entry = entry_from_character(char)
    with _exclusive():                           # don't race a live turn's state write
        _refuse_clash(store, "characters.md", entry)
        store.upsert_entry("characters.md", entry)
    return {"ok": True, "slug": entry.slug}


@router.post("/api/saves/{slug}/world/from-piece-library")
def save_world_insert_piece(slug: str, body: dict):
    rec = pieces_lib.get(str(body.get("id", "")).strip())
    if rec is None:
        raise HTTPException(404, "no such library piece")
    entry = pieces_lib.entry(rec["id"])
    rel = _kind_to_rel(rec.get("type", ""))
    store = _save_store(slug)
    with _exclusive():                           # don't race a live turn's state write
        if rel not in _piece_files(store):
            _declare_type_in(lib.saves.dir(slug), "meta.json", rel.removesuffix(".md"))
            store = _save_store(slug)
        _refuse_clash(store, rel, entry)
        store.upsert_entry(rel, entry)
    return {"ok": True, "rel": rel, "slug": entry.slug}
