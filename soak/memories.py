"""Are characters' memories right, and does asking for them cost the summary anything? (D-094)

`python -m soak memories --model NAME --out DIR` folds each invented scene (soak/memory_scenes.py) with memories on and
off, several times, through the real engine on a local model: the same request, checks and writes the app makes. Code counts
what it can: replies it could read, how many of the scene's events the summary still carries, what was refused, time. Whether
a kept memory is right (who did what to whom) is for a person to judge: the run writes `judge.md` listing every kept memory,
and `judgments.json` (one label each) is scored with `python -m soak memories --score DIR`.

Everything runs in a throwaway data folder; nothing is read from a save.
"""
from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path

from soak.check import ModelFailed, _config, _require_model
from soak.memory_scenes import HOLDOUT, SCENES
from soak.play import _require_local

PACK = 1
LABELS = ("right", "minor", "wrong_direction", "wrong_person", "not_happened", "unknowable")
SETS = {"main": SCENES, "holdout": HOLDOUT}
FILLER = [("player", "I wait a while."), ("narrator", "Nothing happens for a while.")]


def durable_text(obj) -> str:
    """What a fold's answer keeps for later: the summary, its line on the timeline, facts, changes, rewritten entries and
    threads. Not the memories: the point is whether the rest still carries what happened."""
    if not isinstance(obj, dict):
        return ""
    parts = [obj.get("scene_summary"), obj.get("timeline")]
    for key in ("facts", "state_changes"):
        parts += obj.get(key) if isinstance(obj.get(key), list) else []
    for p in obj.get("promotions") if isinstance(obj.get("promotions"), list) else []:
        if isinstance(p, dict):
            parts += [p.get(k) for k in ("title", "detail", "status", "wants", "motivation", "cause", "consequence")]
            parts += [r.get("note") for r in p.get("relationships") or [] if isinstance(r, dict)]
    for t in obj.get("new_threads") if isinstance(obj.get("new_threads"), list) else []:
        if isinstance(t, dict):
            parts += [t.get("title"), t.get("detail")]
    return " ".join(str(x) for x in parts if x)


def covered(event: dict, text: str) -> bool:
    return bool(text) and all(re.search(k, text, re.I) for k in event["keys"])


def hint(scene: dict, owner: str, memory: str) -> list[str]:
    """The events a kept memory may be about, by its words and its owner. A lead for the judge, not a verdict."""
    return [e["id"] for e in scene["events"] if owner in e["people"] and covered(e, memory)]


def _story(lib, scene: dict, n: int):
    from coderain.memory import Entry
    store = lib.store(lib.create_story(f"Memory measure {n}", "A harbour town where everybody knows everybody."))
    for c in scene["cast"]:
        store.upsert_entry("characters.md", Entry(title=c["title"], slug=c["slug"], aliases=list(c["aliases"]), importance=4,
                                                  body=c["body"]))
    for role, text in [*scene["turns"], *FILLER]:
        store.append_turn(role, text)
    return store


def fold_once(lib, scene: dict, condition: str, rep: int, n: int, stub=None) -> dict:
    """One scene folded once, in a fresh story: what the model sent, what the app kept, and how long it took."""
    from coderain import charmemory
    from coderain.config import load_config
    from coderain.engine import Engine
    store = _story(lib, scene, n)
    cfg = load_config()
    cfg.memory.update(medium_fold_after=2, medium_fold_size=len(scene["turns"]), character_memories=condition == "on")
    eng = Engine(cfg, store)
    if stub is not None:
        eng.llm = eng.summarizer.llm = stub
    sent, failed = [], []
    real = eng.llm.__class__.stream

    def spy(messages, _llm=eng.llm, **k):
        got: list = []
        sent.append(got)
        try:
            for piece in real(_llm, messages, **k):
                got.append(piece)
                yield piece
        except Exception as e:  # noqa: BLE001 - noted, then re-raised for the engine to handle as it does
            failed.append(f"{type(e).__name__}: {str(e)[:300]}")
            raise
    eng.llm.stream = spy
    step = eng.summarizer.next_step()
    if not step or step["kind"] != "scene" or len(step["chunk"]) != len(scene["turns"]):
        raise RuntimeError(f"{scene['id']}: the fold would not read the whole scene")
    t0 = time.time()
    obj = eng.summarizer.ask(step)
    secs = time.time() - t0
    if failed:
        raise ModelFailed(failed[-1])
    events = eng.summarizer.apply_step(step, obj)
    kept = {slug: [m.line() for m in sheet.memories] for slug, sheet in charmemory.load(store).items()}
    health = [f"{h.get('stage')}: {h.get('reason')}" for h in store.health(50)]
    text = durable_text(obj)
    return {"scene": scene["id"], "rep": rep, "condition": condition, "secs": round(secs, 1),
            "readable": isinstance(obj, dict) and bool(str(obj.get("scene_summary", "")).strip()),
            "calls": len(sent), "raw": ["".join(g) for g in sent], "obj": obj, "events": events or [], "kept": kept,
            "health": health, "covered": {e["id"]: covered(e, text) for e in scene["events"]},
            "summary_words": len(str((obj or {}).get("scene_summary", "")).split())}


