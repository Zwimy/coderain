"""Keeping each character's voice with lines they said (D-090).

What was missing. A card could describe how someone talks, but after many turns small models drift into one voice for
everybody; the plan's voice anchors are a few lines each character really said, shown beside them.

 1) a line is picked only when its speaker is named right beside it; never through a pronoun, never "you", never a name two
    characters share, never a sentence of its own after the attribution
 2) only narrator turns older than the newest 12, near-copies once, and after six lines at most one swap per 100 turns
 3) the author's own lines are split from the card and take slots first
 4) switched on, the writer gets picked lines for the characters in play; off (the default), none; a companion the same
 5) the story editor saves the author's lines on the card and shows the picked ones; the setting is off by default
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-voices-"))
os.environ["CODERAIN_HOME"] = str(WORK)

import server                                                                      # noqa: E402,F401
from fastapi.testclient import TestClient                                          # noqa: E402
from coderain import voices                                                        # noqa: E402
from coderain.config import load_config                                            # noqa: E402
from coderain.engine import Engine                                                 # noqa: E402
from coderain.memory import Entry, Library, context_with_scene                     # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)
_n = [0]


def card(title, **kw):
    attrs = kw.pop("attrs", {})
    return Entry(title=title, slug=title.lower().replace(" ", "-"), attrs=attrs, body=f"{title} is here.", **kw)


PEOPLE = [card("Hollis Wren"), card("Ottoline Pike", aliases=["Otto"]), card("Corwin Tide"), card("Bram Wren")]


def heard(text):
    return voices.spoken(text, voices._names(PEOPLE))


def test_who_said_it():
    """1."""
    for text, want in (
            ('"Leave that rope alone," Hollis says.', [("hollis-wren", "Leave that rope alone.")]),
            ('"Leave that rope alone!" says Ottoline Pike.', [("ottoline-pike", "Leave that rope alone!")]),
            ('"Who rang the bell?" asked Otto.', [("ottoline-pike", "Who rang the bell?")]),
            ('Hollis says quietly, "I never left the quay."', [("hollis-wren", "I never left the quay.")]),
            ('Corwin tells Hollis, "Go on home now."', [("corwin-tide", "Go on home now.")]),
            ('Ana says nothing. Otto says, “Not this tide.”', [("ottoline-pike", "Not this tide.")]),
            ('"Leave that rope alone," she says.', []),
            ('"Leave that rope alone," you say to Hollis.', []),
            ('Hollis watches the water. "Leave that rope alone."', []),
            ('"Leave that rope alone," Wren says.', []),
            ('Hollis nods. "Leave that rope alone," he says.', []),
            ('"No," Hollis says.', []),
            ('"' + "x" * 201 + ',"  Hollis says.', []),
            ('Hollis says. "The next sentence is not theirs."', []),
            ('"The tide is turning." Hollis says nothing more.', []),
            ('The man who knew Corwin walks on. "Leave that rope alone."', [])):
        assert heard(text) == want, (text, heard(text))
    got = heard('"Wait for the tide," Hollis says. "It is not safe yet."')
    assert got == [("hollis-wren", "Wait for the tide.")], got
    shared = voices._names([card("Sable Quin", aliases=["the Captain"]), card("Odile Marsh", aliases=["the Captain"])])
    got = voices.spoken('"Leave that rope alone," the Captain says.', shared)
    assert got == [], ("an alias two characters share gave the line to one of them", got)
    print("1. only a line whose speaker is named beside it is picked")


def narrator(line, who="Hollis"):
    return {"role": "narrator", "text": f'"{line}," {who} says.'}


def test_picking():
    """2."""
    turns = [narrator(f"Early line number {i} of mine") for i in range(1, 9)] + [{"role": "narrator", "text": "Rain."}] * 20
    got = voices.picked(turns, PEOPLE)["hollis-wren"]
    assert got == [f"Early line number {i} of mine." for i in range(1, 7)], got
    dup = [narrator("The tide waits for nobody here"), narrator("The tide waits for nobody here!")] + [{"role": "narrator", "text": "."}] * 12
    assert voices.picked(dup, PEOPLE)["hollis-wren"] == ["The tide waits for nobody here."]
    mine = [{"role": "player", "text": '"I am the player," Hollis says.'}] + [{"role": "narrator", "text": "."}] * 12
    assert voices.picked(mine, PEOPLE) == {}
    recent = [narrator("Just said this a moment ago")] + [{"role": "narrator", "text": "."}] * 11
    assert voices.picked(recent, PEOPLE) == {}
    long = [narrator(f"Early line number {i} of mine") for i in range(1, 7)]
    long += [{"role": "narrator", "text": "."}] * 80
    long += [narrator("A line too soon to be swapped in")]
    long += [{"role": "narrator", "text": "."}] * 20
    long += [narrator("The first swapped in line here"), narrator("A second one right after that")]
    long += [{"role": "narrator", "text": "."}] * 12
    got = voices.picked(long, PEOPLE)["hollis-wren"]
    assert got == [f"Early line number {i} of mine." for i in range(2, 7)] + ["The first swapped in line here."], got
    print("2. older narrator lines only, copies once, and at most one swap per 100 turns")


def test_author_first():
    """3."""
    e = card("Hollis Wren", attrs={"voice_lines": " One of mine. |  | Another of mine. "})
    assert voices.authored(e) == ["One of mine.", "Another of mine."]
    turns = [narrator(f"Early line number {i} of mine") for i in range(1, 9)] + [{"role": "narrator", "text": "."}] * 12
    text = voices.section(turns, [e], [e])
    assert text.splitlines()[0] == "Hollis Wren has said:" and len(text.splitlines()) == 5, text
    assert '- "Early line number 6 of mine."' in text and "number 1 of" not in text, "the newest picked fill what is left"
    full = card("Hollis Wren", attrs={"voice_lines": " | ".join(f"Mine {i}." for i in range(6))})
    assert voices.section(turns, [full], [full]) == ""
    print("3. the author's lines take slots first")


def story_with_lines():
    _n[0] += 1
    lib = Library(WORK / f"lib{_n[0]}")
    store = lib.store(lib.create_story(f"Voice {_n[0]}", "A ferry town."))
    store.upsert_entry("characters.md", card("Hollis Wren", attrs={"companion": "true"}))
    store.upsert_entry("characters.md", card("Ottoline Pike"))
    for t in [narrator("Leave that rope alone"), narrator("Fetch the lamp from upstairs", "Ottoline")] + \
            [{"role": "narrator", "text": "Rain."}] * 12:
        store.append_turn(t["role"], t["text"])
    return store


class Talker:
    model, gen, msgs = "stub", {}, None

    def stream(self, messages, **k):
        self.msgs = messages
        yield "Aye."


def test_prompt():
    """4."""
    store = story_with_lines()
    for flag in (True, False, "true"):
        cfg = load_config()
        cfg.generation.update({"trinity_brain": False, "think": False})
        cfg.memory["voice_lines"] = flag
        eng = Engine(cfg, store)
        told = context_with_scene(eng._messages([], "I greet Hollis Wren."))
        on = flag is True
        assert (voices.SECTION_TITLE in told) is on, flag
        assert ('- "Leave that rope alone."' in told) is on and "Fetch the lamp" not in told.split(voices.SECTION_TITLE)[-1], told[-900:]
        eng.llm = Talker()
        list(eng.companion_chat("Hollis Wren", "Hello."))
        assert ("HOW YOU TALK" in eng.llm.msgs[0]["content"]) is on, flag
    cfg = load_config()
    assert cfg.memory.get("voice_lines") is None
    assert voices.SECTION_TITLE not in context_with_scene(Engine(cfg, store)._messages([], "I greet Hollis Wren."))
    print("4. on, the characters in play get their lines; off or unset, nobody does")


def test_editor_and_setting():
    """5."""
    slug = c.post("/api/saves", json={"title": "Voice edit", "mode": "simple", "premise": "A harbour."}).json()["slug"]
    base = f"/api/saves/{slug}/world"
    r = c.put(f"{base}/pieces/characters.md", json={"entry": {
        "title": "Hollis Wren", "slug": "hollis-wren", "body": "Keeper.", "attrs": {"voice_lines": "Aye. | Mind the step."}}})
    assert r.status_code == 200, r.text
    store = server.core._engine(slug).store
    for t in [narrator("Leave that rope alone")] + [{"role": "narrator", "text": "Rain."}] * 12:
        store.append_turn(t["role"], t["text"])
    got = c.get(f"{base}/full").json()
    assert got["voices"] == {"hollis-wren": ["Leave that rope alone."]}, got["voices"]
    assert got["pieces"]["characters.md"][0]["attrs"]["voice_lines"] == "Aye. | Mind the step."
    assert "voice_lines: Aye. | Mind the step." in store.read("characters.md")
    assert c.get("/api/settings").json()["memory"]["voice_lines"] is False
    assert c.put("/api/settings", json={"mode": "local", "memory": {"voice_lines": True}}).status_code == 200
    assert c.get("/api/settings").json()["memory"]["voice_lines"] is True
    c.put("/api/settings", json={"mode": "local", "memory": {"voice_lines": False}})
    print("5. the editor keeps the author's lines on the card and shows the picked ones; the switch is off by default")


for fn in (test_who_said_it, test_picking, test_author_first, test_prompt, test_editor_and_setting):
    fn()
print("\nVOICE TESTS PASSED")
