"""Exact JSON fields for hosted models (D-092).

What was missing. Strict JSON (D-076) made a server return valid JSON, not the fields the app reads: a hosted reply could
be a valid object with different keys, and the fold would keep nothing.

 1) "schema" sends the stage's schema; a stage without one, and `true`, still send plain JSON; nothing for other values or
    prompts that do not ask for JSON
 2) every schema is in strict form: every field required, no others, optional only as "or null"
 3) each schema has exactly the fields its request shows
 4) a schema reply's nulls are taken out before the app reads it, so a fold behaves as if the field were left out
 5) a server refusing a schema is asked for plain JSON instead, once, said in the health log; plain JSON stays on
 6) an unnamed refusal tries plain JSON before giving up both; a request that fails either way keeps the schema on
 7) the Settings switch keeps true, "schema" or off, and nothing else
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-schema-"))
os.environ["CODERAIN_HOME"] = str(WORK)

from fastapi.testclient import TestClient                                          # noqa: E402

import server                                                                      # noqa: E402
from coderain import fate, json_schemas, summarizer                                # noqa: E402
from coderain.config import Profile                                                # noqa: E402
from coderain.llm import LLM, emit_json_ex, json_overrides                          # noqa: E402
from coderain.memory import Entry, Library                                         # noqa: E402
from coderain.planner import ChapterPlanner                                        # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)
ASK = [{"role": "user", "content": "Return ONLY a JSON object."}]
OBJ = {"type": "json_object"}
ALL = [json_schemas.SCENE, json_schemas.SCENE_MEMORIES, json_schemas.CATCH_UP, json_schemas.ARC, json_schemas.CHAPTER,
       json_schemas.FATE]


class Stub:
    def __init__(self, reply='{"a": 1}', **gen):
        self.gen, self.reply, self.calls = gen, reply, []

    def complete(self, messages, **kw):
        self.calls.append(kw)
        return self.reply


def test_what_is_sent():
    """1."""
    got = json_overrides(Stub(json_mode="schema"), ASK, json_schemas.ARC)["response_format"]
    assert got == {"type": "json_schema", "json_schema": {"name": "story_arc", "strict": True,
                                                          "schema": json_schemas.ARC["schema"]}}, got
    for mode, schema, want in (("schema", None, OBJ), (True, json_schemas.ARC, OBJ)):
        assert json_overrides(Stub(json_mode=mode), ASK, schema) == {"response_format": want}
    for mode in (False, "yes", "SCHEMA", 1, None):
        assert json_overrides(Stub(json_mode=mode), ASK, json_schemas.ARC) == {}, mode
    assert json_overrides(Stub(json_mode="schema"), [{"role": "user", "content": "Tell a story."}], json_schemas.ARC) == {}
    sent = Stub('{"title": "T", "goal": "G"}', json_mode="schema")
    emit_json_ex(sent, "Return ONLY a JSON object.", "x", schema=json_schemas.CHAPTER)
    assert sent.calls[0]["response_format"]["json_schema"]["name"] == "chapter" and "schema" not in sent.calls[0]
    fstub = Stub('{"stakes": "none", "direction": "x"}', json_mode="schema")
    fate._ask(fstub, [{"role": "system", "content": "Answer with JSON only."}])
    assert fstub.calls[0]["response_format"]["json_schema"]["name"] == "steering_line"
    print("1. a stage's schema when asked for, plain JSON otherwise, nothing for other values")


def strict(node, where):
    if node.get("type") == "object":
        assert node.get("additionalProperties") is False, where
        assert node.get("required") == list(node["properties"]), where
        for k, v in node["properties"].items():
            strict(v, f"{where}.{k}")
    elif node.get("type") == "array":
        strict(node["items"], where + "[]")
    elif "anyOf" in node:
        assert len(node["anyOf"]) == 2 and node["anyOf"][1] == {"type": "null"}, where
        strict(node["anyOf"][0], where)
    else:
        assert node.get("type") in ("string", "integer", "boolean"), (where, node)
        assert set(node) <= {"type", "enum"}, (where, node)


def test_strict_form():
    """2."""
    for s in ALL:
        assert s["schema"]["type"] == "object"
        strict(s["schema"], s["name"])
    assert len({s["name"] for s in ALL}) == len(ALL)
    print("2. every schema is in strict form")


def shape_keys(text: str) -> set:
    """The JSON keys the request's example shows, at any depth."""
    block = text[text.index("{"):text.rindex("}") + 1]
    return set(re.findall(r'"(\w+)"\s*:', block))


