"""The turn loop: assemble context, generate, persist, and fold memory.

Generation has two modes:
- default: stream prose (fast, works on any model)
- lookup-tool: when config generation.use_memory_tool is on, the model can call
  lookup_memory(query) mid-generation to pull details on demand. Meant for
  capable/hosted (big-context) models; not streamed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Iterator

from . import fate as fate_mod
from . import charmemory
from . import retcon
from . import voices
from . import features
from . import retry as retry_mod
from . import sidecar as sidecar_mod
from . import streaming
from . import templates
from . import validator as validator_mod
from . import config as config
from .config import Config, context_budget
# Imported by NAME, not via the module alias above: inside Engine.__init__ the
# parameter `config` shadows the module, so config.history_budget resolves to the
# Config object and raises.
from .config import HISTORY_FLOOR_TURNS, facts_switch, history_block, history_budget, short_term_turns
from .llm import LLM
from .llm import stage as llm_stage
from .memory import AUTHOR_CHANGES_TITLE, Entry, MemoryStore, SCENE_STATE_HEAD, context_with_scene, echo_line_sets, insert_static, safe_output_regex
from .tailties import tail_ties
from .tics import find_tics, tic_line
from .planner import ChapterPlanner
from .summarizer import Summarizer

LOOKUP_TOOL = [{
    "type": "function",
    "function": {
        "name": "lookup_memory",
        "description": "Search the story's memory (characters, locations, factions, "
                       "items, canon events, threads) for details before writing. "
                       "Use when you need to recall something specific.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "name, alias, or keyword to look up"},
            },
            "required": ["query"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "recall_turns",
        "description": "Fetch the exact past turns behind a timeline entry, VERBATIM. "
                       "Use ONLY when you need the fine detail of an earlier moment "
                       "the timeline shorthand references — not for every mention. "
                       "Accepts an event/keyword, a scene like 'scene-2', or a turn "
                       "range like 'T6-10'.",
        "parameters": {
            "type": "object",
            "properties": {
                "reference": {"type": "string",
                              "description": "event/keyword, scene slug, or 'T6-10'"},
            },
            "required": ["reference"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "recall_entity",
        "description": "Entity index: 'what happened with X?' — the entry plus "
                       "every past episode whose metadata names that character or "
                       "location, with turn pointers for verbatim drill-down.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string",
                         "description": "character/location name or slug"},
            },
            "required": ["name"],
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "recall_quest",
        "description": "Quest index: 'what advanced this quest?' — the thread "
                       "entry, its live status, and every episode that touched it.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string",
                         "description": "quest/thread name or slug"},
            },
            "required": ["name"],
        },
    },
}]


LORE_CHECK_SYS = """\
You are the LORE-KEEPER (continuity) for an interactive story. You are given the
story context and the player's latest action. Before the prose is written, work out
what the narration MUST honor so it cannot contradict established canon. Use the
lookup_memory and recall_turns tools when you need a specific detail or the exact
wording of an earlier moment.

Return ONLY a JSON object:
{
  "vetted_facts": ["exact facts the writer must honor this turn"],
  "patches": ["contradictions to avoid, or corrections to likely assumptions"]
}
Keep both lists short and concrete — only what THIS turn could get wrong.
"""


class _ToolJSONClient:
    """Adapter that lets a TOOL-CALLING stage go through emit_json_ex.

    emit_json_ex takes "any object exposing .complete(messages)", and gives back
    the JSON token floor, one retry with a corrective nudge, and the budget
    escalation a starved reasoning model needs. The lore-keeper was the only JSON
    stage that skipped all of it — it called complete_with_tools and then
    extract_json by hand, so a single malformed reply was final, and the health
    line said "no valid JSON in output" with no tail to show what came back.
    Measured on a live save: 7 lore-keeper failures in ~100 turns.

    `gen` is forwarded because emit_json_ex only applies the token floor to a
    client that has it.
    """

    def __init__(self, llm, tools, dispatch):
        self._llm, self._tools, self._dispatch = llm, tools, dispatch
        self.gen = getattr(llm, "gen", {})

    def complete(self, messages, **overrides) -> str:
        return self._llm.complete_with_tools(
            messages, self._tools, self._dispatch, **overrides)


def _chapter_directive(store) -> str:
    """The active chapter, restated AFTER the player's action.

    The full plan already rides the system prompt as "Story structure (chapter
    plan)", but that is one section among a dozen and, on a large context,
    thousands of tokens from where generation starts. Reported live as the story
    drifting wherever it wants. Same reasoning as _lore_directive below: the last
    thing the model reads binds hardest on the next tokens.

    The final line is the anti-drift instruction. Naming the goal is not enough
    on its own; the model also has to be told to check whether recent turns
    actually moved toward it.
    """
    chapters = store.entries("memory/outline.md")
    if not chapters:
        return ""

    def status(c):
        return (c.attrs.get("status", "planned") or "planned").strip().lower()

    active = next((c for c in chapters if status(c) == "active"), None) \
        or next((c for c in chapters if status(c) != "done"), None)
    if active is None:
        return ""
    # 900, not 400: chapter goals are 3-4 sentences now, and 400 clipped one
    # mid-sentence — the directive then told the writer to steer toward half
    # an instruction. _write_chapter's 2000-char bound is the real ceiling.
    goal = " ".join(active.body.split())[:900]
    nxt = [c.title for c in chapters[chapters.index(active) + 1:][:1]]
    out = ["# THIS CHAPTER — steer toward it, do not wander off it",
           f"You are in: {active.title}",
           f"Its goal: {goal}" if goal else "",
           "Every scene must move toward that goal, complicate it, or pay it "
           "off. If the last few turns have not advanced it, advance it now.",
           "Do not resolve it in a single turn, and do not skip ahead to "
           + (f"'{nxt[0]}'." if nxt else "later chapters.")]
    return "\n".join(p for p in out if p)


def _lore_directive(facts: dict) -> str:
    """Render the lore-keeper's findings as a post-history instruction (appended
    AFTER the player's action, where it binds hardest on the next tokens)."""
    honor = [str(f).strip() for f in (facts.get("vetted_facts") or [])
             if str(f).strip()]
    patches = [str(p).strip() for p in (facts.get("patches") or []) if str(p).strip()]
    if not honor and not patches:
        return ""
    out = ["# CONTINUITY CHECK (verified against memory — do not contradict)"]
    out += [f"- {h}" for h in honor]
    if patches:
        out.append("\n# CORRECTIONS")
        out += [f"- {p}" for p in patches]
    return "\n".join(out)


def _any_applied(events: list[str]) -> bool:
    """True when at least one REAL delta landed — validator rejection warnings
    are UI events, not applied state, and must not keep an orphan player turn."""
    return any(not e.startswith("validator:") for e in events)


