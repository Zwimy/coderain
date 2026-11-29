"""The scorer for looks a story establishes itself (D-093): `python -m soak looks`.

What was missing. D-034 and D-036 judged the canon reader against "the first colour the story gives each character's hair or
eyes", with a scorer kept outside the repo; it once counted a creature's glowing eyes as a character's (D-039), and nobody
could re-run or check it.

 1) a colour counts only when it is clearly one character's: their possessive, "... of Name", or her/his/their after the one
    name in the sentence
 2) not counted: a thing's "its", a comparison, speech, two names, no name, a name two characters share
 3) the first statement is the truth; later ones agree (the same colour under another word) or differ
 4) against a ledger: held and agreeing, held and differing, or not held
 5) the command works on a copy, writes its report where asked, and leaves the save as it was
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-looks-"))
os.environ["CODERAIN_HOME"] = str(WORK / "home")

from canon.scribe import Scribe                                               # noqa: E402
from coderain.canon_shadow import CanonShadow, settings                       # noqa: E402
from coderain.memory import Entry, Library                                   # noqa: E402
from soak.home import fingerprint                                            # noqa: E402
from soak.looks import analyse, compare, sentence_looks, _names               # noqa: E402

PEOPLE = [Entry(title="Odile Marsh", slug="odile-marsh", aliases=["The Courier"], body="x"),
          Entry(title="Corin Hale", slug="corin-hale", body="x"), Entry(title="Tamsin Hale", slug="tamsin-hale", body="x")]


def looks(sentence):
    return sentence_looks(sentence, _names(PEOPLE))


def test_attributed():
    """1."""
    for text, want in (
            ("Odile's raven hair caught the lamp.", [("odile-marsh", "hair", "raven")]),
            ("Odile Marsh shook out her cropped grey hair.", [("odile-marsh", "hair", "grey")]),
            ("Corin Hale narrowed his pale storm-grey eyes.", [("corin-hale", "eyes", "grey")]),
            ("The green eyes of Corin Hale did not move.", [("corin-hale", "eyes", "green")]),
            ("Corin stood still, his eyes a hard blue.", [("corin-hale", "eyes", "blue")]),
            ("Odile waited; her hair was as black as pitch.", [("odile-marsh", "hair", "black")]),
            ("The Courier's eyes were brown.", [("odile-marsh", "eyes", "brown")])):
        assert looks(text) == want, (text, looks(text))
    print("1. a colour that is clearly one character's is read")


def test_not_attributed():
    """2."""
    for text in ("Corin watched the beast, its silver eyes fixed on him.",
                 "Odile's eyes glittered like green glass.",
                 "Odile's eyes were like green glass.",
                 "Her eyes were grey when Odile looked.",
                 "Corin saw the creature's glowing silver eyes close.",
                 "Odile saw that Corin's friend had her red hair." if False else "A stranger shook out her red hair.",
                 "Odile and Corin stood; her grey eyes narrowed.",
                 "Her black hair was wet.",
                 "Hale pushed back his brown hair.",
                 "The creature's glowing silver eyes closed.",
                 "Odile's eyes narrowed."):
        got = [x for x in looks(text) if x[0]]
        assert got == [], (text, got)
    turns = [{"role": "narrator", "text": 'A voice says, "Odile, your raven hair!" Odile waits.'},
             {"role": "player", "text": "Odile's raven hair is lovely."}]
    assert analyse(turns, PEOPLE) == {"looks": {}, "unattributed": 0}, analyse(turns, PEOPLE)
    two = analyse([{"role": "narrator", "text": "Her black hair was wet."}], PEOPLE)
    assert two == {"looks": {}, "unattributed": 1}, two
    print("2. a thing's eyes, comparisons, speech, two names, no name and shared names are never given to anyone")


def test_first_and_later():
    """3."""
    turns = [{"role": "narrator", "text": "Odile's raven hair caught the lamp. Rain."},
             {"role": "narrator", "text": "Odile Marsh shook out her black hair."},
             {"role": "narrator", "text": "Odile's golden hair shone."}]
    got = analyse(turns, PEOPLE)["looks"]["odile-marsh"]["hair"]
    assert (got["colour"], got["norm"], got["turn"], got["later_agree"]) == ("raven", "black", 1, 1), got
    assert got["later_differ"] == [{"turn": 3, "colour": "golden"}] and got["sentence"] == "Odile's raven hair caught the lamp."
    print("3. the first statement is the truth; the same colour in another word agrees")


class Ledger:
    entities = {"odile": {"name": "Odile Marsh", "aliases": []}, "corin": {"name": "Corin Hale", "aliases": []}}

    def __init__(self, values):
        self.values = values

    def current(self, entity, slot):
        return self.values.get((entity, slot))


def test_compare():
    """4."""
    turns = [{"role": "narrator", "text": "Odile's raven hair caught the lamp. Odile's green eyes held."},
             {"role": "narrator", "text": "Corin narrowed his blue eyes."}]
    result = analyse(turns, PEOPLE)
    report = compare(result, PEOPLE, Ledger({("odile", "identity.hair"): "jet black, cropped",
                                             ("odile", "identity.eyes"): "brown"}))
    t = report["totals"]
    assert (t["established"], t["held"], t["agree"], t["differ"]) == (3, 2, 1, 1), t
    assert report["looks"]["corin-hale"]["eyes"]["verdict"] == "not held" and report["looks"]["odile-marsh"]["eyes"][
        "verdict"] == "differs"
    none = compare(analyse(turns, PEOPLE), PEOPLE, None)
    assert none["totals"]["held"] == 0 and none["ledger"] is False
    print("4. held and agreeing, held and differing, or not held")


class Reader:
    stays_local = True

    def complete(self, system, user, schema_=None):
        if "raven hair" in user:
            return json.dumps({"claims": [dict(entity="Odile Marsh", slot="identity.hair", op="set", value="raven",
                                               evidence="her raven hair damp", confidence="high")]})
        return json.dumps({"claims": []})


def test_command():
    """5."""
    lib = Library(WORK / "lib")
    store = lib.store(lib.create_story("Looks", "A harbour."))
    for e in PEOPLE:
        store.upsert_entry("characters.md", e)
    for role, text in (("player", "I wait."), ("narrator", "Odile Marsh stepped in, her raven hair damp.")):
        store.append_turn(role, text)
    sh = CanonShadow(store, settings({"canon": {"shadow": True, "backfill": "all"}}), scribe=Scribe(Reader()))
    sh.reconcile()
    before = fingerprint(store.dir)
    out = WORK / "out"
    env = {k: v for k, v in os.environ.items() if k != "CODERAIN_HOME"}
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run([sys.executable, "-m", "soak", "looks", str(store.dir), "--out", str(out)], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]
    assert "looks the story establishes: 1" in r.stdout and "[agrees]" in r.stdout, r.stdout
    got = json.loads((out / "looks.json").read_text(encoding="utf-8"))
    assert got["totals"]["agree"] == 1 and got["looks"]["odile-marsh"]["hair"]["ledger"] == "raven", got
    assert fingerprint(store.dir) == before, "the command changed the save"
    r = subprocess.run([sys.executable, "-m", "soak", "looks", str(WORK / "nowhere")], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 3 and "refused" in r.stderr, (r.returncode, r.stderr[-300:])
    print("5. the command reads a copy, writes its report and leaves the save as it was")


for fn in (test_attributed, test_not_attributed, test_first_and_later, test_compare, test_command):
    fn()
print("\nLOOKS SCORER TESTS PASSED")
