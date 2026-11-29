"""One character editor for the library and for worlds (D-084).

What broke. There were two editors: the library's (description, traits as text, six stat boxes) and the world's (traits as
chips, wants, motivation, the author's four trait fields, activation). A character taken from one to the other lost or moved
things. Now the world editor edits both, through the library character's piece form, so saving it back must change nothing
that the author did not change.

 1) the library lists each character with its piece form: the description exactly (an empty one stays empty), traits as the
    trait chips, stats, skills, playable, and every other attribute
 2) saving that piece form back, unchanged, leaves the character as it was; a change is saved into the same character
 3) a new character comes in the same way; a blank name is refused, and so is an id that is not there
 4) into a world and back keeps the traits; a piece written the old way, with its traits at the end of the text, still reads
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["CODERAIN_HOME"] = tempfile.mkdtemp(prefix="cr-chareditor-")

import server                                                                  # noqa: E402,F401
from fastapi.testclient import TestClient                                      # noqa: E402
from coderain.memory import Entry                                              # noqa: E402
from coderain.profiles import character_from_entry, entry_from_character       # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)

FULL = {"name": "Ilya Voss", "kind": "npc", "description": "A masked broker.", "traits": "patient, exact",
        "skills": "ciphers (knowledge)", "stats": {"knowledge": 4, "agility": -1}, "aliases": ["The Broker", "Voss"],
        "importance": 5, "extra": {"weight": "critical", "triggers": "broker, mask", "hidden": "true",
                                   "wants": "the ledger", "personality": "careful"}}
BARE = {"name": "Seren", "kind": "playable"}


def listed(name):
    return next(x for x in c.get("/api/characters").json()["characters"] if x["name"] == name)


def same(a, b):
    keys = ("id", "name", "kind", "description", "traits", "skills", "stats", "aliases", "importance", "extra")
    return {k: a[k] for k in keys} == {k: b[k] for k in keys}


def test_list_and_form():
    """1."""
    for char in (FULL, BARE):
        assert c.post("/api/characters", json=char).status_code == 200
    got = listed("Ilya Voss")["entry"]
    assert got["title"] == "Ilya Voss" and got["body"] == "A masked broker." and got["aliases"] == ["The Broker", "Voss"]
    a = got["attrs"]
    assert a["traits"] == "patient, exact" and a["skills"] == "ciphers (knowledge)" and "knowledge 4" in a["stats"]
    assert a["weight"] == "critical" and a["wants"] == "the ledger" and "playable" not in a, a
    bare = listed("Seren")["entry"]
    assert bare["body"] == "" and bare["attrs"]["playable"] == "true" and "traits" not in bare["attrs"], bare
    print("1. each character is listed with its piece form, an empty description left empty")


def test_save_back():
    """2."""
    for name in ("Ilya Voss", "Seren"):
        was = listed(name)
        r = c.post("/api/characters/from-entry", json={"id": was["id"], "entry": was["entry"]})
        assert r.status_code == 200, r.text
        now = listed(name)
        assert same(was, now), (was, now)
    assert len(c.get("/api/characters").json()["characters"]) == 2, "saving made a second character"
    was = listed("Ilya Voss")
    entry = dict(was["entry"], body="A broker who stopped wearing the mask.",
                 attrs=dict(was["entry"]["attrs"], playable="true", motivation="a debt"))
    assert c.post("/api/characters/from-entry", json={"id": was["id"], "entry": entry}).status_code == 200
    now = listed("Ilya Voss")
    assert now["id"] == was["id"] and now["description"] == "A broker who stopped wearing the mask."
    assert now["kind"] == "playable" and now["extra"]["motivation"] == "a debt" and now["traits"] == "patient, exact"
    print("2. saved back unchanged it is as it was; a change lands in the same character")


def test_new_and_refusals():
    """3."""
    entry = {"title": "Odile Marsh", "importance": 4, "aliases": [], "body": "", "attrs": {"playable": "true"}}
    r = c.post("/api/characters/from-entry", json={"entry": entry})
    assert r.status_code == 200 and listed("Odile Marsh")["kind"] == "playable", r.text
    r = c.post("/api/characters/from-entry", json={"entry": dict(entry, title="   ")})
    assert r.status_code == 400 and "name" in r.text, r.text
    r = c.post("/api/characters/from-entry", json={"id": "nobody", "entry": entry})
    assert r.status_code == 404, r.text
    assert len(c.get("/api/characters").json()["characters"]) == 3
    print("3. a new character saves the same way; a blank name and a missing id are refused")


def test_world_and_back():
    """4."""
    e = entry_from_character(dict(FULL, id="x"))
    assert e.attrs["traits"] == "patient, exact" and "Traits:" not in e.body, (e.attrs, e.body)
    back = character_from_entry(e)
    assert back["traits"] == "patient, exact" and back["description"] == "A masked broker.", back
    old = Entry(title="Brann", slug="brann", body="Moves relics.\n\nTraits: greedy, careful", attrs={"traits": "careful"})
    got = character_from_entry(old)
    assert got["traits"] == "careful, greedy" and got["description"] == "Moves relics.", got
    assert entry_from_character(dict(BARE)).body == "Seren.", "a world copy still gets a line of text"
    print("4. traits survive world and back, and pieces written the old way still read")


for fn in (test_list_and_form, test_save_back, test_new_and_refusals, test_world_and_back):
    fn()
print("\nCHARACTER EDITOR TESTS PASSED")
