"""Changing an established fact (D-089): preview the wording it would replace, make the change, list them, undo one."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from coderain import retcon

from .core import _exclusive
from .pieces import _save_store

router = APIRouter()
SHOWN_MATCHES = 100


def _text(body: dict, key: str) -> str:
    value = body.get(key, "")
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be text")
    return value


@router.get("/api/saves/{slug}/changes")
def changes_list(slug: str):
    return {"changes": retcon.listing(_save_store(slug))}


@router.post("/api/saves/{slug}/changes/preview")
def changes_preview(slug: str, body: dict):
    store = _save_store(slug)
    old, new = _text(body, "old"), _text(body, "new")
    if len(old) > retcon.WORDING_LIMIT or len(new) > retcon.WORDING_LIMIT:
        raise HTTPException(400, f"the wording can be at most {retcon.WORDING_LIMIT} characters")
    found = retcon.find(store, old, " ".join(new.split()))
    return {"count": len(found), "matches": [{"file": h["file"], "before": h["before"], "after": h["after"]}
                                            for h in found[:SHOWN_MATCHES]]}


@router.post("/api/saves/{slug}/changes")
def changes_make(slug: str, body: dict):
    store = _save_store(slug)
    with _exclusive():                           # don't race a live turn or a fold writing the same files
        try:
            made = retcon.apply(store, _text(body, "text"), _text(body, "old"), _text(body, "new"))
        except ValueError as e:
            raise HTTPException(400, str(e))
    return {"made": made, "changes": retcon.listing(store)}


@router.delete("/api/saves/{slug}/changes/{change_id}")
def changes_undo(slug: str, change_id: str):
    store = _save_store(slug)
    with _exclusive():
        try:
            undone = retcon.undo(store, change_id)
        except KeyError:
            raise HTTPException(404, f"no such change: {change_id}")
    return {"undone": undone, "changes": retcon.listing(store)}
