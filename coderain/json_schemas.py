"""The exact shape each JSON stage asks for, as a JSON schema (D-092).

With `generation.json_mode: "schema"`, a server that supports structured outputs holds the reply to these fields, not only to
valid JSON. They are written for OpenAI's strict form, which most hosted providers follow: every field required, no others
allowed, and an optional one given as "this or null". The reply's nulls are taken out again before the app reads it, so a
stage sees the same thing as from a model that left the field out. A server that refuses a schema is asked for plain JSON
instead (llm.py). Stages whose fields vary by what they say (the Director's proposal, generating a world) keep plain JSON.
"""
from __future__ import annotations

from .charmemory import KINDS as MEMORY_KINDS

STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}


def _obj(**props) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _arr(item: dict) -> dict:
    return {"type": "array", "items": item}


def _opt(kind: dict) -> dict:
    return {"anyOf": [kind, {"type": "null"}]}


def _one_of(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def _named(name: str, schema: dict) -> dict:
    return {"name": name, "schema": schema}


_MEMORY = _obj(who=STR, **{"with": STR}, kind=_one_of(*MEMORY_KINDS), weight=INT, what=STR)

_PROMOTION = _obj(
    kind=_one_of("character", "location", "faction", "item", "canon-event"), slug=STR, title=STR, aliases=_arr(STR),
    importance=INT, status=_opt(STR), when=_opt(STR), cause=_opt(STR), consequence=_opt(STR), wants=_opt(STR),
    motivation=_opt(STR), relationships=_arr(_obj(**{"with": STR}, note=STR)), detail=STR)

_SCENE_FIELDS = dict(
    scene_summary=STR, timeline=STR, time=_opt(_obj(day=_opt(INT), phase=_opt(STR), note=_opt(STR))),
    characters=_arr(STR), locations=_arr(STR), quests=_arr(STR), state_changes=_arr(STR), facts=_arr(STR),
    promotions=_arr(_PROMOTION), new_threads=_arr(_obj(slug=STR, title=STR, importance=INT, detail=STR)),
    resolved_threads=_arr(STR), chapter_goal_met=BOOL)

SCENE = _named("scene_fold", _obj(**_SCENE_FIELDS))
SCENE_MEMORIES = _named("scene_fold_memories", _obj(**_SCENE_FIELDS, memories=_arr(_MEMORY)))
CATCH_UP = _named("memory_catch_up", _obj(memories=_arr(_MEMORY)))
ARC = _named("story_arc", _obj(arc=STR))
CHAPTER = _named("chapter", _obj(title=STR, goal=STR))
FATE = _named("steering_line", _obj(stakes=_one_of("none", "some"), direction=STR))