def _scene(scene_id: str) -> dict:
    return next(s for s in [*SCENES, *HOLDOUT] if s["id"] == scene_id)


def side_effects(rows: list[dict]) -> dict:
    """Per condition: what code can count about the summary itself."""
    out = {}
    for cond in ("on", "off"):
        mine = [r for r in rows if r["condition"] == cond]
        if not mine:
            continue
        pairs = [v for r in mine for v in r["covered"].values()]
        promos = [len(r["obj"].get("promotions") or []) if isinstance(r.get("obj"), dict) else 0 for r in mine]
        out[cond] = {"folds": len(mine), "readable": sum(r["readable"] for r in mine),
                     "retries": sum(max(0, r["calls"] - 1) for r in mine),
                     "events_covered": sum(pairs), "events_possible": len(pairs),
                     "promotions": sum(promos), "median_secs": round(statistics.median(r["secs"] for r in mine), 1),
                     "median_summary_words": round(statistics.median(r["summary_words"] for r in mine))}
    return out


def memory_keys(rows: list[dict]) -> list[tuple[str, str, str, dict]]:
    """(key, owner, line, row) for every memory a fold kept, in a stable order."""
    return [(f"{r['scene']}/{r['rep']}/{slug}/{i}", slug, line, r)
            for r in rows if r["condition"] == "on"
            for slug, lines in sorted(r["kept"].items()) for i, line in enumerate(lines)]


def score(rows: list[dict], judgments: dict) -> dict:
    """The judged memories: how many are right, which way the wrong ones are wrong, and which events were captured."""
    keys = memory_keys(rows)
    missing = [k for k, *_ in keys if k not in judgments]
    bad = [k for k, v in judgments.items() if v.get("label") not in LABELS]
    if missing or bad:
        raise ValueError(f"judgments missing for {missing[:5]} ({len(missing)}), unknown labels for {bad[:5]}")
    counts = {label: sum(judgments[k]["label"] == label for k, *_ in keys) for label in LABELS}
    captured, possible = 0, 0
    per_event: dict[str, int] = {}
    for r in rows:
        if r["condition"] != "on":
            continue
        scene = _scene(r["scene"])
        got = {e for k, _o, _l, row in keys if row is r and judgments[k]["label"] == "right"
               for e in judgments[k].get("events", [])}
        for e in scene["events"]:
            possible += 1
            hit = e["id"] in got
            captured += hit
            per_event[e["id"]] = per_event.get(e["id"], 0) + hit
    kept = len(keys)
    return {"kept": kept, **counts,
            "precision": round((counts["right"] + counts["minor"]) / kept, 3) if kept else None,
            "captured": captured, "possible": possible, "recall": round(captured / possible, 3) if possible else None,
            "per_event": per_event}


def report_text(meta: dict, rows: list[dict]) -> str:
    side = side_effects(rows)
    ran = SETS[meta.get("scenes", "main")]
    how = "with memories on" if meta.get("on_only") else "with memories on and off"
    lines = [f"# Memory measure: {meta['model']}", "",
             f"Run {meta['when']}, {meta['repeats']} round(s) of {len(ran)} {meta.get('scenes', 'main')} scenes, each {how}.", "",
             "| Summary, by code | memories on | memories off |", "|---|---|---|"]
    names = {"readable": "Replies the app could read", "retries": "Retried requests",
             "events_covered": "Scene events the summary still carries", "promotions": "Entries rewritten",
             "median_secs": "Seconds per summary (median)", "median_summary_words": "Words in the scene summary (median)"}
    for key, label in names.items():
        cells = []
        for cond in ("on", "off"):
            s = side.get(cond)
            if not s:
                cells.append("")
            elif key == "readable":
                cells.append(f"{s[key]} of {s['folds']}")
            elif key == "events_covered":
                cells.append(f"{s[key]} of {s['events_possible']}")
            else:
                cells.append(str(s[key]))
        lines.append(f"| {label} | {cells[0]} | {cells[1]} |")
    refused = [h for r in rows if r["condition"] == "on" for h in r["health"] if h.startswith("memories:")]
    lines += ["", f"Memories kept: {len(memory_keys(rows))}. Fold health lines about refused memories: {len(refused)}."]
    return "\n".join(lines) + "\n"


