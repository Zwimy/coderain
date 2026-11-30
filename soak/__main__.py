"""python -m soak audit SAVE_DIR [--fixture NAME] [--out DIR]
   python -m soak looks SAVE_DIR [--out DIR]            (the looks a story itself establishes, against the canon ledger)
   python -m soak memories --model NAME [--out DIR]     (are characters' memories right; what they cost the summary)
   python -m soak scribe --model NAME --out DIR [--provider ollama|openai|openrouter]
   python -m soak gate SAVE_DIR --fixture NAME --out DIR [--model NAME]
   python -m soak check --model NAME            (the prompts to run when you switch models, soak/check.py)

audit copies SAVE_DIR into a throwaway CODERAIN_HOME, verifies the source was not
touched, and measures the copy. The order of imports below is not style: the
isolated home has to exist before anything imports coderain (see soak.home).

scribe measures an extraction model on an INVENTED test corpus. It never reads a
save, and with a hosted provider only that invented text is ever sent anywhere.
"""
from __future__ import annotations

import argparse
import importlib
import shutil
import sys
from pathlib import Path

from soak.home import (REPO_ROOT, SourceChanged, UnsafeHome, copy_save,
                       isolated_home)


def _live_memory_settings() -> dict:
    """The two memory knobs that decide what a prompt contains, read from the
    repo's config.yaml so the probe sees the prompt the real app would build.
    Read-only, and only these keys: nothing else in that file is used."""
    path = REPO_ROOT / "config.yaml"
    if not path.exists():
        return {}
    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mem = data.get("memory") or {}
    return {k: mem[k] for k in ("short_term_turns", "context_budget_tokens")
            if k in mem}


def _scribe(args) -> int:
    # canon is standard library only and this never touches a save, so none of
    # the isolation below is needed.
    from soak.scribe_eval import RunAborted, make_llm, run, summarize
    think = {"on": True, "off": False, None: None}[args.think]
    llm = make_llm(args.provider, args.model, think=think, host=args.host,
                   base_url=args.base_url, key_env=args.key_env, effort=args.effort,
                   token_budget=args.token_budget, max_tokens=args.max_tokens,
                   min_interval=args.min_interval, allow_paid=args.allow_paid)
    label = args.model + ("" if args.provider == "ollama" else f"@{args.provider}")
    try:
        result = run(llm, label, split=args.split, out_dir=args.out, accessories=args.accessories)
    except RunAborted as exc:
        print(f"aborted, no results written: {exc}", file=sys.stderr)
        return 4
    print(summarize(result))
    print(f"results: {args.out}")
    return 0


