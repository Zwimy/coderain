"""Each story's own reply length (D-086, D-056 item 15).

What was missing. Reply length was one app-wide setting: a story that wanted short replies and one that wanted long ones had to
share it. A story can now set its own in Play aids; unset, it follows the app's.

 1) unset, the app's setting steers the prompt's length line and the reply's token budget
 2) a story's own length wins both ways, in the length line and in the budget, in single-brain and in the quad Writer
 3) the memory-tool path uses it too
 4) the Play aids routes read and save it; a bad value is refused and changes nothing; "" goes back to the app's; a save without
    the key leaves it
 5) a branch keeps it, and a hand-edited bad value is ignored
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["CODERAIN_HOME"] = tempfile.mkdtemp(prefix="cr-storylen-")

import server                                                                  # noqa: E402,F401
from fastapi.testclient import TestClient                                      # noqa: E402
from coderain.config import load_config, prose_tokens                          # noqa: E402
from coderain.engine import Engine                                             # noqa: E402
from coderain.memory import Library                                            # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)
lib = Library(Path(os.environ["CODERAIN_HOME"]) / "lib")
SHORT, LONG = "LENGTH: keep it short", "LENGTH: write a fuller scene"
_n = [0]


class Writer:
    model = "stub"

    def __init__(self):
        self.gen, self.msgs, self.kwargs = {"max_tokens": 2500, "response_length": "medium"}, None, None

    def stream(self, messages, **k):
        self.msgs, self.kwargs = messages, k
        yield "You wait."

    def complete_with_tools(self, messages, tools, dispatch, **k):
        self.msgs, self.kwargs = messages, k
        return "You wait."

    def complete(self, messages, **k):                      # the quad's Director
        return json.dumps({"beat_plan": "Nothing much happens.", "must_stay_consistent": [], "recall_queries": [],
                           "envelope": {"v": 1, "deltas": {}}})


def turn(app_length, story_length, quad=False, tool=False):
    _n[0] += 1
    cfg = load_config()
    cfg.generation.update({"trinity_brain": quad, "use_memory_tool": tool, "think": False, "chapter_outline": False,
                           "response_length": app_length, "max_tokens": 2500})
    cfg.raw.pop("trinity", None)
    store = lib.store(lib.create_story(f"Len {_n[0]}", "A ferry town."))
    if story_length is not None:
        state = store.world_state()
        state["response_length"] = story_length
        store.set_world_state(state)
    eng = Engine(cfg, store)
    writer = Writer()
    writer.gen = cfg.generation
    eng.llm = writer
    list(eng.turn("I wait by the ferry."))
    system = "\n".join(m["content"] for m in writer.msgs if m["role"] == "system")
    line = "short" if SHORT in system else "long" if LONG in system else "none"
    return line, writer.kwargs.get("max_tokens")


def budget(length):
    return prose_tokens({"response_length": length, "max_tokens": 2500})


def test_unset_and_own():
    """1. and 2."""
    for quad in (False, True):
        for app in ("short", "medium", "long"):
            want = (app if app != "medium" else "none", budget(app))
            assert turn(app, None, quad=quad) == want, (quad, app, turn(app, None, quad=quad), want)
        for app, own in (("medium", "short"), ("short", "long"), ("long", "medium")):
            want = (own if own != "medium" else "none", budget(own))
            got = turn(app, own, quad=quad)
            assert got == want, (quad, app, own, got, want)
    assert budget("short") < budget("medium") < budget("long")
    print("1-2. unset follows the app's setting; a story's own wins in the length line and the budget, single-brain and quad")


def test_tool_path():
    """3."""
    assert turn("medium", "long", tool=True) == ("long", budget("long"))
    print("3. the memory-tool path uses the story's length too")


def test_routes():
    """4."""
    slug = c.post("/api/saves", json={"title": "Aids length", "mode": "simple", "premise": "A harbour."}).json()["slug"]
    url = f"/api/saves/{slug}/aids"
    assert c.get(url).json()["reply_length"] == ""
    body = {"quick_actions": ["Look"], "regex_rules": []}
    assert c.put(url, json=dict(body, reply_length="short")).status_code == 200
    assert c.get(url).json()["reply_length"] == "short"
    r = c.put(url, json=dict(body, quick_actions=["Changed"], reply_length="huge"))
    assert r.status_code == 400 and c.get(url).json() == {"quick_actions": ["Look"], "regex_rules": [], "reply_length": "short"}
    assert c.put(url, json=body).status_code == 200 and c.get(url).json()["reply_length"] == "short", "a save without it"
    assert c.put(url, json=dict(body, reply_length="")).status_code == 200 and c.get(url).json()["reply_length"] == ""
    state = server.core._engine(slug).store.world_state()
    assert "response_length" not in state, state
    print("4. the Play aids routes read and save it, refuse a bad value without changing anything, and '' follows the app")


def test_branch_and_bad_value():
    """5."""
    store = lib.store(lib.create_story("Branch me", "A ferry town."))
    for who, text in (("player", "I wait."), ("narrator", "Rain."), ("player", "I go."), ("narrator", "You go.")):
        store.append_turn(who, text)
    state = store.world_state()
    state["response_length"] = "long"
    store.set_world_state(state)
    out = lib.saves.branch(store.dir.name, 2)
    new = lib.store(out[0])
    assert new.reply_length() == "long", new.world_state()
    state = new.world_state()
    state["response_length"] = "enormous"
    new.set_world_state(state)
    assert new.reply_length() == ""
    print("5. a branch keeps the story's length, and a value that is not one of ours is ignored")


for fn in (test_unset_and_own, test_tool_path, test_routes, test_branch_and_bad_value):
    fn()
print("\nSTORY LENGTH TESTS PASSED")