def judge_sheet(rows: list[dict]) -> str:
    out = ["# To judge: every kept memory", "",
           "Labels: right (true, right owner, right direction), minor (true but not one of the scene's events), "
           "wrong_direction, wrong_person, not_happened (a trap, or invented), unknowable (the one remembering cannot know "
           "it). Give the events a right one captures.", ""]
    last = None
    for key, owner, line, row in memory_keys(rows):
        here = (row["scene"], row["rep"])
        if here != last:
            scene = _scene(row["scene"])
            out += ["", f"## {row['scene']} (round {row['rep']})"]
            out += [f"- event {e['id']}: {e['says']}" for e in scene["events"]]
            out += [f"- trap: {t}" for t in scene["traps"]]
            out += [f"- refused: {h}" for h in row["health"] if h.startswith("memories:")]
            out.append("")
            last = here
        out.append(f"{key} [{owner}] {line}   (may be: {', '.join(hint(_scene(row['scene']), owner, line)) or '?'})")
    return "\n".join(out) + "\n"


class StubFolder:
    """No model: a summary naming the scene's events, and (asked for) memories of them."""

    model, gen = "stub-memories", {}

    def __init__(self):
        self.scene = None

    def stream(self, messages, **k):
        asked = "\n".join(str(m.get("content", "")) for m in messages)
        events = self.scene["events"] if self.scene else []
        obj = {"scene_summary": " ".join(e["says"] for e in events) or "Nothing much happens.", "timeline": "a scene"}
        if '"memories"' in asked:
            obj["memories"] = [{"who": e["people"][0], "what": e["says"], "weight": 4} for e in events]
        yield json.dumps(obj)

    def complete(self, messages, **k):
        return "".join(self.stream(messages))


def run_memories(args, home: Path, root: Path) -> int:
    """`home` is the isolated CODERAIN_HOME made before anything imported coderain; `root` is the repo, for reports."""
    from soak.home import assert_isolated
    assert_isolated()
    stub = StubFolder() if args.stub else None
    model = stub.model if stub else args.model
    if not model:
        print("refused: give --model NAME (or --stub to try it without a model)")
        return 3
    if stub is None:
        _require_local(args.host)
        _require_model(args.host, model)
    (home / "config.yaml").write_text(_config(model, args.host, False, "ollama"), encoding="utf-8")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", model).strip("_")[-60:] or "model"
    out = Path(args.out) if args.out else Path(root) / "model-checks" / f"{time.strftime('%Y%m%d-%H%M%S')}-memories-{safe}"
    out.mkdir(parents=True, exist_ok=True)
    if args.predictions:                                   # before the first reply, so they cannot be fitted to it
        text = Path(args.predictions).read_text(encoding="utf-8")
        (out / "prediction.md").write_text(f"Written {time.strftime('%Y-%m-%d %H:%M:%S')}, before the first reply.\n\n"
                                           + text, encoding="utf-8")
    from coderain.memory import Library
    lib = Library(home)
    meta = {"pack": PACK, "model": model, "when": time.strftime("%Y-%m-%d %H:%M:%S"), "repeats": args.repeats,
            "scenes": args.scenes, "on_only": bool(args.on_only)}
    rows: list[dict] = []
    n = 0
    with (out / "rows.jsonl").open("w", encoding="utf-8") as fh:
        for rep in range(1, args.repeats + 1):
            for scene in SETS[args.scenes]:
                both = ("on", "off") if rep % 2 else ("off", "on")          # neither side always goes first
                for cond in (("on",) if args.on_only else both):
                    n += 1
                    if stub is not None:
                        stub.scene = scene
                    try:
                        row = fold_once(lib, scene, cond, rep, n, stub)
                    except ModelFailed as e:
                        print(f"stopped: the model could not be called. {e}")
                        return 1
                    rows.append(row)
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    fh.flush()
                    print(f"{n}: round {rep} {scene['id']} memories {cond}: readable {row['readable']}, "
                          f"{sum(len(v) for v in row['kept'].values())} kept, {row['secs']}s", flush=True)
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    text = report_text(meta, rows)
    (out / "report.md").write_text(text, encoding="utf-8")
    (out / "judge.md").write_text(judge_sheet(rows), encoding="utf-8")
    print(text)
    print(f"judge: {out / 'judge.md'}")
    return 0


def run_score(out: Path) -> int:
    rows = [json.loads(x) for x in (out / "rows.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    judgments = json.loads((out / "judgments.json").read_text(encoding="utf-8"))
    try:
        got = score(rows, judgments)
    except ValueError as e:
        print(f"refused: {e}")
        return 3
    (out / "score.json").write_text(json.dumps(got, indent=2), encoding="utf-8")
    print(json.dumps(got, indent=2))
    return 0