def _gate(args) -> int:
    """Replay a COPY of a save through the Scribe into canon, on a LOCAL model."""
    from canon.scribe import OllamaChat, Scribe
    from soak.canon_gate import NotLocal, require_local, run_gate

    llm = OllamaChat(args.model, host=args.host, num_ctx=8192, think=None)
    try:
        require_local(llm)              # before the save is even copied
    except NotLocal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    try:
        home = isolated_home()
        slug = copy_save(args.save, home, rules_from=REPO_ROOT / "instructions")
    except (UnsafeHome, SourceChanged, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    from coderain.memory import Library       # only now is importing it safe

    store = Library(home).store(slug)
    facts = importlib.import_module(f"soak.fixtures.{args.fixture}").FACTS
    try:
        report = run_gate(store, facts, Scribe(llm), args.out,
                          start=args.start, end=args.end)
    finally:
        llm.unload()
        shutil.rmtree(home, ignore_errors=True)
    from soak.canon_gate import to_markdown
    print(to_markdown(report))
    print(f"report: {args.out / 'report.md'}")
    return 0


def _tolerant_output() -> None:
    """A finished two-hour gate run once exited 1 on its very last print: a
    character name held a non-breaking hyphen and the Windows console codepage
    (cp1252) cannot encode it. The report was already on disk, so the run looked
    failed when it was not. The reports quote names from the story, so printing
    must never be the thing that fails: unencodable characters become '?'."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:     # a test's StringIO has none, and needs none
            reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    _tolerant_output()
    ap = argparse.ArgumentParser(prog="python -m soak")
    sub = ap.add_subparsers(dest="cmd", required=True)
    gt = sub.add_parser(
        "gate", help="replay a COPY of a save through the Scribe into canon "
                     "and score what it holds (local model only)")
    gt.add_argument("save", type=Path, help="path to a save directory (read only)")
    gt.add_argument("--fixture", required=True, help="soak.fixtures.<name>")
    gt.add_argument("--model", default="gemma3:4b")
    gt.add_argument("--host", default="http://localhost:11434",
                    help="must be this machine; anything else is refused")
    gt.add_argument("--out", type=Path, required=True,
                    help="results and the resumable ledger; keep it outside the repo")
    gt.add_argument("--start", type=int, default=1)
    gt.add_argument("--end", type=int, default=None)
    au = sub.add_parser("audit", help="measure a COPY of a save")
    au.add_argument("save", type=Path, help="path to a save directory (read only)")
    au.add_argument("--fixture", default="", help="soak.fixtures.<name> to check")
    au.add_argument("--out", type=Path, default=None,
                    help="where to write report.json/report.md (default: the "
                         "temp home)")
    au.add_argument("--engine-defaults", action="store_true",
                    help="ignore config.yaml; use the engine's own defaults")
    au.add_argument("--cleanup", action="store_true",
                    help="delete the temp home afterwards (needs --out)")
    sc = sub.add_parser(
        "scribe", help="measure a Scribe model on the invented corpus",
        description="Sends only the invented test corpus to the model. Never a save.")
    sc.add_argument("--provider", choices=["ollama", "openai", "openrouter"],
                    default="ollama",
                    help="openai means any OpenAI-compatible endpoint (--base-url); "
                         "openrouter fills in its URL and key variable, and paces "
                         "':free' models under their 20-requests-a-minute cap")
    sc.add_argument("--model", required=True)
    sc.add_argument("--split", choices=["dev", "test", "all"], default="all")
    sc.add_argument("--out", type=Path, required=True,
                    help="where to write the results (required, so they never land "
                         "in the repo by accident)")
    sc.add_argument("--accessories", action="store_true",
                    help="also ask about worn ornaments (D-044); the report then has an accessory slice")
    sc.add_argument("--think", choices=["on", "off"], default=None,
                    help="ollama reasoning models: turn thinking on or off")
    sc.add_argument("--host", default="http://localhost:11434", help="ollama server")
    sc.add_argument("--base-url", default=None,
                    help="default: OpenAI's, or OpenRouter's with --provider openrouter")
    sc.add_argument("--key-env", default=None,
                    help="NAME of the environment variable holding the key (default "
                         "OPENAI_API_KEY, or OPENROUTER_API_KEY with --provider "
                         "openrouter); the key itself is never an argument")
    sc.add_argument("--effort", default=None,
                    help="reasoning_effort, e.g. minimal or none; dropped if the model "
                         "refuses it")
    sc.add_argument("--token-budget", type=int, default=250_000,
                    help="hosted only: stop before spending more than this many tokens")
    sc.add_argument("--max-tokens", type=int, default=2000,
                    help="hosted only: reply cap, which reasoning models spend thinking")
    sc.add_argument("--allow-paid", action="store_true",
                    help="openrouter: allow a model that is not ':free' (refused by default)")
    sc.add_argument("--min-interval", type=float, default=None,
                    help="hosted only: seconds between requests (default 3.2 for "
                         "openrouter ':free' models, else 0)")
    pl = sub.add_parser(
        "play", help="a scripted player plays an INVENTED story through the real engine (D-046)",
        description="Builds a temp home (never the repo), plays N turns and writes turns.jsonl and summary.json. "
                    "--stub needs no model; --model uses a local Ollama that must already be running.")
    pl.add_argument("--out", type=Path, required=True, help="rows and summary (the story's own text): keep outside the repo")
    pl.add_argument("--turns", type=int, default=30)
    pl.add_argument("--seed", type=int, default=5)
    pl.add_argument("--stub", action="store_true", help="an offline writer: no model, no network")
    pl.add_argument("--model", default=None, help="a local Ollama model (omit with --stub); with --provider openrouter, a ':free' model id")
    pl.add_argument("--host", default="http://localhost:11434", help="must be this machine")
    pl.add_argument("--provider", choices=["ollama", "openrouter"], default="ollama",
                    help="ollama: a model on this machine. openrouter (D-068): a hosted FREE model; the key is read from OPENROUTER_API_KEY")
    pl.add_argument("--response-length", choices=["short", "medium", "long"], default="medium",
                    help="generation.response_length (D-070): short adds the 'keep it short, 1-2 paragraphs' directive, long asks for 4-6; "
                         "medium (the soak's old setting) adds none")
    pl.add_argument("--max-tokens", dest="reply_max_tokens", type=int, default=700,
                    help="generation.max_tokens, the medium setting's reply budget (default 700). NB: the engine adds 3,000 tokens of "
                         "reasoning headroom to every prose call, so by itself this caps nothing (see --no-reasoning-headroom)")
    pl.add_argument("--no-reasoning-headroom", action="store_true",
                    help="experiment (D-070): drop the engine's +3,000 token reasoning headroom for this run, so --max-tokens is a real "
                         "cap for a model that does not reason. Only the soak does this; the engine is unchanged")
    pl.add_argument("--layout", choices=["cache", "legacy"], default="cache",
                    help="the prompt order (D-072): cache puts what never changes first and what changes every turn last (the engine's "
                         "default); legacy is the older order, for comparing the two")
    pl.add_argument("--allow-paid", action="store_true", help="openrouter: allow a model that is not ':free' (refused by default)")
    pl.add_argument("--max-requests", type=int, default=900,
                    help="openrouter: stop between turns when fewer than a turn's worth of requests are left of this many (free models "
                         "have a daily cap)")
    pl.add_argument("--fate", choices=["off", "preview", "on"], default="off", help="the save's fate setting (D-045)")
    pl.add_argument("--sheets", choices=["full", "role"], default="full")
    pl.add_argument("--canon", choices=["off", "card"], default="off")
    pl.add_argument("--window", type=int, default=4, help="verbatim turns kept (memory pressure)")
    pl.add_argument("--budget", type=int, default=5000, help="context budget in tokens (memory pressure)")
    pl.add_argument("--probe-every", type=int, default=8)
    pl.add_argument("--probe-set", choices=["look", "graph", "all"], default="look",
                    help="look: hair and eyes. graph: relationships, possessions, two-hop questions and who-knows-what (D-058). all: both")
    pl.add_argument("--graph-every", type=int, default=4, help="a graph probe every N turns from turn 16")
    pl.add_argument("--facts", choices=["stated", "none"], default="stated",
                    help="stated: the graph probes' ties and possessions are written into the story. none: nothing is (the guessing baseline)")
    pl.add_argument("--stub-folds", action="store_true",
                    help="with --stub: let the offline run fold, and send the fold's model calls through the same stream() a real "
                         "run uses; for tests of the probe's prompt capture")
    pl.add_argument("--follow-links", action="store_true",
                    help="memory: follow_links on (D-059): an activated item leads to its holder, a person to their ties. The app "
                         "ships with it on (D-078); the soak leaves it off unless asked, so earlier runs stay comparable")
    pl.add_argument("--story-search", action="store_true",
                    help="memory: story_search on (D-075): passages from before the history window that match the action are quoted")
    pl.add_argument("--tail-ties", action="store_true",
                    help="memory: tail_ties on (D-063): the ties and holders of what the action and the last reply name, said again "
                         "at the end of the prompt. The app ships with it on (D-078); the soak leaves it off unless asked")
    pl.add_argument("--tic-guard", action="store_true",
                    help="generation: tic_guard on (D-064): the phrases the last replies keep reusing are said back to the Writer")
    pl.add_argument("--ask", choices=["plain", "open"], default="plain",
                    help="plain: each graph question also asks for a straight one-sentence answer; open: the bare question")
    pl.add_argument("--stub-knowledge", choices=["truthful", "leaky", "wrong"], default="truthful",
                    help="what the OFFLINE writer does with graph probes; for tests of the scoring")
    ck = sub.add_parser(
        "check", help="the fixed prompts to run when you switch models, compared with the last model checked (D-079)",
        description="Asks a model the same questions about an invented story, through the real engine, and scores the answers by "
                    "code. Needs a local Ollama that is already running (this never starts it), or --provider openrouter.")
    ck.add_argument("--model", default=None, help="a local Ollama model; with --provider openrouter, a ':free' model id")
    ck.add_argument("--stub", choices=["good", "bad"], default=None, help="no model: an offline writer, to try the check or for tests")
    ck.add_argument("--repeats", type=int, default=2, help="rounds of the whole set; more rounds leave less to chance (default 2)")
    ck.add_argument("--think", choices=["on", "off"], default="off", help="generation.think, for models that reason (default off)")
    ck.add_argument("--host", default="http://localhost:11434", help="must be this machine")
    ck.add_argument("--provider", choices=["ollama", "openrouter"], default="ollama",
                    help="openrouter: a hosted FREE model; the key is read from OPENROUTER_API_KEY")
    ck.add_argument("--allow-paid", action="store_true", help="openrouter: allow a model that is not ':free' (refused by default)")
    ck.add_argument("--max-requests", type=int, default=900, help="openrouter: stop after this many requests")
    ck.add_argument("--against", default=None,
                    help="an earlier report (its folder or report.json) to compare with, or 'none'. Default: the newest report of "
                         "another model")
    ck.add_argument("--out", type=Path, default=None, help="where to write the report (default: model-checks/<date>-<model>/)")
    ck.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                    help="change one setting for this run, to see whether it still helps this model, e.g. memory.tail_ties=false; "
                         "compared with the newest run of the same model without it. Repeatable (a wrong name lists the right ones)")
    ck.add_argument("--predict", action="append", default=[], metavar="CHECK=WORD",
                    help="what you expect, before the run: better, worse, same or not-worse. Saved before the first reply, and the "
                         "report says which held. Repeatable, e.g. keeps_quiet=not-worse (a wrong name lists the checks)")
    mm = sub.add_parser(
        "memories", help="fold invented scenes with characters' memories on and off, on a local model (D-094)")
    mm.add_argument("--model", default=None, help="a local Ollama model, already pulled; the server must be running")
    mm.add_argument("--stub", action="store_true", help="no model: an offline summary writer, to try it or for tests")
    mm.add_argument("--repeats", type=int, default=3)
    mm.add_argument("--scenes", choices=["main", "holdout"], default="main", help="holdout: the six scenes kept back (D-095)")
    mm.add_argument("--on-only", action="store_true", help="skip the memories-off side (when only accuracy is measured)")
    mm.add_argument("--host", default="http://localhost:11434", help="must be this machine")
    mm.add_argument("--out", type=Path, default=None, help="where to write (default: model-checks/<date>-memories-<model>/)")
    mm.add_argument("--predictions", type=Path, default=None, help="a file of what you expect, saved before the first reply")
    mm.add_argument("--score", type=Path, default=None, help="score an earlier run's folder with its judgments.json")
    lk = sub.add_parser(
        "looks", help="the hair and eye colours a COPY of a save's story establishes, against its canon ledger (D-093)")
    lk.add_argument("save", type=Path, help="path to a save directory (read only)")
    lk.add_argument("--out", type=Path, default=None, help="where to write looks.json (default: the temp home); keep it "
                    "outside the repo: it quotes the story")
    ca = sub.add_parser(
        "creation-audit", help="lint a world's files with no model (shared names, dangling links, thin sheets ...)",
        description="Reads Markdown only; never opens a store. Use --default for the shipped scenario.")
    ca.add_argument("dir", nargs="?", type=Path, default=None, help="a scenario or save folder")
    ca.add_argument("--default", action="store_true", help="audit the shipped default scenario")
    ca.add_argument("--out", type=Path, default=None, help="also write the findings as JSON")
    ca.add_argument("--strict", action="store_true", help="exit 1 when anything is found")
    args = ap.parse_args(argv)
    if args.cmd == "scribe":
        return _scribe(args)
    if args.cmd == "gate":
        return _gate(args)
    if args.cmd == "play":
        if args.turns < 1:
            ap.error("--turns must be at least 1")
        if args.reply_max_tokens < 64:
            ap.error("--max-tokens must be at least 64 (a reply budget smaller than a sentence is a mistake)")
        try:
            home = isolated_home("soakplay-")           # before anything imports coderain
        except UnsafeHome as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        from soak.play import run_play
        return run_play(args, home)
    if args.cmd == "check":
        if args.repeats < 1:
            ap.error("--repeats must be at least 1")
        try:
            home = isolated_home("soakcheck-")          # before anything imports coderain
        except UnsafeHome as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        try:
            from soak.check import run_check
            return run_check(args, home, REPO_ROOT)
        finally:
            shutil.rmtree(home, ignore_errors=True)     # nothing in it is worth keeping: the replies are saved with the report
    if args.cmd == "memories":
        if args.repeats < 1:
            ap.error("--repeats must be at least 1")
        try:
            home = isolated_home("soakmem-")            # before anything imports coderain
        except UnsafeHome as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        try:
            from soak.memories import run_memories, run_score
            return run_score(args.score) if args.score else run_memories(args, home, REPO_ROOT)
        finally:
            shutil.rmtree(home, ignore_errors=True)
    if args.cmd == "looks":
        try:
            home = isolated_home("soaklooks-")          # before anything imports coderain
            slug = copy_save(args.save, home)
        except (UnsafeHome, SourceChanged, ValueError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        from coderain.memory import Library
        from soak.looks import run_looks, summary
        report = run_looks(Library(home).store(slug), home / "saves" / slug, args.out or home)
        print(summary(report))
        print(f"report: {(args.out or home) / 'looks.json'}")
        if args.out:
            shutil.rmtree(home, ignore_errors=True)
        return 0
    if args.cmd == "creation-audit":
        if not args.default and args.dir is None:
            ap.error("give a folder, or --default")
        try:
            isolated_home("creationaudit-")             # importing coderain must not touch the real home
        except UnsafeHome as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        from soak.creation_audit import run_creation_audit
        return run_creation_audit(args)
    if args.cleanup and not args.out:
        ap.error("--cleanup would delete the report; pass --out as well")

    try:
        home = isolated_home()
        slug = copy_save(args.save, home, rules_from=REPO_ROOT / "instructions")
    except (UnsafeHome, SourceChanged, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3

    # Only now is it safe to import anything that imports coderain.
    from coderain.memory import Library
    from soak.audit import run_audit
    from soak.report import to_markdown, write_report

    memory = {} if args.engine_defaults else _live_memory_settings()
    facts = []
    if args.fixture:
        facts = importlib.import_module(f"soak.fixtures.{args.fixture}").FACTS
    store = Library(home).store(slug)
    report = run_audit(store, facts, memory)
    js, md = write_report(report, args.out or home)
    print(to_markdown(report, max_conflicts=12))
    print(f"report: {md}\njson:   {js}")
    if args.cleanup:
        shutil.rmtree(home, ignore_errors=True)
    return 2 if report["fact_summary"]["diverged_from_expectation"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