def schema_keys(node) -> set:
    if node.get("type") == "object":
        return set(node["properties"]) | {k for v in node["properties"].values() for k in schema_keys(v)}
    if node.get("type") == "array":
        return schema_keys(node["items"])
    if "anyOf" in node:
        return schema_keys(node["anyOf"][0])
    return set()


def test_fields_match_requests():
    """3."""
    planner_text = (ROOT / "coderain" / "planner.py").read_text(encoding="utf-8")
    chapter = planner_text[planner_text.index('Return ONLY a JSON object: {{"title"'):].split("\n")[0].replace("{{", "{").replace("}}", "}")
    for schema, text in ((json_schemas.SCENE, summarizer.SCENE_INSTRUCTION),
                         (json_schemas.SCENE_MEMORIES, summarizer.SCENE_INSTRUCTION_MEMORIES),
                         (json_schemas.CATCH_UP, summarizer.CATCH_UP_INSTRUCTION),
                         (json_schemas.ARC, summarizer.ARC_INSTRUCTION),
                         (json_schemas.CHAPTER, chapter),
                         (json_schemas.FATE, fate.FATE_SYS.replace("{{", "{").replace("}}", "}").split("Answer with JSON only: ")[1])):
        want = shape_keys(text.split("\n}\n")[0] + "\n}" if "\n}\n" in text else text)
        assert schema_keys(schema["schema"]) == want, (schema["name"], schema_keys(schema["schema"]) ^ want)
    assert summarizer._SCHEMAS[summarizer.SCENE_INSTRUCTION] is json_schemas.SCENE
    assert summarizer._SCHEMAS[summarizer.SCENE_INSTRUCTION_MEMORIES] is json_schemas.SCENE_MEMORIES
    assert summarizer._SCHEMAS[summarizer.ARC_INSTRUCTION] is json_schemas.ARC
    assert summarizer._SCHEMAS[summarizer.CATCH_UP_INSTRUCTION] is json_schemas.CATCH_UP
    print("3. each schema has exactly the fields its request shows")


class _Cfg:
    memory = {"medium_fold_after": 4, "medium_fold_size": 4}


def test_nulls():
    """4."""
    reply = {"scene_summary": "A fight.", "timeline": "fight", "time": {"day": 2, "phase": None, "note": None},
             "characters": [], "locations": [], "quests": [], "state_changes": [], "facts": [], "new_threads": [],
             "resolved_threads": [], "chapter_goal_met": False, "memories": [],
             "promotions": [{"kind": "canon-event", "slug": "quay-fight", "title": "Quay fight", "aliases": [],
                             "importance": 5, "status": None, "when": None, "cause": None, "consequence": "A grudge.",
                             "wants": None, "motivation": None, "relationships": [], "detail": "Blows at the quay."}]}
    lib = Library(WORK / "lib")
    store = lib.store(lib.create_story("Nulls", "A town."))
    state = store.world_state()
    state.setdefault("time", {}).update(day=1, phase="night", note="storm")
    store.set_world_state(state)
    for i in range(8):
        store.append_turn("player" if i % 2 == 0 else "narrator", f"Turn {i}.")
    stub = Stub(json.dumps(reply), json_mode="schema")
    stub.gen["max_tokens"] = 100
    s = summarizer.Summarizer(_Cfg(), store, stub)
    s.maybe_fold()
    got = store.world_state()["time"]
    assert got["day"] == 2 and got["phase"] == "night" and got["note"] == "storm", got
    event = store.entries("canon-events.md")[0]
    assert "None" not in event.render() and "So what: A grudge." in event.body and "status" not in event.attrs, event.render()
    plain = Stub(json.dumps({"a": None}), json_mode=True)
    obj, _ = emit_json_ex(plain, "Return JSON.", "x")
    assert obj == {"a": None}, "without a schema a reply is left as sent"
    planned = Stub(json.dumps({"title": "The bell", "goal": "The bell rings at night. Someone must answer it before dawn."}),
                   json_mode="schema")
    planned.gen["max_tokens"] = 100
    got = ChapterPlanner(_Cfg(), store, planned)._plan_one('Return ONLY a JSON object: {"title": "t", "goal": "g"}')
    assert got and planned.calls[0]["response_format"]["json_schema"]["name"] == "chapter", planned.calls[0]
    print("4. a schema reply's nulls are taken out, so absent means absent")


