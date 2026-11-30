"""The memory measure (D-094): `python -m soak memories`.

What was missing. Whether the memories a fold keeps are right, and whether asking for them costs the rest of the summary,
could only be guessed.

 1) the invented scenes are well formed: six turns, and each event's patterns match its own wording
 2) the summary's coverage counts the summary and rewritten entries, never the memories asked for
 3) one fold through the real engine: on asks for memories and keeps them tagged; off asks for none
 4) scoring needs a label for every kept memory, and counts precision, what went wrong, and the events captured
 5) the command, with no model: both conditions for every scene, predictions saved first, a report and a judging sheet
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-soakmem-"))
os.environ["CODERAIN_HOME"] = str(WORK / "home")

from coderain.memory import Library                                            # noqa: E402
from soak.check import _config                                                 # noqa: E402
from soak.check import ModelFailed                                           # noqa: E402
from soak.memories import SCENES, StubFolder, covered, durable_text, fold_once, memory_keys, score   # noqa: E402
from soak.memory_scenes import HOLDOUT                                        # noqa: E402


def test_scenes():
    """1."""
    both = [*SCENES, *HOLDOUT]
    assert len({s["id"] for s in both}) == len(both) and len(SCENES) >= 10 and len(HOLDOUT) == 6
    assert sum(len(s["events"]) for s in HOLDOUT) == 11 and all(s["traps"] for s in HOLDOUT)
    for s in both:
        assert [r for r, _t in s["turns"]] == ["player", "narrator"] * 3, s["id"]
        slugs = {c["slug"] for c in s["cast"]}
        for e in s["events"]:
            assert set(e["people"]) <= slugs, (s["id"], e["people"])
            assert covered(e, e["says"]), (e["id"], "its own patterns miss its own wording")
    assert sum(len(s["events"]) for s in SCENES) == 17 and any(not s["events"] for s in SCENES)
    bind = next(e for s in SCENES for e in s["events"] if e["id"] == "quay-bind")
    assert not covered(bind, "Ottoline stood by."), "one pattern of two counted as the event"
    print("1. the scenes are six turns each, and every event's patterns match its own wording")


def test_durable_text():
    """2."""
    obj = {"scene_summary": "A.", "timeline": "B.", "facts": ["C."], "state_changes": ["D."],
           "promotions": [{"detail": "E.", "status": "F.", "relationships": [{"with": "x", "note": "G."}]}],
           "new_threads": [{"title": "H.", "detail": "I."}], "memories": [{"what": "Maribel slapped Hollis."}]}
    got = durable_text(obj)
    assert all(f"{ch}." in got for ch in "ABCDEFGHI") and "slapped" not in got, got
    assert durable_text(None) == "" and not covered({"keys": ["x"]}, "")
    print("2. coverage reads the summary and rewritten entries, never the memories")


def stub_for(scene):
    s = StubFolder()
    s.scene = scene
    return s


def test_fold():
    """3."""
    home = WORK / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(_config("stub", "http://localhost:9", False, "ollama"), encoding="utf-8")
    lib = Library(home)
    scene = next(s for s in SCENES if s["id"] == "slap")
    on = fold_once(lib, scene, "on", 1, 1, stub_for(scene))
    assert on["readable"] and sum(len(v) for v in on["kept"].values()) == 2, on["kept"]
    assert all(line.startswith("[T1-6] ") for v in on["kept"].values() for line in v), on["kept"]
    assert all(on["covered"].values()) and len(on["covered"]) == 2
    off = fold_once(lib, scene, "off", 1, 2, stub_for(scene))
    assert off["kept"] == {} and '"memories"' not in json.dumps(off["obj"]), off
    class Down(StubFolder):
        def stream(self, messages, **k):
            raise ConnectionError("gone")
            yield ""

    try:
        fold_once(lib, scene, "on", 1, 3, Down())
        raise AssertionError("a failed model call was recorded as a summary")
    except ModelFailed:
        pass
    print("3. on, the fold asks for memories and keeps them with their turns; off, it asks for none; a failed call stops it")


def test_score():
    """4."""
    rows = [{"scene": "slap", "rep": 1, "condition": "on", "kept": {"hollis-wren": ["m one", "m two"], "maribel-voss": ["m three"]},
             "health": []},
            {"scene": "slap", "rep": 2, "condition": "on", "kept": {}, "health": []},
            {"scene": "slap", "rep": 1, "condition": "off", "kept": {}, "health": []}]
    keys = [k for k, *_ in memory_keys(rows)]
    assert keys == ["slap/1/hollis-wren/0", "slap/1/hollis-wren/1", "slap/1/maribel-voss/0"], keys
    judged = {keys[0]: {"label": "right", "events": ["slap-slap"]}, keys[1]: {"label": "wrong_direction", "events": ["slap-out"]},
              keys[2]: {"label": "right", "events": ["slap-slap"]}}
    got = score(rows, judged)
    assert (got["kept"], got["right"], got["wrong_direction"], got["precision"]) == (3, 2, 1, 0.667), got
    assert (got["captured"], got["possible"], got["recall"]) == (1, 4, 0.25), got
    assert got["per_event"] == {"slap-slap": 1, "slap-out": 0}, got
    for broken in ({k: v for k, v in judged.items() if k != keys[1]}, {**judged, keys[1]: {"label": "sort of"}}):
        try:
            score(rows, broken)
            raise AssertionError("scored with a missing or unknown label")
        except ValueError:
            pass
    print("4. every kept memory needs a label; precision, errors and captured events are counted")


def test_command():
    """5."""
    out = WORK / "run"
    predictions = WORK / "predictions.md"
    predictions.write_text("P1: everything is right.\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "CODERAIN_HOME"}
    env["PYTHONIOENCODING"] = "utf-8"
    run = [sys.executable, "-m", "soak", "memories"]
    r = subprocess.run([*run, "--stub", "--repeats", "1", "--out", str(out), "--predictions", str(predictions)], cwd=ROOT,
                       env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-1500:]
    rows = [json.loads(x) for x in (out / "rows.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 * len(SCENES) and {(x["scene"], x["condition"]) for x in rows} == \
        {(s["id"], c) for s in SCENES for c in ("on", "off")}
    said = (out / "prediction.md").read_text(encoding="utf-8")
    assert said.startswith("Written ") and "before the first reply" in said and "P1: everything is right." in said
    assert "| Scene events the summary still carries | 17 of 17 | 17 of 17 |" in (out / "report.md").read_text(encoding="utf-8")
    sheet = (out / "judge.md").read_text(encoding="utf-8")
    assert sheet.count("may be:") == 17 and "- trap: " in sheet, sheet[:600]
    (out / "judgments.json").write_text(json.dumps({k: {"label": "minor"} for k, *_ in memory_keys(rows)}), encoding="utf-8")
    r = subprocess.run([*run, "--score", str(out)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and '"precision": 1.0' in r.stdout and '"captured": 0' in r.stdout, r.stdout + r.stderr[-500:]
    held = WORK / "held"
    r = subprocess.run([*run, "--stub", "--repeats", "1", "--scenes", "holdout", "--on-only", "--out", str(held)], cwd=ROOT,
                       env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-1500:]
    rows = [json.loads(x) for x in (held / "rows.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["scene"], x["condition"]) for x in rows] == [(s["id"], "on") for s in HOLDOUT], rows[:3]
    assert "6 holdout scenes, each with memories on." in (held / "report.md").read_text(encoding="utf-8")
    (held / "judgments.json").write_text(json.dumps({k: {"label": "unknowable"} for k, *_ in memory_keys(rows)}),
                                         encoding="utf-8")
    r = subprocess.run([*run, "--score", str(held)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and '"precision": 0.0' in r.stdout, r.stdout + r.stderr[-500:]
    r = subprocess.run(run, cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 3 and "give --model" in r.stdout, (r.returncode, r.stdout[-300:])
    print("5. the command folds every scene both ways, saves predictions first, and scores a judged run")


for fn in (test_scenes, test_durable_text, test_fold, test_score, test_command):
    fn()
print("\nMEMORY MEASURE TESTS PASSED")