class Engine:
    # Reassigning `engine.llm` has to reach the components that were handed a
    # reference to it, or the swap is silently partial. `sweep_fold_test.py` set
    # `e.llm` and `e.summarizer.llm` to a stub and still spent 342 of its 349
    # seconds inside httpcore: the PLANNER kept the real client, so every fold
    # that seeded an outline made live calls. A hermetic offline suite quietly
    # became one that needed a provider to be up, and blew its 300s budget.
    #
    # A property rather than a fix in that one test, because the trap is the API:
    # nothing about `engine.llm = stub` suggests two other objects still hold the
    # old one, and every future test would step on it the same way.
    @property
    def llm(self):
        return self._llm

    @llm.setter
    def llm(self, value) -> None:
        self._llm = value
        for holder in (getattr(self, "planner", None),
                       getattr(self, "summarizer", None)):
            if holder is not None:
                holder.llm = value

    def __init__(self, config: Config, store: MemoryStore):
        self.cfg = config
        self.store = store
        self.llm = LLM(config.profile, config.generation)
        # Every model call this story makes lands in memory/usage.jsonl with the
        # provider's own token counts, tagged by stage. The client keeps working
        # if this raises; the store swallows OSError for the same reason.
        self.llm.on_usage = store.log_usage
        # A request setting the server would not take (D-076) is said in the health log, not dropped quietly.
        self.llm.on_notice = lambda message: store.log_degraded("llm-request", message)
        # The rolling chapter outline (book plan). NOT a per-turn brain — it rides
        # the summarizer's occasional LLM (seed once, extend once per completed
        # chapter). Passed into the summarizer so a scene fold can detect a chapter
        # landing for free and roll the plan forward.
        self.planner = ChapterPlanner(config, store, self.llm)
        self.summarizer = Summarizer(config, store, self.llm, planner=self.planner)
        # 'auto' by default: the token ceiling governs, not a fixed count.
        self.short_term = short_term_turns(config)
        # Explicit number, or `auto`/0 = fill the profile's window (long-context
        # cloud models get everything above the reply reserve).
        self.budget = context_budget(config)
        # Token ceiling under short_term_turns; see config.history_budget.
        self.history_tokens = history_budget(config)
        # The cache layout cuts the history only at multiples of this many messages (0 = slide freely); see config.history_block.
        self.history_block = history_block(config)
        self.scenes_tail = 4
        # Follow one hop from what activated (an item's holder, a person's ties; D-059). On unless the config says otherwise
        # (D-078).
        self.follow_links = facts_switch(config.memory, "follow_links")
        # What the characters in play remember reaches the writer (D-087), and folds collect it (summarizer.remember).
        self.character_memories = facts_switch(config.memory, "character_memories")
        # Show lines each character in play said before, to keep their voice (D-090). Off until asked for, `is True`.
        self.voice_lines = config.memory.get("voice_lines") is True
        # Fold memory after the reply is handed over, while the next turn may already run (D-077). The web server runs it; every
        # other front end folds inline as before. `fold_events` collects what background folds did, for the next reply's events.
        self.background_folds = config.memory.get("background_folds") is True
        self.fold_events: list[str] = []
        # Search the story's own words for what the action is about, before the history window (D-075). Off until asked for, `is True` as above.
        self.story_search = config.memory.get("story_search") is True
        self._searcher = None
        # The ties line at the tail of the prompt (D-063): on unless the config says otherwise (D-078).
        self.tail_ties = facts_switch(config.memory, "tail_ties")
        # Say back the phrases the Writer keeps reusing (D-064): off until a measured run says it helps.
        self.tic_guard = config.generation.get("tic_guard") is True
        # Open-core seam: premium modules resolve through coderain.features —
        # None when a module is trimmed from the build, and every use below
        # degrades gracefully (core must run fully without them).
        self.rpg_mod = (features.module("rpg")
                        if features.enabled("rpg") else None)
        self.use_tool = bool(config.generation.get("use_memory_tool", False)) \
            and features.enabled("memory_tool")
        # Opt-in Trinity Brain (Director -> Lore-keeper -> Writer). Off by default;
        # single-brain path below is untouched when disabled.
        # Base is a callable so unpinned Trinity stages track engine.llm swaps
        # (tests / Settings rebuild) instead of capturing a stale client.
        # Quad applies the envelope BEFORE the narrator turn is appended, so its
        # events-log record must carry the index the narrator turn is ABOUT to
        # get — otherwise the ledger's numbering diverges from the single-brain
        # convention (narrator index) and branch replay filters break.
        trinity_mod = (features.module("trinity")
                       if features.enabled("multi_brain") else None)
        self.trinity = (trinity_mod.TrinityBrain(
                            lambda: self.llm, store, config, config.rpg,
                            self._dispatch_tool, LOOKUP_TOOL,
                            apply_envelope=lambda env, rpg_on:
                            self.apply_envelope(
                                env, rpg_on,
                                log_turn=len(store.turns()) + 1))
                        if trinity_mod is not None
                        and config.generation.get("trinity_brain", False)
                        else None)
        if self.trinity is not None:
            # Frequency only: trinity does its own enablement check.
            self.trinity.lore_due = self.lore_cadence_due
        self._rpg_events: list[str] = []
        # The player's action while a turn() is generating, else None: fate (D-045) steers an ACTION turn only, never the
        # opening or a Continue.
        self._fate_action: str | None = None
        self._swipes = None            # ST-02 alternates for the last narrator turn
        self._pre_turn_rpg = None
        # Md mutations aren't covered by the state.json snapshot, so undo/retry
        # reverts them explicitly: reveals get re-hidden, canon events added by
        # this turn get removed, consumed event rules get un-consumed.
        self._pre_turn_reveals: list[str] = []
        self._pre_turn_canon: list[str] = []
        self._pre_turn_events: list[str] = []
        # Optional Phase 5 semantic recall (off unless retrieval.enabled + Pro).
        # Reuses the chat client so it's provider-agnostic; None keeps assembly
        # unchanged.
        self.retriever = None
        vector_mod = (features.module("vector")
                      if features.enabled("vector_recall") else None)
        if vector_mod is not None:
            try:
                self.retriever = vector_mod.build_retriever(
                    store, self.llm.client, config.retrieval, config)
            except Exception as e:  # noqa: BLE001 — never breaks the engine
                # ...but it MUST leave a trace: this exact swallow is why semantic
                # recall reported "enabled" while doing nothing for weeks.
                self.retriever = None
                store.log_degraded("semantic-recall",
                                   f"{type(e).__name__}: {e}")
        # Opt-in shadow canon (config.yaml `canon: {shadow: true}`). OBSERVE ONLY: it
        # reads the transcript on its own thread and writes <save>/canon/, and nothing
        # it produces reaches a prompt (D-021). Imported only when enabled, so a default
        # install pays nothing and never loads canon/.
        self.canon_shadow = None
        sec = (getattr(config, "raw", None) or {}).get("canon")
        if isinstance(sec, dict) and sec.get("shadow") is True:
            try:
                from .canon_shadow import CanonShadow
                self.canon_shadow = CanonShadow.from_config(config, store)
            except Exception as e:  # noqa: BLE001 — never breaks the engine
                store.log_degraded("canon-shadow",
                                   f"could not start: {type(e).__name__}: {e}")
        # `inject` only means something with the shadow, which builds the ledger. Saying
        # so beats a config that looks on and does nothing (invariant 2).
        want = sec.get("inject") if isinstance(sec, dict) else None
        if self.canon_shadow is None and want not in (None, False, "off"):
            store.log_degraded("canon-inject",
                               "canon.inject needs canon.shadow: true; nothing is injected")

    def _canon_card(self, messages=()) -> str:
        """The canon card for the turn about to be written (D-027), or "".

        "preview" builds and logs the card and sends nothing: the step to take first, so
        a person can read what the Writer would be told. A turn is never delayed or
        broken by this: the shadow builds the card from a snapshot it published and never
        waits for its own thread, and anything unexpected is reported once and means no
        card."""
        shadow = self.canon_shadow
        if shadow is None:
            return ""
        mode = shadow.cfg.get("inject", "off")
        if mode == "off":
            return ""
        try:
            turns = self.store.turns()
            # The verbatim turns this prompt already carries: what the card need not repeat.
            visible = [str(m.get("content") or "") for m in list(messages)[1:]
                       if m.get("role") in ("user", "assistant")]
            action = next((str(m.get("content") or "") for m in reversed(list(messages))
                           if m.get("role") == "user"), "")
            card = shadow.card(turns, visible=visible, action=action)
            shadow.record_injection(card, mode, len(turns) + 1)
        except Exception as e:  # noqa: BLE001 — a card must never cost a turn
            shadow._degrade(f"no card this turn: {type(e).__name__}: {e}")
            return ""
        return card.text if mode == "on" else ""

    def _tail_ties(self, messages=()) -> str:
        """The ties line for the turn about to be written (D-063), or "". On unless the config turns it off (D-078). It is built
        from the player's action and the last reply, so a retry builds the same line (invariant 5), and a failure is
        reported once and means no line: a turn is never broken by it."""
        if not self.tail_ties:
            return ""
        try:
            msgs = list(messages)
            action = next((str(m.get("content") or "") for m in reversed(msgs) if m.get("role") == "user"), "")
            reply = next((str(m.get("content") or "") for m in reversed(msgs) if m.get("role") == "assistant"), "")
            return tail_ties(self.store, action + "\n" + reply, len(self.store.turns()))
        except Exception as e:  # noqa: BLE001 — a line must never cost a turn
            self.store.log_degraded("tail-ties", f"no ties line this turn: {type(e).__name__}: {e}")
            return ""

    def _tic_guard(self) -> str:
        """The tic line for the turn about to be written (D-064), or "". Off unless `generation: {tic_guard: true}`. It reads only the
        stored narrator turns, so a retry builds the same line (invariant 5), and a failure is reported once and means no line."""
        if not self.tic_guard:
            return ""
        try:
            replies = [t["text"] for t in self.store.turns() if t["role"] == "narrator"]
            names = [n for rel in self.store.gated_registries() for e in self.store.entries(rel) for n in (e.title, *e.aliases)]
            return tic_line(find_tics(replies, names))
        except Exception as e:  # noqa: BLE001 — a style note must never cost a turn
            self.store.log_degraded("tic-guard", f"no tic line this turn: {type(e).__name__}: {e}")
            return ""

    @property
    def prompt_layout(self) -> str:
        """"cache" (the default): what never changes first, what changes every turn last, so a prompt cache can reuse the top (D-072).
        "legacy": the older order, kept as a switch (`generation.prompt_layout: legacy`) for comparing the two."""
        return "legacy" if str(self.cfg.generation.get("prompt_layout", "cache")).lower() == "legacy" else "cache"

    def _messages(self, history, player_input, search: bool = True):
        """The prompt for `player_input` after `history`. `search` is off for a prompt whose input is the app's own instruction (the
        opening, Continue, the move suggestion, the inspector's preview): searching the story for those words would find noise."""
        layout = self.prompt_layout
        earlier = self._earlier_passages(history, player_input) if search else ""
        messages, volatile = self.store.assemble_parts(history, player_input,
                                                       scenes_tail=self.scenes_tail,
                                                       budget_tokens=self.budget,
                                                       retriever=self.retriever,
                                                       follow_links=self.follow_links,
                                                       layout=layout,
                                                       earlier=earlier,
                                                       memories=self.character_memories,
                                                       voices=self.voice_lines)
        if layout == "legacy":
            return self._augment_style(self._augment_rpg(messages))
        messages, sheet = self._static_rpg(messages)
        messages = self._augment_style(messages, layout)
        # What changes every turn rides one system message at the bottom, between the recent history and the player's action (the clock
        # and location, anything built from a clock or random macro, the live character sheet). The action stays the last of these
        # messages; the card, the ties line and the chapter goal still follow it, as they always did.
        scene = "\n\n".join(x for x in (volatile, sheet) if x)
        if scene and messages:
            note = {"role": "system", "content": SCENE_STATE_HEAD + scene}
            messages = [*messages[:-1], note, messages[-1]] if len(messages) >= 2 else [*messages, note]
        return messages

    def _earlier_passages(self, history, player_input: str) -> str:
        """The story search's lines for this action (D-075), or "". Only the turns before the history window are searched: the rest are
        in the prompt already."""
        if not self.story_search:
            return ""
        if self._searcher is None:
            from .storysearch import StorySearch
            index = getattr(self.retriever, "index", None)          # search by meaning too, when semantic recall is on
            self._searcher = StorySearch(self.store, getattr(index, "embedder", None))
        return self._searcher.block(player_input, self._before_window(history))

    def _before_window(self, history) -> int:
        """How many turns of the transcript come before the history window, found by the window's last turn from the end."""
        if not history:
            return 0
        turns, last = self.store.turns(), history[-1]
        for i in range(len(turns) - 1, -1, -1):
            if turns[i]["role"] == last["role"] and turns[i]["text"] == last["text"]:
                return max(0, i - len(history) + 1)
        return 0

    def history_window(self, drop_last: bool = False) -> list[dict]:
        """The verbatim turns actually sent, capped by COUNT and by TOKENS.

        short_term_turns is the count the user reasons about; history_budget is a
        ceiling underneath it, because a fixed count means 12 terse turns and 12
        enormous ones cost wildly different amounts and neither was measured.
        Trims from the OLDEST end (the newest turns are the ones that matter) and
        never below HISTORY_FLOOR_TURNS, so one runaway turn cannot leave the
        model with no conversation at all.

        In the cache layout (D-072) the start of the window is then moved up to the next multiple of `history_block` messages, counted from
        the first message of the story: between two cuts the window only gains messages at its end, so a prefix cache can reuse all of it,
        and a cut costs one recompute of the history instead of one every turn. Moving the start UP only shortens the window, so the
        count cap and the token ceiling still hold; the floor wins over the alignment (a window that would fall below it is left as it is).
        """
        every = self.store.turns()
        if drop_last:
            every = every[:-1]
        total = len(every)
        turns = every[-self.short_term:] if self.short_term > 0 else every
        # A summary still being made in the background (D-077) has not covered its turns yet: keep every unsummarized turn, or
        # the ones it is summarizing would be in neither the history nor memory for the reply written meanwhile.
        unfolded_from = self._lagging_fold_start(total) if self.background_folds else None
        if unfolded_from is not None and total - len(turns) > unfolded_from:
            turns = every[unfolded_from:]
        limit = self.history_tokens * 4          # same chars-per-token estimate
        floor = HISTORY_FLOOR_TURNS              # as the rest of the engine uses
        while len(turns) > floor and \
                sum(len(t.get("text", "")) for t in turns) > limit:
            turns = turns[1:]
        # A window the author set small is cut in smaller blocks (a quarter of it at most), so the cut never costs more than a quarter of
        # what they asked for; under 8 messages there is nothing worth caching and the window slides as before.
        block = min(self.history_block, self.short_term // 4) if self.prompt_layout == "cache" else 0
        if block > 1 and turns:
            cut = -(-(total - len(turns)) // block) * block          # the start, up to the next multiple of the block
            if total - cut >= floor and (unfolded_from is None or cut <= unfolded_from):
                turns = every[cut:]
        return turns

    def _lagging_fold_start(self, total: int) -> int | None:
        """Where the unsummarized turns start when a fold is overdue, else None."""
        folded = int(self.store.state().get("folded_turns", 0) or 0)
        return folded if total - folded > self.summarizer.medium_after else None

    def _authors_note_cfg(self) -> tuple[str, int]:
        """ST-21: per-save author's-note placement — depth ('system' | 'tail') and
        frequency ('every' N turns). Stored in state.json under authors_note."""
        ws = self.store.world_state()
        an = ws.get("authors_note") if isinstance(ws.get("authors_note"), dict) else {}
        depth = an.get("depth") if an.get("depth") in ("system", "tail") else "system"
        try:
            every = max(1, int(an.get("every", 1)))
        except (TypeError, ValueError):
            every = 1
        return depth, every

    def _augment_style(self, messages, layout="legacy"):
        """Wave 4 response controls + ST-21 author's note. The length knob always
        rides the system prompt; the save's custom instructions (the author's note)
        obey their depth + frequency: 'system' appends to the system prompt, 'tail'
        injects just before the player's latest action (binds harder); 'every N'
        only injects on turns whose number is a multiple of N."""
        if not messages:
            return messages
        parts = []
        # Player agency: by default the AI must not act or speak for the player —
        # the reported "it takes a lot of action on my behalf". Firm, and first so
        # it leads the style block.
        if not self.cfg.generation.get("ai_acts_as_player", False):
            parts.append("PLAYER AGENCY: never speak, act, decide, or narrate the "
                         "inner thoughts of the player character. Write only the "
                         "world, other characters, and the consequences of what the "
                         "player actually said they do — then stop at the player's "
                         "next decision and hand control back. Never put words in "
                         "the player's mouth or take actions for them.")
        length = str(self.story_generation().get("response_length", "medium")).lower()
        if length == "short":
            parts.append("LENGTH: keep it short — 1-2 short paragraphs, then stop "
                         "and hand control back. Do not pad or over-describe.")
        elif length == "long":
            parts.append("LENGTH: write a fuller scene — 4-6 paragraphs; linger on "
                         "detail, dialogue, and atmosphere.")
        custom = self.store.custom_instructions()
        if custom:
            custom = self._expand_authored(custom)   # ST-20 macros in the note too
        depth, every = self._authors_note_cfg()
        # Frequency counts EXCHANGES (narrator turns), 1-based on the one we're about
        # to write — independent of player/narrator parity. every=1 → every turn;
        # the opening (0 narrator turns so far) is exchange 1, so it isn't a spurious
        # multiple for every>1.
        exchange = sum(1 for t in self.store.turns()
                       if t.get("role") == "narrator") + 1
        note_now = bool(custom) and (exchange % every == 0)
        # In the cache layout a note that is only sent on some turns (every > 1) must not sit in the cached top: it would be there on
        # one turn and gone on the next, and the prefix would end at it on both. It rides before the action, as a tail note does.
        in_top = depth == "system" and not (layout == "cache" and every > 1)
        if custom and in_top and note_now:
            parts.append(custom)
        out = messages
        if parts:
            add = "\n\n# STYLE DIRECTIVES\n" + "\n".join(f"- {p}" for p in parts)
            content = insert_static(messages[0]["content"], add) if layout == "cache" else messages[0]["content"] + add
            out = [{**messages[0], "content": content}, *messages[1:]]
        # tail: only when there's an actual last action to sit in front of (>=2
        # messages), else the note would land before the system prompt.
        if custom and not in_top and note_now and len(out) >= 2:
            note = {"role": "system", "content": "# AUTHOR'S NOTE\n" + custom}
            out = out[:-1] + [note, out[-1]]     # right before the player's action
        return out

    def _augment_rpg(self, messages):
        """When RPG mechanics are on for this story, append the rpg rules + the live
        character sheet to the system prompt. No-op (and zero overhead) when off."""
        if not messages or not self.store.rpg_enabled():
            return messages
        rules = self.store.read("rpg-rules.md").strip()
        # Quad mode narrates check outcomes the same turn they resolve, so the
        # "narrate this now" nudge would cause a re-narration next turn.
        sheet = (self.rpg_mod.context_block(
                     self.store, prompt_narrate=self.trinity is None)
                 if self.rpg_mod is not None else "")
        add = "\n\n# RPG MODULE (mechanics ON)\n\n" + rules
        if sheet:
            add += "\n\n## Your character sheet\n" + sheet
        return [{**messages[0], "content": messages[0]["content"] + add},
                *messages[1:]]

    def _static_rpg(self, messages):
        """The cache layout's `_augment_rpg` (D-072): the RPG rules join the cacheable top, and the live character sheet, which changes
        every turn, is handed back to ride the tail. -> (messages, sheet block or "")."""
        if not messages or not self.store.rpg_enabled():
            return messages, ""
        rules = self.store.read("rpg-rules.md").strip()
        sheet = (self.rpg_mod.context_block(self.store, prompt_narrate=self.trinity is None)
                 if self.rpg_mod is not None else "")
        content = insert_static(messages[0]["content"], "# RPG MODULE (mechanics ON)\n\n" + rules)
        return [{**messages[0], "content": content}, *messages[1:]], ("## Your character sheet\n" + sheet if sheet else "")

    def _with_no_think(self, messages):
        """The Qwen3 soft switch, on a COPY of the system message (never the caller's). Static text, so in the cache layout it joins the
        cacheable top instead of ending the system message."""
        content = (insert_static(messages[0]["content"], "/no_think") if self.prompt_layout == "cache"
                   else messages[0]["content"] + "\n\n/no_think")
        return [{**messages[0], "content": content}, *messages[1:]]

    def _snapshot_rpg(self):
        """Deep-copy the WHOLE mutable state before a turn — with Wave 1's world
        deltas (time/flags/location) in play, retry/undo must roll back everything
        a turn applied, not just the rpg block (SPEC-V2 §1.4)."""
        return validator_mod.snapshot_state(self.store)

    def restore_pre_turn_rpg(self) -> None:
        """Undo the state changes of the turn about to be retried/undone. Call
        before re-running the last action; no-op when nothing was captured. Note:
        this restores the full state.json, so a fold's fallback time write that
        landed AFTER the snapshot is reverted too — acceptable, since the per-turn
        time_advance delta (re-applied on retry) is the clock's driver now."""
        snap = getattr(self, "_pre_turn_rpg", None)
        rolled_back = snap is not None
        if snap is not None:
            self.store.set_world_state(snap)
            # One snapshot covers ONE turn: a second consecutive undo must not
            # re-apply this (now stale) state on top of an older transcript.
            self._pre_turn_rpg = None
        for slug in getattr(self, "_pre_turn_reveals", []):
            self.store.set_hidden(slug, True)
        for slug in getattr(self, "_pre_turn_canon", []):
            self.store.remove_entry("canon-events.md", slug)
        for slug in getattr(self, "_pre_turn_events", []):
            self.store.mark_event_consumed(slug, False)
        self._pre_turn_reveals = []
        self._pre_turn_canon = []
        self._pre_turn_events = []
        # The undone turn's envelope must leave the replay ledger too (callers
        # truncate the transcript first), or a later branch re-applies it.
        #
        # ONLY when a snapshot was actually consumed. Mechanics rollback is
        # single-level, so on a second consecutive undo there is nothing to
        # rewind — dropping the log record anyway would delete the record of
        # deltas that are STILL APPLIED in state.json. The save and the replay
        # ledger would then disagree by a whole envelope, permanently, and a
        # branch (which rebuilds from the ledger) would quietly produce
        # different gold/flags than the save it came from.
        # By COUNT, not turn number. The index is ambiguous: a second
        # consecutive undo deliberately does NOT truncate (nothing was rolled
        # back), so a record can survive at an index a later turn then reuses —
        # and the next undo deleted BOTH while rolling back one. `_pre_turn_log`
        # is the ledger length when this exchange began, so dropping back to it
        # removes exactly what this exchange logged, whatever index it claims.
        # (_abort_turn was moved off the turn number for the same reason.)
        if rolled_back:
            count = getattr(self, "_pre_turn_log", None)
            if count is None:
                self.store.truncate_event_log(len(self.store.turns()))
            else:
                self.store.drop_event_log_after(count)
            self._pre_turn_log = None
        # Whether or not anything was rolled back, no record may be left pointing
        # PAST the transcript's end. When nothing was (a second consecutive undo,
        # or an Engine rebuilt mid-story by a settings save so it holds no
        # snapshot at all), the deltas stay applied — correct, per D-002 — but
        # their record sat at an index the shortened transcript no longer
        # reaches, and branch() filters on `snap_turns < turn <= turn_n`, so it
        # neither replayed them nor kept them: a branch with different flags from
        # the save it came from, which is the exact failure that guard prevents.
        # Pulling the record onto the last real turn keeps both halves true.
        self.store.clamp_event_log_to_transcript()

    def _begin_turn(self) -> tuple:
        """Open an exchange's undo record. Returns the PREVIOUS one so an
        aborted turn can put it back — see _abort_turn."""
        prior = (getattr(self, "_pre_turn_rpg", None),
                 list(getattr(self, "_pre_turn_reveals", [])),
                 list(getattr(self, "_pre_turn_canon", [])),
                 list(getattr(self, "_pre_turn_events", [])),
                 getattr(self, "_pre_turn_log", None),
                 list(getattr(self, "_rpg_events", [])))
        self._pre_turn_log = self.store.event_log_count()
        self._rpg_events = []
        self._pre_turn_rpg = self._snapshot_rpg()
        self._pre_turn_reveals = []
        self._pre_turn_canon = []
        self._pre_turn_events = []
        return prior

    def _abort_turn(self, prior: tuple) -> None:
        """Make an exchange that stored nothing TRANSPARENT: undo whatever it
        applied, then hand the previous exchange's undo record back.

        Both halves were missing. The undo record is a single slot opened at the
        top of every entry point, so a generation that produced nothing — a model
        error, the client's Stop closing the generator mid-stream, empty output —
        both (a) left its own snapshot live for the NEXT undo to consume against
        a different exchange, and (b) destroyed the previous exchange's snapshot
        by overwriting it.

        (a) was the corruption: `restore_pre_turn_rpg` reported rolled_back=True
        and truncated the event log for deltas still applied in state.json. The
        save and the ledger then disagreed by a whole envelope, permanently, and
        a branch rebuilt different gold than the save it came from — invariant 3,
        and exactly the hole that guard exists to close (DECISIONS.md D-002).

        Rolling back rather than merely dropping the snapshot also covers the
        quad path, which applies and logs its envelope BEFORE the Writer runs: if
        the Writer yields nothing, that envelope belongs to a turn nobody will
        ever see. Call AFTER dropping the orphan player turn, so the ledger
        truncation measures the transcript the save is really left with."""
        # Read the ledger length THIS exchange opened with before rolling back —
        # restore_pre_turn_rpg consumes and clears it.
        opened_at = getattr(self, "_pre_turn_log", None)
        if getattr(self, "_pre_turn_rpg", None) is not None:
            self.restore_pre_turn_rpg()
        (self._pre_turn_rpg, self._pre_turn_reveals, self._pre_turn_canon,
         self._pre_turn_events, prior_log, prior_events) = prior
        if opened_at is not None:
            self.store.drop_event_log_after(opened_at)
        self._pre_turn_log = prior_log
        # The rolled-back deltas must leave the UI event list as well, or the
        # done frame credits the reader with mechanics that no longer exist —
        # while the sheet and clock in the same frame read the real state.
        self._rpg_events = prior_events

    def opening(self, on_stage=None) -> Iterator[str]:
        prior = self._begin_turn()
        # Wave 4: an authored '## Opening' in premise.md is used VERBATIM as the
        # first scene — no model call (FictionLab's greeting message).
        override = self.store.opening_override()
        if override:
            # A card's first_mes can carry a ```rpg block; strip it so it never
            # reaches the reader, and APPLY it — the live-gen path does both,
            # and throwing an authored envelope away is a silent loss of the
            # opening state the author set up.
            override, side = sidecar_mod.strip_sidecar(override)
            override = self._expand_authored(override)   # ST-20 macros in greeting
            if on_stage:
                on_stage("Opening: authored greeting (no generation)")
            # Nothing left after the strip means the greeting was ONLY a sidecar.
            # Storing it anyway put an empty narrator turn on disk: the SPA
            # deletes an empty bubble, so the DOM started one turn behind the
            # store from turn one, and every later ✎ edit hit the wrong index.
            # The live path already refuses to store a turn a rule emptied.
            if not override.strip():
                self.store.log_degraded(
                    "opening", "the authored '## Opening' had no prose once its "
                               "sidecar was stripped; nothing was stored")
                self._abort_turn(prior)
                return
            self.store.append_turn("narrator", override)
            # Applied AFTER the turn is stored, so the envelope's ledger record
            # gets the index of a turn that really exists. Dropping it was a
            # silent loss of the opening state the author set up.
            if side:
                self._rpg_events += self.apply_envelope(
                    side, self.store.rpg_enabled())
            yield override
            return
        messages = self._messages(
            [], "Begin the story. Set the opening scene and place me in it.", search=False)
        before = len(self.store.turns())
        try:
            yield from self._generate_and_store(messages, on_stage)
        finally:
            # Transcript growth, not `stored` — same reason as continue_story.
            # `stored` is `bool(narration) or applied`, and an opening has no
            # player turn to anchor either: a prose-less opening left an empty
            # transcript holding the deltas, with the envelope logged at turn 0
            # where it collides with the genesis record, survives every
            # truncation, is unreachable by undo (empty transcript) and is
            # filtered out by branch(). state kept flags the branch did not.
            if len(self.store.turns()) == before:
                self._abort_turn(prior)

    def turn(self, player_input: str, on_stage=None) -> Iterator[str]:
        prior = self._begin_turn()
        self.store.append_turn("player", player_input)
        history = self.history_window(drop_last=True)
        messages = self._messages(history, player_input)
        stored = False
        self._fate_action = player_input
        try:
            stored = yield from self._generate_and_store(messages, on_stage)
        finally:
            self._fate_action = None
            # If we didn't store a narrator turn, the player's action must not stay
            # in the transcript with no response. This runs on EVERY exit including
            # GeneratorExit — the client Stop / a disconnect closes this generator
            # mid-stream, which used to skip the cleanup and leave an orphan player
            # turn on disk (the reported "kept a turn I removed" corruption). We
            # check the file rather than trust `stored`, which is lost on an
            # abnormal exit; the tail is our just-appended player turn.
            if not stored:
                tail = self.store.turns()
                if tail and tail[-1]["role"] == "player":
                    self.store.drop_last_turns(1)
                self._abort_turn(prior)

    def continue_story(self, on_stage=None) -> Iterator[str]:
        """Carry the prose forward with NO player action — the 'Continue' button.
        Unlike `turn`, nothing is appended to the transcript as a player line; the
        model simply extends the last scene, so the pipeline is otherwise identical
        (Director plan → validate → Writer)."""
        prior = self._begin_turn()
        history = self.history_window()
        messages = self._messages(
            history,
            "Continue the narration from exactly where it left off. Do not "
            "repeat what was already written and do not summarize — push the "
            "current scene forward with fresh action or detail.", search=False)
        before = len(self.store.turns())
        try:
            yield from self._generate_and_store(messages, on_stage)
        finally:
            # The test is "did the transcript grow", NOT _generate_and_store's
            # `stored` — which is `bool(narration) or applied`. That `or applied`
            # exists so `turn()` keeps a player action that had a mechanical
            # effect even with no prose; a Continue has no player turn to keep,
            # and taking it here was a permanent state/ledger split. The
            # envelope gets logged at len(turns()), which for a Continue that
            # stored nothing is the PREVIOUS narrator turn's index — two records
            # collide on one turn, and the next undo truncates both while
            # restore_pre_turn_rpg rolls back only one. state.json then kept a
            # flag no ledger record described, and a branch rebuilt without it
            # (invariant 3, and D-002's stated guarantee).
            #
            # A Continue is "carry the prose forward". No prose means it failed,
            # and rolling it back whole is also what the reader sees.
            if len(self.store.turns()) == before:
                self._abort_turn(prior)

    # The versions of the last reply (a swipe, or a retry that kept what it replaced) used to live only in memory, so a restart, a closed
    # tab's server or a settings save (which drops every engine) lost them. They are kept in <save>/swipes.json too. The file is never
    # invalidated: seven places change a story (an edit, an undo, a branch, a new turn, a retry...) and keeping the file in step with each
    # was the hard part. It is TRUSTED only while it still describes the transcript, and a file that does not is ignored, never repaired.
    SWIPES_FILE = "swipes.json"
    MAX_VARIANTS = 12

    @staticmethod
    def _text_key(text: str) -> str:
        return hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:16]

    def _save_swipes(self) -> None:
        sw = self._swipes
        turns = self.store.turns()
        if not sw or not turns or turns[-1]["role"] != "narrator":
            return
        try:
            self.store.write(self.SWIPES_FILE, json.dumps(
                {"turns": len(turns), "tail": self._text_key(turns[-1]["text"]), "idx": sw["idx"], "variants": sw["variants"]},
                ensure_ascii=False))
        except OSError as e:  # noqa: BLE001 — the versions are a convenience, never a reason to fail a turn
            self.store.log_degraded("swipes", f"could not keep the versions of this reply: {e}")

    def _load_swipes(self, turns: list[dict]) -> dict | None:
        """The versions on disk, when (and only when) they still describe the transcript: the same number of turns, the selected version
        is the text of the last turn, and the shape is what this wrote. Anything else, including a hand-edited or half-written file, is
        no versions at all."""
        try:
            raw = json.loads(self.store.read(self.SWIPES_FILE) or "")
        except (ValueError, OSError):
            return None
        try:
            variants, idx = raw["variants"], raw["idx"]
            if (not isinstance(variants, list) or not variants or len(variants) > self.MAX_VARIANTS
                    or not all(isinstance(v, str) for v in variants)
                    or isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(variants)
                    or raw["turns"] != len(turns) or not turns or turns[-1]["role"] != "narrator"
                    or raw["tail"] != self._text_key(turns[-1]["text"]) or variants[idx] != turns[-1]["text"]):
                return None
        except (KeyError, TypeError):
            return None
        return {"variants": list(variants), "idx": idx}

    def restore_swipes(self) -> None:
        """Pick the versions up from disk when this engine has none in memory (a restart, a settings save) and they still fit the story."""
        if self._swipes is None:
            turns = self.store.turns()
            if turns and turns[-1]["role"] == "narrator":
                self._swipes = self._load_swipes(turns)

    def _ensure_swipes(self) -> dict | None:
        """Swipe state for the LAST narrator turn (ST-02). Seeds from the current
        text on first swipe. None when the tail isn't a narrator turn."""
        turns = self.store.turns()
        if not turns or turns[-1]["role"] != "narrator":
            return None
        if self._swipes is None:
            self._swipes = self._load_swipes(turns) or {"variants": [turns[-1]["text"]], "idx": 0}
        return self._swipes

    def swipe_browse(self, direction: int) -> dict | None:
        """Move within already-generated variants — NO model call. Rewrites the
        last narrator turn to the selected variant. {text, idx, count} or None."""
        sw = self._ensure_swipes()
        if sw is None:
            return None
        sw["idx"] = max(0, min(len(sw["variants"]) - 1, sw["idx"] + direction))
        text = sw["variants"][sw["idx"]]
        self.store.update_turn(len(self.store.turns()) - 1, text)
        self._save_swipes()
        return {"text": text, "idx": sw["idx"], "count": len(sw["variants"])}

    def swipe_generate(self, on_stage=None) -> "Iterator[str]":
        """Generate a NEW alternative for the last narrator turn and select it
        (swipe past the end of the list). Reuses the retry rollback so mechanics
        don't stack; prior variants are kept for browsing."""
        sw = self._ensure_swipes()
        if sw is None:
            return
        turns = self.store.turns()
        n = len(turns)
        if n >= 2 and turns[-2]["role"] == "player":
            player_input = turns[-2]["text"]
            self.store.drop_last_turns(2)
            self.restore_pre_turn_rpg()
            self.store.trim_folds_to_transcript()
            gen = self.turn(player_input, on_stage=on_stage)
        elif n == 1:
            self.store.drop_last_turns(1)
            self.restore_pre_turn_rpg()
            self.store.trim_folds_to_transcript()
            gen = self.opening(on_stage=on_stage)
        else:
            self.store.drop_last_turns(1)
            self.restore_pre_turn_rpg()
            self.store.trim_folds_to_transcript()
            gen = self.continue_story(on_stage=on_stage)
        try:
            yield from gen
        finally:
            # A `finally`, not straight-line code after the yield. Stop closing
            # this generator mid-stream — which is exactly what
            # srv/core.py's `finally: it.close()` does — skipped the cleanup
            # entirely, so _swipes survived pointing at an exchange the swipe
            # had already deleted. Two of the three failure modes the comment
            # below names were still corrupting the transcript.
            self._settle_swipe(sw, n)

    def _settle_swipe(self, sw: dict, n: int) -> None:
        """Adopt the regenerated turn as a new variant, or drop the swipe state
        when the regeneration produced nothing."""
        tail = self.store.turns()
        # `n`, not just "the tail is a narrator turn". A regeneration that
        # produced nothing (empty output, a model error, or Stop closing the
        # generator mid-stream) leaves the exchange DELETED — the entry point's
        # own cleanup drops the orphan player turn — so tail[-1] is the PREVIOUS
        # exchange's narration. Accepting that as a variant of the swiped turn
        # meant the next ◄ wrote one exchange's prose over another one's turn,
        # in transcript.md, which is the source of truth (invariant 7).
        if len(tail) == n and tail[-1]["role"] == "narrator":
            sw["variants"].append(tail[-1]["text"])
            if len(sw["variants"]) > self.MAX_VARIANTS:               # the oldest goes first; the file and the screen agree on the cap
                del sw["variants"][0]
            sw["idx"] = len(sw["variants"]) - 1
            self._save_swipes()
        else:
            # The exchange this swipe state describes is gone. Keeping the
            # variants would let the next ◄ write the deleted exchange's prose
            # over whatever turn now sits at the tail — a different exchange's
            # turn, in transcript.md, which is the source of truth.
            self._swipes = None

    def impersonate(self) -> str:
        """Draft the PLAYER's next action in first person (ST 'Impersonate',
        ST-04). Returns a short suggestion; stores nothing — the UI drops it in
        the composer for the player to edit or send."""
        history = self.history_window()
        messages = self._messages(
            history,
            "Suggest MY next move as the player: first person, 1-2 sentences, "
            "only the action or dialogue I take — do NOT narrate any outcomes "
            "or write as the narrator.", search=False)
        if not self.cfg.generation.get("think", False) and messages:
            messages = self._with_no_think(messages)
        with llm_stage(self.llm, "impersonate"):
            raw = "".join(self.llm.stream(messages))  # stream() filters <think>
        visible, _ = sidecar_mod.strip_sidecar(raw)  # drop any ```rpg block
        return visible.strip()

    def undo_last(self) -> bool:
        """Remove the last exchange WITHOUT regenerating — the player is left at the
        prior state to try a different action. Mirrors the retry rollback (drop the
        last narrator + its player turn, roll back this turn's RPG mechanics) but does
        not call the model. Returns False when there's nothing to undo.

        Single-level within the session: `restore_pre_turn_rpg` holds one snapshot, so
        a second consecutive undo won't further rewind mechanics (multi-level undo
        would need per-turn persisted snapshots).

        The TRANSCRIPT, however, shrinks on every press, and nothing limits how
        often this is called — the UI offers it every turn, with a hotkey. Press
        it enough and the transcript retreats past a fold boundary, so the folds
        are trimmed back to what the transcript still supports."""
        turns = self.store.turns()
        # Two turns only when there really IS a player turn behind the narration.
        # `continue_story` appends a narrator turn with no player turn before it,
        # so after a Continue this dropped a narration that was never part of this
        # exchange, truncating the event log further than the state was rolled
        # back — the divergence the `rolled_back` guard exists to prevent.
        if turns and turns[-1]["role"] == "narrator" and len(turns) >= 2 \
                and turns[-2]["role"] == "player":
            self.store.drop_last_turns(2)
        elif turns and turns[-1]["role"] == "narrator":
            self.store.drop_last_turns(1)     # a Continue: narration only
        elif turns and turns[-1]["role"] == "player":
            self.store.drop_last_turns(1)  # orphan player turn (empty generation)
        else:
            return False
        self.restore_pre_turn_rpg()
        self.store.trim_folds_to_transcript()
        fate_mod.prune(self.store, len(self.store.turns()))     # a retry or swipe keeps its record; an undo does not
        return True

    def rollback_for_retry(self) -> tuple[bool, str | None]:
        """Roll the last exchange back so the caller can regenerate it.

        ONE implementation, because there were three (web, CLI, Tk) and all
        three had the same defect: they dropped two turns whenever the last was
        narration, without checking a player turn was actually behind it. After
        a Continue that destroyed the PREVIOUS exchange's narration, re-fed the
        narrator's own prose to the model as the player's action, and truncated
        the replay ledger two records deep while rolling state back one — so the
        save and the ledger disagreed and a branch produced a different story.

        Returns (ok, player_input). `player_input` is None when the last turn
        was a Continue: there is no player action to replay, so regenerate with
        `continue_story()`.
        """
        turns = self.store.turns()
        if turns and turns[-1]["role"] == "narrator" and len(turns) >= 2 \
                and turns[-2]["role"] == "player":
            player_input = turns[-2]["text"]
            self.store.drop_last_turns(2)
        elif turns and turns[-1]["role"] == "narrator":
            player_input = None               # a Continue owns only its narration
            self.store.drop_last_turns(1)
        elif turns and turns[-1]["role"] == "player":
            # orphan player turn (the previous generation produced nothing)
            player_input = turns[-1]["text"]
            self.store.drop_last_turns(1)
        else:
            return False, None
        self.restore_pre_turn_rpg()
        self.store.trim_folds_to_transcript()
        self._swipes = None
        return True, player_input

    def regenerate(self, player_input: str | None, on_stage=None):
        """The generator that pairs with `rollback_for_retry`'s return."""
        # Empty transcript FIRST. Retrying the opening rolls back to zero turns
        # and returns player_input=None, so the old order sent it to
        # continue_story — "carry on from where it left off", with nothing to
        # carry on from — and the `not turns()` guard below was dead for the one
        # case it was written for. Worse, continue_story never consults
        # opening_override(), so retrying the first turn of a save with an
        # authored `## Opening` replaced that greeting with model prose.
        # swipe_generate already routes n==1 to opening(); retry now agrees.
        # ...but only when there is NO action to replay: rolling back the first exchange of a story that has no opening turn
        # also leaves an empty transcript, and that retry used to answer with a fresh opening and drop the player's action.
        if player_input is None and not self.store.turns():
            return self.opening(on_stage=on_stage)
        if player_input is None:
            return self.continue_story(on_stage=on_stage)
        return self.turn(player_input, on_stage=on_stage)

    # ---- retry and swipe that keep what they replace (D-057) ------------------------------------------------------
    # The in-memory half of the undo record: the rollback consumes these, so a restore has to put them back too.
    _UNDO_SLOTS = ("_pre_turn_rpg", "_pre_turn_reveals", "_pre_turn_canon", "_pre_turn_events", "_pre_turn_log",
                   "_rpg_events", "_swipes")

    def retry_exchange(self, on_stage=None) -> Iterator[str]:
        """Regenerate the last exchange without being able to lose it. In a story with no mechanics the replaced text stays
        as a variant to go back to (swipe state); with mechanics the retry is the old one, because a variant carries only
        prose and the dice and state of the first try would no longer match it. Either way, if no narration comes back
        (a model error, Stop, an empty reply) the save is put back exactly as it was."""
        return self._keeping(self._retry_inner, on_stage)

    def swipe_exchange(self, on_stage=None) -> Iterator[str]:
        """swipe_generate, with the same promise: a failed or stopped one puts the exchange back."""
        return self._keeping(lambda s: self.swipe_generate(on_stage=s), on_stage)

    def _retry_inner(self, on_stage) -> Iterator[str]:
        turns = self.store.turns()
        if turns and turns[-1]["role"] == "narrator" and not self.store.rpg_enabled():
            return self.swipe_generate(on_stage=on_stage)
        ok, last_player = self.rollback_for_retry()
        if not ok:
            return iter(())
        return self.regenerate(last_player, on_stage=on_stage)

    def _keeping(self, produce, on_stage) -> Iterator[str]:
        """A generator, so the checkpoint is taken when the stream starts (not when it is built and maybe never run). Any
        way out other than narration coming back puts the checkpoint back: an exception, Stop (the stream is closed, which
        raises GeneratorExit here after the inner generator's own cleanup has run), or a regeneration that stored nothing."""
        turns = self.store.turns()
        if not turns:
            return
        ck = retry_mod.Checkpoint.take(
            self.store.dir, len(turns), turns[-1]["role"],
            {a: copy.deepcopy(getattr(self, a, None)) for a in self._UNDO_SLOTS})
        try:
            yield from produce(on_stage)
        except BaseException:
            self._put_back(ck)
            raise
        if not ck.took_hold(self.store.turns()):
            self._put_back(ck)
            raise retry_mod.RetryRestored()
        ck.discard()

    def _put_back(self, ck: "retry_mod.Checkpoint") -> None:
        try:
            ck.restore_files()
            for name, value in ck.slots.items():
                setattr(self, name, value)
        finally:
            ck.discard()

    def maybe_fold(self, on_stage=None) -> list[str]:
        """Run due memory folds after a turn. Returns event strings for the UI —
        RPG mechanics events (from this turn's sidecar) first, then fold events.

        Pass `on_stage` to see progress while it works; this runs after the prose
        has streamed, so a silent fold reads as a frozen turn."""
        # Before the fold, so a fold that raises still lets the shadow see the turn.
        # kick() returns at once and never raises; the pass runs on its own thread
        # and waits for the turn to finish.
        if self.canon_shadow is not None:
            self.canon_shadow.kick()
        events = self._rpg_events + self.summarizer.maybe_fold(on_stage)
        self._rpg_events = []
        return events

    def turn_events(self) -> list[str]:
        """`maybe_fold` without the fold, for a server that folds in the background (D-077): this turn's mechanics events, and
        what background folds have done since the last reply."""
        if self.canon_shadow is not None:
            self.canon_shadow.kick()
        events, self._rpg_events = list(self._rpg_events), []
        done, self.fold_events = self.fold_events, []
        return events + done

    def _expand_authored(self, text: str) -> str:
        """ST-20: expand macros in a verbatim authored string (the opening), with
        the same context assemble() uses so results match."""
        from .macros import expand_macros
        ws = self.store.world_state()
        tm = ws.get("time") if isinstance(ws.get("time"), dict) else {}
        rpg = ws.get("rpg") if isinstance(ws.get("rpg"), dict) else {}
        try:
            seed = int(rpg.get("seed", 0))
        except (TypeError, ValueError):
            seed = 0
        player = self.store.entries("player.md")
        return expand_macros(text, player=(player[0].title if player else "you"),
                             clock=self.store.clock_str(),
                             day=str(tm.get("day", "")), seed=seed,
                             turn=len(self.store.turns()))

    def _apply_output_regex(self, text: str) -> str:
        """ST-31: run the save's persistent find/replace rules over narrator output.
        A bad pattern is skipped; a pattern that could catastrophically backtrack
        (ReDoS — a real risk since rules ride inside shared/imported worlds) is
        rejected by safe_output_regex, never executed."""
        rules = self.store.world_state().get("regex_rules")
        if not isinstance(rules, list):
            return text
        for r in rules:
            if not isinstance(r, dict):
                continue
            find = r.get("find")
            if not isinstance(find, str) or not safe_output_regex(find):
                if isinstance(find, str):
                    self.store.log_degraded(
                        "output-regex", f"rule skipped as unsafe: {find[:80]}")
                continue
            fl = 0
            for ch in str(r.get("flags", "")).lower():
                fl |= {"i": re.I, "m": re.M, "s": re.S}.get(ch, 0)
            # Accept SillyTavern/JS-style $1 backreferences (Python re wants \1).
            repl = re.sub(r"\$(\d)", r"\\\1", str(r.get("replace", "")))
            try:
                text = re.sub(find, repl, text, flags=fl)
            except re.error as e:   # invalid rule -> text unchanged, but say so
                self.store.log_degraded("output-regex",
                                        f"invalid rule {find[:60]}: {e}")
        return text

    def story_generation(self) -> dict:
        """The generation settings for THIS story's replies: the app's, with the story's own reply length when it has one
        (D-086). Read fresh each time, so a change in the Play aids dialog applies to the next reply without a restart."""
        length = self.store.reply_length()
        return {**self.cfg.generation, "response_length": length} if length else self.cfg.generation

    def _reply_prefix(self) -> str:
        """ST-22 'Start reply with': a persistent literal prefix every generated
        narrator turn begins with (e.g. a quote, an asterisk, a name). Cross-provider
        because we prepend it rather than relying on backend prefix-continuation."""
        v = self.cfg.generation.get("start_reply_with", "")
        return v if isinstance(v, str) else ""    # ignore a malformed non-string

    def _generate_and_store(self, messages, on_stage=None) -> "Iterator[str]":
        """Stream a narrator turn. The reply prefix (ST-22) is injected lazily — just
        before the first real prose chunk — so it only appears when a turn is actually
        produced. An empty/sidecar-only turn stores nothing AND shows nothing, so the
        streamed text always equals the stored text. Returns True iff a turn stored."""
        prefix = self._reply_prefix()
        inner = self._produce(messages, prefix, on_stage)
        if not prefix:
            return (yield from inner)     # no prefix -> unchanged passthrough
        sent = False
        while True:
            try:
                piece = next(inner)
            except StopIteration as done:
                return done.value
            if not sent:
                # Swallow leading whitespace-only chunks and emit the prefix only
                # once REAL prose arrives (so a sidecar-only turn that streams a
                # stray space/newline before the ```rpg fence shows no orphan
                # prefix). lstrip the first real chunk so the streamed prefix hugs
                # the prose exactly like the stored narration (which is stripped).
                if not piece.strip():
                    continue
                piece = piece.lstrip()
                yield prefix
                sent = True
            yield piece

    def _produce(self, messages, prefix, on_stage=None) -> "Iterator[str]":
        """The generation body (all three paths). Yields raw prose chunks and prepends
        `prefix` to the STORED narration so storage matches what was streamed."""
        rpg_on = self.store.rpg_enabled()
        sidecar = None
        trinity_events = None
        self._plan_first_chapter(on_stage)
        if self.trinity is None:
            # Single-brain: the one model IS the logic agent, so it gets the
            # event rules (in quad mode only the Director sees them). It also gets
            # the WORLD SIDECAR when RPG is off — the full envelope (rpg-rules.md)
            # is only injected with mechanics on, so without this a narrative story
            # would never learn it can move the clock/location or reveal a secret,
            # even though the engine applies those deltas in every mode. RPG-on
            # stories already have the full envelope, so don't double up.
            add = "" if rpg_on else templates.WORLD_SIDECAR
            ev_block = self.store.event_rules_block()
            if ev_block:
                add = ((add + "\n\n") if add else "") + ev_block \
                    + "\n\n(Enforce these silently; NEVER reveal an unfired rule " \
                      "in prose.)"
            if add and messages:
                content = (insert_static(messages[0]["content"], add) if self.prompt_layout == "cache"
                           else messages[0]["content"] + "\n\n" + add)
                messages = [{**messages[0], "content": content}, *messages[1:]]
            # Optional continuity pass BEFORE the prose (one extra call). Works
            # without the quad pipeline — see _lore_check. Rate-limited by
            # lore_check_every, since the world rarely changes enough to need
            # re-verifying on every single turn.
            if self.lore_due():
                directive = self._lore_check(messages, on_stage)
                if directive:
                    messages = [*messages,
                                {"role": "system", "content": directive}]
        # Canon (D-027, off unless config.yaml says so): who the people in the scene are
        # and what they are doing now, restated where it binds. BEFORE the chapter
        # directive, so the chapter goal stays the last thing read. It is a system
        # message in `messages`, so the echo filter below also catches a model copying
        # it back into its prose.
        card = self._canon_card(messages)
        if card:
            messages = [*messages, {"role": "system", "content": card}]
        # The ties line (D-063, off unless memory.tail_ties): who is tied to whom and who carries what, for what the action and the
        # last reply name, right after the card and before the chapter directive. Also a system message, so the echo filter
        # below catches a model copying it back into its prose.
        ties = self._tail_ties(messages)
        if ties:
            messages = [*messages, {"role": "system", "content": ties}]
        # The tic line (D-064, off unless generation.tic_guard): phrases the last replies keep reusing, said back as "another way".
        tics = self._tic_guard()
        if tics:
            messages = [*messages, {"role": "system", "content": tics}]
        chapter = (_chapter_directive(self.store)
                   if self.cfg.generation.get("chapter_outline", True) else "")
        # Fate (D-045, off unless the save turns it on): one hidden steering line for an action turn. BEFORE the
        # chapter directive, so the chapter goal stays the last thing read (as the card, D-027). A failure is logged
        # and the turn runs exactly as if fate were off.
        steer = self._fate_stage(messages, on_stage, rpg_on, card, chapter)
        if steer:
            messages = [*messages, {"role": "system", "content": steer}]
        # The active chapter, restated where it binds. Costs no extra call: the
        # plan is already on disk. Placed AFTER any continuity directive so the
        # chapter goal is the last thing read before writing.
        if chapter:
            messages = [*messages, {"role": "system", "content": chapter}]
        if self.trinity is not None:
            # Quad pipeline: the Logic Agent's envelope is validated and RESOLVED
            # before the Narrator writes (so prose narrates the actual outcome);
            # trinity returns the already-applied events, not a sidecar.
            # Simple Story mode = the FAST mode: no mechanics to plan, so the
            # Logic Agent is skipped entirely — one LLM call per turn. Authored
            # event rules are the exception: only the Director can fire them, so
            # their presence forces the full pipeline even in simple mode.
            simple = (not rpg_on and self.store.mode() == "simple"
                      and not self.store.event_rules())
            chunks: list[str] = []
            trinity_events = yield from self.trinity.generate(
                messages, rpg_on, on_stage, chunks, skip_logic=simple,
                event_rules=self.store.event_rules_block())
            narration = "".join(chunks).strip()
        elif self.use_tool:
            raw = self._generate_with_tool(messages)
            # Strip/parse the sidecar in EVERY mode: world/lore deltas are valid
            # with RPG off (only mechanics are gated, in apply_envelope), and a
            # stray ```rpg block must never reach the reader verbatim.
            narration, sidecar = sidecar_mod.strip_sidecar(raw)
            if narration:
                yield narration
        else:
            # Qwen3 soft switch: /no_think for fast prose. Copy the system message
            # so we never mutate the caller's assembled context.
            if not self.cfg.generation.get("think", False) and messages:
                messages = self._with_no_think(messages)
            chunks: list[str] = []
            hidden: list[str] = []
            # prose_tokens, NOT reply_tokens: reasoning is spent out of the same
            # allowance and goes first, so a prose-sized budget returns an empty
            # turn instead of a short one (measured 4/4 empty on the shipped
            # default model). See config.REASONING_HEADROOM.
            stream = self.llm.stream(
                messages, max_tokens=config.prose_tokens(self.story_generation()))
            # Filter in EVERY mode (see the tool path above): never leak a
            # ```rpg block, and keep the world/lore delta channel open.
            stream = sidecar_mod.filter_sidecar(stream, hidden)
            # The label the sidecar instruction puts over its examples, left at the end of the reply (D-080).
            labels: list[str] = []
            stream = sidecar_mod.filter_status_label(stream, labels)
            # Then drop any context scaffolding the model copied back at the top
            # of its reply. The sections memory put in the prompt are context; the
            # tail system messages are the directives we append ourselves (see
            # echo_line_sets). Both are engine-authored, so both are safe to match.
            # The transcript is still excluded — matching it would let a
            # legitimately repeated line be deleted as an echo.
            echoed: list[str] = []
            context_lines, directive_lines = echo_line_sets(messages)
            stream = streaming.filter_context_echo(stream, context_lines, echoed, directive_lines)
            for piece in stream:
                chunks.append(piece)
                yield piece
            if echoed:
                self.store.log_degraded(
                    "writer", f"dropped {len(echoed)} line(s) of context the "
                              f"model copied back into its prose: "
                              f"{echoed[0]!r:.60}")
            narration = "".join(chunks).strip()
            if any("{" in gone for gone in labels):
                # The bare label is frequent and costs nothing, so it is not logged. A block written without its fence loses
                # its changes, as it did when it reached the reader, so that is said.
                self.store.log_degraded("writer", "the model wrote its status block without the ```rpg fence; it was kept out "
                                                  "of the reply and its changes were not applied")
            if hidden:
                sidecar = sidecar_mod.parse_sidecar("".join(hidden))
                if not narration:
                    # Everything from the marker onward IS the sidecar by
                    # design, so a model that opens with the fence loses the
                    # prose that follows it. The quad path reports exactly this
                    # ("prose was swallowed by a stray sidecar fence"); the
                    # single-brain path swallowed it in silence, and a turn that
                    # applied deltas still counts as stored, so the reader got a
                    # blank turn with no explanation anywhere.
                    stray = "".join(hidden).strip()
                    self.store.log_degraded(
                        "writer", "no visible prose — all of it was inside or "
                                  f"after the sidecar fence ({len(stray)} chars)")
        if narration:
            # ST-31 scrubs the MODEL's output; the ST-22 prefix is prepended AFTER
            # so a cleanup rule can't eat it (the prefix always begins the turn).
            narration = self._apply_output_regex(narration)
            if prefix:
                narration = prefix + narration
            if narration.strip():        # a rule that empties the turn stores nothing
                self.store.append_turn("narrator", narration)
            else:
                narration = ""
                self.store.log_degraded(
                    "writer", "an output-regex rule emptied the turn; "
                              "nothing was stored")
        elif not (sidecar or trinity_events):
            # Nothing at all: no prose, no sidecar, no quad events. On a Continue
            # this was completely invisible — no turn, no stage line, no toast,
            # no event bar, and no health entry either, so the reader clicked a
            # button and nothing whatsoever happened. Invariant 2 is about
            # exactly this: degrading is fine, degrading in silence is not.
            self.store.log_degraded(
                "writer", "the model returned no prose at all (empty or "
                          "think-only output); nothing was stored")
        # Apply mechanics even when the model emitted ONLY a sidecar (no visible
        # prose) — otherwise a terse mechanical turn would silently lose its check
        # and deltas. A turn counts as "stored" if it produced prose OR mechanics,
        # so the player's action isn't dropped as an orphan when it had an effect.
        applied = False
        if trinity_events is not None:
            # Quad path already validated + applied inside trinity.generate.
            self._rpg_events += trinity_events
            applied = _any_applied(trinity_events)
            if not narration and self.store.clamp_event_log_to_transcript():
                # The envelope was logged against a narrator turn that never
                # arrived. Re-index it onto the last real turn, loudly: the
                # deltas ARE in state, so a ledger that skipped them would make
                # every future branch from here silently wrong.
                self.store.log_degraded(
                    "quad-ledger", "Writer produced no turn; its envelope was "
                    "re-indexed onto the last stored turn")
        elif sidecar:
            events = self.apply_envelope(sidecar, rpg_on)
            self._rpg_events += events
            applied = _any_applied(events)
        return bool(narration) or applied

    def apply_envelope(self, env: dict, rpg_on: bool,
                       log_turn: int | None = None) -> list[str]:
        """The Backend Validator seam (SPEC-V2 §1.4), shared by both producers:
        validate the proposed envelope, surface every dropped delta loudly, apply
        world deltas (always) + reveals + mechanics (when RPG is on), and append
        the clean envelope to the events log for undo/branch replay. The record's
        turn index is the NARRATOR turn the envelope belongs to — pass `log_turn`
        when applying before that turn is appended (the quad pipeline does)."""
        stats = list(sidecar_mod.cfg_get(self.cfg.rpg, "stats"))
        clean, rejected = validator_mod.validate(env, self.store, stats=stats)
        events = [f"validator: dropped {r['delta']} — {r['reason']}"
                  for r in rejected]
        events += validator_mod.apply_world(self.store, clean)
        events += self._apply_reveals(clean)
        events += self._apply_quest_canon(clean)
        events += self._apply_event_rules(clean)
        if rpg_on:
            if self.rpg_mod is not None:
                events += self.rpg_mod.apply(self.store, clean, self.cfg.rpg)
            else:
                # RPG save opened on a free install: prose continues, the
                # mechanics are skipped LOUDLY (never silently absorb deltas).
                events.append("rpg: mechanics skipped — the RPG module is "
                              "not present in this build")
        if clean.get("check") or clean.get("deltas"):
            self.store.append_event_log(
                {"turn": len(self.store.turns()) if log_turn is None
                 else log_turn, "env": clean})
        return events

    def _apply_reveals(self, clean: dict) -> list[str]:
        """Flip validated `reveal` slugs public — the one sanctioned Markdown
        mutation (SPEC-V2 §2.3): logged as a canon event, tracked per turn so
        undo/retry re-hides them (state snapshots don't cover md)."""
        events = []
        for slug in (clean.get("deltas") or {}).get("reveal", []):
            e = self.store.set_hidden(slug, False)
            if e is None:
                continue
            self._pre_turn_reveals.append(slug)
            self._pre_turn_canon.append(f"revealed-{slug}")
            self.store.merge_entry("canon-events.md", Entry(
                title=f"Revealed: {e.title}", slug=f"revealed-{slug}",
                importance=min(5, e.importance),
                attrs={"when": self.store.clock_str()},
                body=f"The truth about [[{slug}]] came to light."))
            events.append(f"revealed: {e.title}")
        return events

    def _apply_event_rules(self, clean: dict) -> list[str]:
        """Mark fired once-rules consumed (validated already: exists + not yet
        consumed). Undo-tracked — retry/undo un-consumes."""
        events = []
        rules = {e.slug: e for e in self.store.event_rules()}
        for slug in (clean.get("deltas") or {}).get("event_fired", []):
            rule = rules.get(slug)
            if rule is None:
                continue
            once = str(rule.attrs.get("once", "")).strip().lower() in \
                ("true", "yes", "1", "on")
            if once and self.store.mark_event_consumed(slug):
                self._pre_turn_events.append(slug)
                events.append(f"event: {rule.title} fired (once — consumed)")
            else:
                events.append(f"event: {rule.title} fired")
        return events

    def _apply_quest_canon(self, clean: dict) -> list[str]:
        """A quest reaching completed/failed is story canon — log it as a canon
        event (undo-tracked, like reveals). The quests dict itself was already
        committed by apply_world; the thread entry stays for the summarizer to
        resolve narratively at the next fold."""
        events = []
        for slug, new in ((clean.get("deltas") or {}).get("quest_update")
                          or {}).items():
            if new not in ("completed", "failed"):
                continue
            thread = next((e for e in self.store.entries("threads.md")
                           if e.slug == slug), None)
            title = thread.title if thread else slug
            canon_slug = f"quest-{slug}-{new}"
            self._pre_turn_canon.append(canon_slug)
            self.store.merge_entry("canon-events.md", Entry(
                title=f"Quest {new}: {title}", slug=canon_slug,
                importance=4, attrs={"when": self.store.clock_str()},
                body=f"[[thread:{slug}]] ended: {new}."))
            events.append(f"quest {new}: {title}")
        return events

    def companions(self) -> list[str]:
        """Slugs a side-chat can target: characters flagged `companion: true`
        plus anyone already in the state's companions block."""
        marked = [e.slug for e in self.store.entries("characters.md")
                  if str(e.attrs.get("companion", "")).strip().lower()
                  in ("true", "yes", "1", "on")]
        state = list(self.store.rpg_state().get("companions", {}))
        return list(dict.fromkeys(marked + state))

    def companion_chat(self, name: str, user_text: str) -> Iterator[str]:
        """Out-of-band side-chat with a companion (SPEC-V2 §3.4): a private
        conversation between story turns — advice, banter, strategy. Streams the
        reply; logs to memory/companion-chat.md (NEVER the transcript: no turn
        counter, no folds). The story sees only a short digest via assemble."""
        from .templates import slugify
        slug = slugify(str(name or ""))
        comp = next((e for e in self.store.entries("characters.md")
                     if e.slug == slug), None)
        if comp is None:
            yield f"(no such character: {name})"
            return
        cstate = self.store.rpg_state().get("companions", {}).get(slug, {})
        mood = ", ".join(f"{k}: {v}" for k, v in cstate.items() if v)
        tail = self.store.recent_turns(6)
        story = "\n".join(f"[{t['role'].upper()}] {t['text'][:400]}"
                          for t in tail)
        prior = self.store.companion_chat_tail(slug, lines=12)
        remembered = (charmemory.block(comp.title, charmemory.memories_of(self.store, slug))
                      if self.character_memories else "")
        changed = retcon.lines_for_prompt(self.store)
        said = (voices.section(self.store.turns(), self.store.entries("characters.md"), [comp])
                if self.voice_lines else "")
        sys = (f"You ARE {comp.title}, a companion travelling with the player in "
               "an interactive story. This is a PRIVATE conversation between "
               "story turns — speak in first person, fully in character (see "
               "your Voice). Give opinions, advice, warnings, banter; ask "
               "questions back. Do NOT narrate story events, do NOT advance the "
               "plot, do NOT speak for the player. Keep replies short and "
               "conversational (2-6 sentences).\n\n# WHO YOU ARE\n"
               + comp.render()
               + (f"\n# WHAT YOU REMEMBER\n{remembered}" if remembered else "")
               + (f"\n\n# {AUTHOR_CHANGES_TITLE.upper()}\n{changed}" if changed else "")
               + (f"\n\n# HOW YOU TALK (lines you have said; do not repeat them)\n{said}" if said else "")
               + (f"\n# YOUR CURRENT STATE\n{mood}" if mood else "")
               + (f"\n\n# WHAT JUST HAPPENED IN THE STORY\n{story}" if story
                  else "")
               + (f"\n\n# YOUR EARLIER PRIVATE TALK\n{prior}" if prior else ""))
        messages = [{"role": "system", "content": sys},
                    {"role": "user", "content": user_text}]
        chunks: list[str] = []
        with llm_stage(self.llm, "talk"):
            for piece in self.llm.stream(messages):
                chunks.append(piece)
                yield piece          # inside the loop: this streamed the LAST
                                     # chunk only, and raised UnboundLocalError
                                     # when the model yielded nothing at all
        reply = "".join(chunks).strip()
        if reply:
            self.store.append_companion_chat(slug, user_text, reply)

    def lore_due(self) -> bool:
        """Is the continuity pass due on the exchange we're about to write?

        Frequency mirrors the author's note (ST-21): count NARRATOR turns so far,
        +1 for the one being written, and fire when that number is a multiple of
        `lore_check_every`. every=1 is every turn; every=3 is turns 3, 6, 9...
        Counting exchanges (not raw messages) keeps it independent of
        player/narrator parity, and it is derived from the transcript so a retry of
        the same turn makes the same decision."""
        return (bool(self.cfg.generation.get("lore_check", False))
                and self.lore_cadence_due())

    def lore_cadence_due(self) -> bool:
        """The FREQUENCY half only — is this exchange a multiple of every-N?
        Kept separate because the quad pipeline decides enablement its own way
        (the legacy trinity.lorekeeper.llm_pass flag), and must still honor the
        cadence without being gated on `lore_check`."""
        try:
            every = max(1, int(self.cfg.generation.get("lore_check_every", 1) or 1))
        except (TypeError, ValueError):
            every = 1
        if every == 1:
            return True
        exchange = sum(1 for t in self.store.turns()
                       if t.get("role") == "narrator") + 1
        return exchange % every == 0

    # --- chapter 1 at the start of a story (D-051) ---------------------------
    START_PLAN_TURNS = 3     # only a story this young is planned from its first turn; an older one waits for the fold

    def _plan_first_chapter(self, on_stage=None) -> None:
        """Give a brand-new story its first chapter before the first scene is written. Never raises.

        The outline used to appear at the first fold, so the opening and the first ten turns had no
        chapter goal. A story already under way (a transcript longer than START_PLAN_TURNS, for example
        one that had the outline turned off) is left to the fold, as before."""
        planner = getattr(self, "planner", None)
        if planner is None or not planner.needs_start():
            return
        if len(self.store.turns()) > self.START_PLAN_TURNS:
            return
        if on_stage:
            on_stage("Planning chapter 1")
        try:
            planner.ensure_first()
        except Exception as e:  # noqa: BLE001 - a turn never dies from a planning failure
            self.store.log_degraded("chapter-plan", f"first chapter failed: {type(e).__name__}: {e}"[:280])

    # --- fate (D-045) --------------------------------------------------------
    _FATE_SKIPPED: set = set()      # saves already told why fate is skipped, so health.jsonl is not flooded

    def _fate_stage(self, messages, on_stage, rpg_on: bool, card: str, chapter: str) -> str:
        """The hidden steering message for this action turn, or "". Never raises, never delays a turn on failure."""
        action = self._fate_action
        if action is None:
            return ""                                   # the opening and a Continue have no action to roll for
        cfg = fate_mod.settings(self.store)
        if cfg["mode"] == "off":
            return ""
        # One authority per turn: an RPG check is already a d20, and a Director's plan is narrated "as fact".
        simple = (not rpg_on and self.store.mode() == "simple" and not self.store.event_rules())
        if rpg_on or (self.trinity is not None and not simple):
            key = str(self.store.dir)
            if key not in Engine._FATE_SKIPPED:
                Engine._FATE_SKIPPED.add(key)
                self.store.log_degraded(
                    "fate", "skipped: " + ("RPG checks already roll" if rpg_on
                                           else "the Director already plans each turn"))
            return ""
        try:
            rec, why = fate_mod.run_stage(
                self.store, self.llm, messages, action, seed=self._fate_seed(), card=card, chapter=chapter,
                protected=self._fate_protected(), no_think=not self.cfg.generation.get("think", False),
                on_stage=on_stage)
        except Exception as e:  # noqa: BLE001 - never fatal
            rec, why = None, f"{type(e).__name__}: {e}"
        if rec is None:
            if on_stage:
                on_stage(f"Fate FAILED: {why} - continuing without it")
            self.store.log_degraded("fate", str(why)[:280])
            return ""
        line = fate_mod.event_line(rec, cfg["mode"], cfg["show_die"])
        if line:
            self._rpg_events.append(line)
        return fate_mod.directive(rec["text"]) if cfg["mode"] == "on" and rec.get("text") else ""

    def _fate_seed(self):
        ws = self.store.world_state()
        rpg = ws.get("rpg") if isinstance(ws.get("rpg"), dict) else {}
        try:
            return int(rpg.get("seed", 0))
        except (TypeError, ValueError):
            return 0

    def _fate_protected(self) -> list[str]:
        """Names a setback may not kill or remove: the player and every pinned or critical character."""
        names: set[str] = set()
        for rel in ("player.md", "characters.md"):
            for e in self.store.entries(rel):
                if rel == "player.md" or e.pinned() or e.weight() == "critical":
                    for label in (e.title, *e.aliases):
                        label = str(label).strip().lower()
                        if label:
                            names.add(label)
                            first = label.split()[0]
                            if len(first) >= 3:
                                names.add(first)
        return sorted(names)

    def _lore_check(self, messages, on_stage=None) -> str:
        """Standalone continuity pass — the lore-keeper WITHOUT the quad pipeline.
        It never needed the Director's plan: given the context and the action it can
        work out what the prose must not contradict. So single-brain + this is TWO
        calls with verification, rather than the three quad + lore-keeper costs.
        Returns a post-history directive, or "" when it finds nothing / fails
        (continuity is best-effort and must never break a turn)."""
        import time
        from .llm import emit_json_ex
        t0 = time.monotonic()
        if on_stage:
            on_stage("Continuity check")
        payload = ("STORY CONTEXT:\n" + context_with_scene(messages)
                   + "\n\nPLAYER ACTION:\n"
                   + next((m["content"] for m in reversed(messages)
                           if m["role"] == "user"), ""))
        convo = [{"role": "system", "content": LORE_CHECK_SYS},
                 {"role": "user", "content": payload}]
        try:
            with llm_stage(self.llm, "lore"):
                # Through emit_json_ex, like every other JSON stage: token floor,
                # one retry with a nudge, and budget escalation when the reply was
                # starved rather than wrong. Doing this by hand made a single bad
                # reply final.
                obj, err = emit_json_ex(
                    _ToolJSONClient(self.llm, LOOKUP_TOOL, self._dispatch_tool),
                    "", messages=convo)
        except Exception as e:  # noqa: BLE001 — never fatal
            if on_stage:
                on_stage(f"Lore-keeper FAILED ({time.monotonic() - t0:.1f}s): {e} "
                         "— continuing unvetted")
            self.store.log_degraded("lore-keeper", f"{type(e).__name__}: {e}")
            return ""
        if not isinstance(obj, dict):
            if on_stage:
                on_stage(f"Lore-keeper FAILED ({time.monotonic() - t0:.1f}s): "
                         "no valid JSON — continuing unvetted")
            # The REASON, not just the symptom: emit_json_ex distinguishes
            # truncated from empty from malformed and carries the tail, which is
            # the difference between "raise the budget" and "the model is wrong".
            self.store.log_degraded(
                "lore-keeper", f"no usable JSON: {err or 'unknown'}"[:400])
            return ""
        directive = _lore_directive(obj)
        if on_stage:
            n = len(obj.get("vetted_facts") or []) + len(obj.get("patches") or [])
            on_stage(f"Lore-keeper done ({time.monotonic() - t0:.1f}s): "
                     f"{n} continuity point(s)")
        return directive

    def _generate_with_tool(self, messages) -> str:
        return self.llm.complete_with_tools(
            messages, LOOKUP_TOOL, self._dispatch_tool,
            max_tokens=config.prose_tokens(self.story_generation())).strip()

    def _dispatch_tool(self, name, args):
        """Resolve a memory tool call (shared by the lookup path and Trinity's
        Lore-keeper). recall_turns is the on-demand pointer-back into the full
        transcript behind a timeline shorthand."""
        if name == "lookup_memory":
            return self.store.lookup(str(args.get("query", "")))
        if name == "recall_turns":
            return self.store.recall_turns(str(args.get("reference", "")))
        if name == "recall_entity":
            return self.store.recall_entity(str(args.get("name", "")))
        if name == "recall_quest":
            return self.store.recall_quest(str(args.get("name", "")))
        return f"unknown tool: {name}"