class _Server:
    def __init__(self, refuse):
        self.refuse, self.seen = refuse, []

    def create(self, **kw):
        self.seen.append(kw)
        why = self.refuse(kw)
        if why:
            err = Exception(why)
            err.status_code = 400
            raise err
        return "OK"


def wired(refuse):
    llm = LLM(Profile(name="t", base_url="http://localhost:1/v1", model="m", api_key="k", context_tokens=32768),
              {"max_tokens": 700, "min_p": 0.1, "json_mode": "schema"})

    class _C:
        pass
    client, chat = _C(), _C()
    chat.completions = _Server(refuse)
    client.chat = chat
    llm.client = client
    llm.notices = []
    llm.on_notice = llm.notices.append
    return llm


def send(llm):
    over = json_overrides(llm, ASK, json_schemas.ARC)
    return llm._create_stream(model="m", messages=[], stream=True, **llm._params(**over))


def is_schema(kw):
    return (kw.get("response_format") or {}).get("type") == "json_schema"


def test_named_refusal():
    """5."""
    for said in ("400 json_schema is not supported", "400 response_format type is invalid",
                 "400 This model does not support structured output"):
        llm = wired(lambda kw: said if is_schema(kw) else None)
        assert send(llm) == "OK"
        seen = llm.client.chat.completions.seen
        assert seen[-1]["response_format"] == OBJ and llm._send_json_schema is False and llm._send_json_format is True, said
        assert any("plain JSON is asked instead" in n for n in llm.notices) and len(llm.notices) == 1, llm.notices
        assert json_overrides(llm, ASK, json_schemas.ARC) == {"response_format": OBJ}
        n = len(seen)
        assert send(llm) == "OK" and len(seen) == n + 1 and seen[-1]["response_format"] == OBJ, "asked for a schema again"
        assert llm._params(response_format={"type": "json_schema", "json_schema": {}})["response_format"] == OBJ
    llm = wired(lambda kw: "400 json_schema unsupported; response_format not allowed" if "response_format" in kw else None)
    assert send(llm) == "OK" and llm._send_json_format is False, "refusing plain JSON too drops it"
    print("5. a refused schema becomes plain JSON, once, and is said")


def test_unnamed_refusal():
    """6."""
    llm = wired(lambda kw: "400 invalid request" if is_schema(kw) else None)
    assert send(llm) == "OK"
    assert llm._send_json_schema is False and llm._send_json_format is True and llm._send_min_p is True, llm.notices
    assert any("plain JSON in place of a schema" in n for n in llm.notices), llm.notices
    llm = wired(lambda kw: "400 invalid request" if "response_format" in kw else None)
    assert send(llm) == "OK" and llm._send_json_format is False and llm._send_min_p is False
    llm = wired(lambda kw: "400 this model's maximum context length is 8192 tokens")
    try:
        send(llm)
        raise AssertionError("should have failed")
    except Exception as e:  # noqa: BLE001
        assert "context length" in str(e)
    assert llm._send_json_schema and llm._send_json_format and llm._send_min_p and not llm.notices, llm.notices
    print("6. an unnamed refusal tries plain JSON first; an unrelated failure keeps everything")


def test_settings():
    """7."""
    def put(value):
        return c.put("/api/settings", json={"mode": "local", "generation": {"json_mode": value}})
    for value, want in (("schema", "schema"), (True, True), ("SCHEMA", False), ("true", False), ("schema", "schema"),
                        (False, False)):
        assert put(value).status_code == 200
        assert c.get("/api/settings").json()["generation"]["json_mode"] == want, (value, want)
    print("7. the switch keeps true, \"schema\" or off")


for fn in (test_what_is_sent, test_strict_form, test_fields_match_requests, test_nulls, test_named_refusal,
           test_unnamed_refusal, test_settings):
    fn()
print("\nJSON SCHEMA TESTS PASSED")
