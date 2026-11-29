"""A second read about the one character the player's action names (D-091, the second idea of D-034).

What was missing. The reader is asked about every character at once, and a small model's answer often skips some of what a
reply says. When the player's action names one character, the reply is usually about them, so asking about them alone is
the cheap way to try for more.

 1) which actions name one character: a name, an alias, or a name word only they have; the player does not count; two do
    not; a shared word does not
 2) the focused request names only them, keeps the system prompt, and says to skip everyone else
 3) what only the focused read found is added once, only about that character, and checked like the rest
 4) a failed focused read costs nothing but its additions; a failed full read is not followed by another call
 5) the shadow reads twice only with `canon: {focus: true}` and an action naming one character; off by default
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-focus-"))
os.environ["CODERAIN_HOME"] = str(WORK / "home")

from canon.pipeline import named_one, process_turn                            # noqa: E402
from canon.scribe import Scribe, ScribeError, build_prompt                      # noqa: E402
from coderain.canon_shadow import CanonShadow, settings                        # noqa: E402
from coderain.memory import Entry, Library                                    # noqa: E402

lib = Library(WORK / "lib")
_n = [0]
PROSE = "Odile Marsh stepped in, her raven hair damp. Corin Hale's grey eyes narrowed."


class Canon:
    entities = {"odile": {"name": "Odile Marsh", "aliases": ["The Courier"]},
                "corin": {"name": "Corin Hale", "aliases": []},
                "tamsin": {"name": "Tamsin Hale", "aliases": []},
                "you": {"name": "Mira Vane", "aliases": []}}


def claim(entity, slot, op, value, evidence):
    return dict(entity=entity, slot=slot, op=op, value=value, evidence=evidence, confidence="high")


HAIR = claim("Odile Marsh", "identity.hair", "set", "raven", "her raven hair damp")
EYES = claim("Corin Hale", "identity.eyes", "set", "grey", "Corin Hale's grey eyes")


class Model:
    """Answers the full read with `full`, a focused one with `focused` (an exception is raised, a string sent as is)."""
    stays_local = True

    def __init__(self, full, focused=()):
        self.full, self.focused, self.calls = full, focused, []

    def complete(self, system, user, schema_=None):
        self.calls.append((system, user))
        got = self.focused if "Report only the facts about" in user else self.full
        if isinstance(got, Exception):
            raise got
        return got if isinstance(got, str) else json.dumps({"claims": list(got)})


def test_named():
    """1."""
    for text, want in (("I ask Odile what she saw.", "Odile Marsh"), ("I follow the Courier.", "Odile Marsh"),
                       ("I talk to Tamsin.", "Tamsin Hale"), ("I talk to Corin Hale.", "Corin Hale"),
                       ("I talk to Hale.", None), ("I ask Odile and Corin.", None), ("Mira Vane waits.", None),
                       ("I wait by the door.", None), ("I ask Odile about Mira.", "Odile Marsh"),
                       ("I go to the Marshes.", None)):
        got = named_one(Canon, text, "you")
        assert (got and got["name"]) == want, (text, got)
    assert named_one(Canon, "I ask Odile.", "you") == {"name": "Odile Marsh", "aliases": ["The Courier"]}
    print("1. an action names one character by a name, an alias or a word only they have")


def test_prompt():
    """2."""
    roster = [{"name": "Odile Marsh", "aliases": []}]
    system, user = build_prompt(PROSE, roster, only="Odile Marsh")
    plain_system, plain_user = build_prompt(PROSE, roster)
    assert system == plain_system and "Report only the facts about Odile Marsh. Skip every other character." in user
    assert "Report only" not in plain_user
    print("2. the focused request asks about one character and keeps the system prompt")


def store_with_canon():
    from canon import Store
    _n[0] += 1
    cstore = Store(WORK / f"canon{_n[0]}")
    return cstore


def story():
    _n[0] += 1
    store = lib.store(lib.create_story(f"Focus {_n[0]}", "A harbour town."))
    for slug, title in (("odile", "Odile Marsh"), ("corin", "Corin Hale")):
        store.upsert_entry("characters.md", Entry(title=title, slug=slug, body=f"{title} lives here."))
    return store


def read(model, action, focus=True):
    store = story()
    store.append_turn("player", action)
    store.append_turn("narrator", PROSE)
    cfg = settings({"canon": {"shadow": True, "backfill": "all", "focus": focus}})
    sh = CanonShadow(store, cfg, scribe=Scribe(model))
    sh.reconcile()
    kept = Path(store.dir) / "canon" / "rows.jsonl"          # a turn whose full read failed is not recorded: read again
    rows = [json.loads(x) for x in kept.read_text(encoding="utf-8").splitlines()] if kept.exists() else [None]
    sh_view = sh.view(store.turns())
    return sh, rows[-1], json.dumps(sh_view)


def test_merge():
    """3. and 5."""
    model = Model([EYES], [HAIR, dict(EYES), claim("Corin Hale", "state.held", "add", "lamp", "Corin Hale's grey eyes")])
    sh, row, view = read(model, "I ask Odile what she saw.")
    assert len(model.calls) == 2 and "about Odile Marsh" in model.calls[1][1], [c[1][-300:] for c in model.calls]
    assert row["claims"] == 2 and row["focused_added"] == 1 and row["focused"] == "ok", row
    assert "raven" in view and "grey" in view and "lamp" not in view, view[:2000]
    model = Model([HAIR, EYES], [HAIR])
    _sh, row, _view = read(model, "I ask Odile what she saw.")
    assert row["claims"] == 2 and row["focused_added"] == 0, row
    for action, focus in (("I wait by the door.", True), ("I ask Odile and Corin.", True), ("I ask Odile.", False)):
        model = Model([EYES], [HAIR])
        _sh, row, _view = read(model, action, focus)
        assert len(model.calls) == 1 and "focused" not in row, (action, focus, row)
    assert settings({"canon": {"shadow": True}})["focus"] is False
    assert settings({"canon": {"shadow": True, "focus": "yes"}})["focus"] is False
    print("3. only what the focused read adds about its character is kept, checked like the rest")
    print("5. read twice only when switched on and the action names one character; off by default")


def test_failures():
    """4."""
    model = Model([EYES], ScribeError("down"))
    _sh, row, view = read(model, "I ask Odile what she saw.")
    assert row["status"] == "ok" and row["claims"] == 1 and row["focused"] == "error" and "grey" in view, row
    model = Model(ScribeError("down"), [HAIR])
    _sh, row, _view = read(model, "I ask Odile what she saw.")
    assert all("Report only" not in u for _s, u in model.calls), "a dead model was asked twice"
    print("4. a failed focused read costs only its additions, and a dead model is not asked twice")


for fn in (test_named, test_prompt, test_merge, test_failures):
    fn()
print("\nCANON FOCUS TESTS PASSED")
