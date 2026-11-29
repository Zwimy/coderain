"""Load config.yaml + .env and resolve the active provider profile."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from .models import MIN_CONTEXT_BUDGET_TOKENS, MIN_CONTEXT_TOKENS


def _home_dir() -> Path:
    """Where user data lives (config.yaml, .env, saves/, scenarios/, …).

    - CODERAIN_HOME env var wins (portable installs, tests).
    - Frozen build (PyInstaller desktop app): %LOCALAPPDATA%\\Coderain —
      the exe dir is replaced on update, so data must not live there.
    - Source checkout: the repo root, as always.
    """
    override = os.environ.get("CODERAIN_HOME", "").strip()
    if override:
        p = Path(override)
    elif getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        p = Path(base) / "Coderain"
    else:
        return Path(__file__).resolve().parent.parent
    p.mkdir(parents=True, exist_ok=True)
    return p


ROOT = _home_dir()

# A fresh install (frozen app first run) has no config.yaml — this is the
# shipped default: local Ollama quad (qwen3 Director / gemma3 Writer). The
# Settings page rewrites it from the UI.
_DEFAULT_CONFIG = """\
active_profile: local
profiles:
  local:
    base_url: http://localhost:11434/v1
    model: qwen3:4b
    api_key_env: OLLAMA_API_KEY
    context_tokens: 16384
generation:
  temperature: 0.9
  top_p: 0.95
  max_tokens: 2500
  think: true
  use_memory_tool: false
  trinity_brain: true
  response_length: medium
  prompt_layout: cache
  ai_acts_as_player: false
  chapter_outline: true
  chapter_horizon: 4
  lore_check: false
  lore_check_every: 1
memory:
  short_term_turns: auto
  medium_fold_after: 12
  medium_fold_size: 5
  long_fold_after: 8
  long_fold_size: 4
  context_budget_tokens: 8000
rpg: {}
retrieval:
  enabled: false
  embed_model: nomic-embed-text
  top_k: 4
trinity:
  director:
    profile: local
    model: qwen3:4b
  lorekeeper:
    profile: local
    model: gemma3:4b
  writer:
    profile: local
    model: gemma3:4b
"""


@dataclass
class Profile:
    name: str
    base_url: str
    model: str
    api_key: str
    context_tokens: int
    extra_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Config:
    profile: Profile
    generation: dict[str, Any]
    memory: dict[str, Any]
    rpg: dict[str, Any]
    retrieval: dict[str, Any]
    raw: dict[str, Any]


def build_profile(data: dict, name: str, model: str | None = None) -> Profile:
    """Resolve a named profile from a loaded config dict into a Profile, optionally
    overriding just the model. Reused by the Trinity Brain so each stage can point at
    a different endpoint/key/model. Assumes .env is already loaded."""
    profiles = data.get("profiles", {})
    if name not in profiles:
        raise SystemExit(
            f"profile '{name}' not found. Options: {', '.join(profiles)}"
        )
    p = profiles[name]
    base_url = p.get("base_url")
    model = model or p.get("model")
    if not base_url or not model:
        # A hand-edited/partial profile must fail with a readable message, not a
        # bare KeyError at server import (which loads config once at boot).
        raise SystemExit(
            f"profile '{name}' is incomplete — it needs both base_url and model")
    key_env = p.get("api_key_env", "")
    api_key = os.getenv(key_env, "") if key_env else ""
    if not api_key:
        # Ollama and some local servers don't check the key; use a placeholder.
        api_key = "not-needed"
    return Profile(
        name=name,
        base_url=base_url,
        model=model,
        api_key=api_key,
        # Floored, never capped: a too-small window starves the memory system
        # (an 8 GB GPU handles the floor locally), while 131k/200k/1M+ windows
        # pass straight through wherever the model allows them.
        context_tokens=max(MIN_CONTEXT_TOKENS,
                           int(p.get("context_tokens", 8192))),
        extra_headers=p.get("extra_headers", {}) or {},
    )


def load_config(path: str | Path | None = None) -> Config:
    load_dotenv(ROOT / ".env")
    cfg_path = Path(path) if path else ROOT / "config.yaml"
    if not cfg_path.exists():                    # first run of a fresh install
        cfg_path.write_text(_DEFAULT_CONFIG, encoding="utf-8")
    # A malformed config must never be fatal: load_config runs inside request
    # handlers, and SystemExit there would take the whole server down rather
    # than return an error. Fall back to the shipped defaults instead, so the
    # app still boots and the user can fix it from Settings.
    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError):
        data = None
    if not isinstance(data, dict):
        data = yaml.safe_load(_DEFAULT_CONFIG)

    active = data.get("active_profile")
    if active is None or active not in (data.get("profiles") or {}):
        fallback = yaml.safe_load(_DEFAULT_CONFIG)
        if not (data.get("profiles") or {}):
            data = fallback                      # nothing usable — start clean
        active = data.get("active_profile") or next(iter(data["profiles"]))
        data["active_profile"] = active
    try:
        profile = build_profile(data, active)
    except SystemExit:
        # build_profile still exits hard on an incomplete/partial profile (a
        # hand-edited config.yaml can produce one). Same reasoning as above: this
        # runs at boot AND inside request handlers, so degrade to the shipped
        # defaults rather than taking the process down.
        fallback = yaml.safe_load(_DEFAULT_CONFIG)
        data = fallback
        active = data["active_profile"]
        profile = build_profile(data, active)
    return Config(
        profile=profile,
        generation=data.get("generation", {}),
        memory=data.get("memory", {}),
        rpg=data.get("rpg", {}) or {},
        retrieval=data.get("retrieval", {}) or {},
        raw=data,
    )


# `auto` fills the profile's window, but past a point that just re-sends the
# whole novel every pass — the compressed scene/arc memory exists precisely so we
# DON'T have to. On a 200k/1M model that was the biggest per-turn token sink. Cap
# the auto-derived budget at a generous ceiling; a user who genuinely wants more
# sets an explicit number (those stay uncapped — the deliberate escape hatch).
AUTO_BUDGET_CAP_TOKENS = 24000


def context_budget(config: Config) -> int:
    """The assembled-memory budget in tokens. An explicit number is used as-is
    (floored, uncapped); `auto`/0 derives it from the active profile's window —
    reply tokens + overhead reserved — then caps it at AUTO_BUDGET_CAP_TOKENS so
    a long-context model doesn't dump its whole window into every pass."""
    raw = config.memory.get("context_budget_tokens", 8000)
    auto = raw in (0, None) or (isinstance(raw, str)
                                and raw.strip().lower() == "auto")
    if auto:
        reply = int(config.generation.get("max_tokens", 700) or 700)
        derived = config.profile.context_tokens - reply - 2048
        derived = min(derived, AUTO_BUDGET_CAP_TOKENS)
        return max(MIN_CONTEXT_BUDGET_TOKENS, derived)
    try:
        return max(MIN_CONTEXT_BUDGET_TOKENS, int(raw))
    except (TypeError, ValueError):
        return 8000


# Verbatim history is a FIXED COUNT (short_term_turns) and, until this existed,
# sat entirely outside the context budget: 12 short turns and 12 very long ones
# cost wildly different amounts and neither was measured. Most chat front ends
# (SillyTavern among them) budget history by TOKENS instead, including as many
# recent messages as fit and cutting the rest.
#
# This is the middle position, and deliberately so: short_term_turns stays the
# cap a user reasons about, and this is a ceiling underneath it, so a run of
# enormous turns can no longer silently double the prompt. Floored so a single
# huge turn can never starve history down to nothing.
HISTORY_FLOOR_TURNS = 4

# Sanity cap when short_term_turns is "auto" — the token ceiling is what actually
# governs, this only stops a pathological transcript being walked in full.
HISTORY_COUNT_CAP = 200

# The cache layout (D-072) cuts the verbatim history only at multiples of this many messages (three exchanges), so that between two cuts
# the history is the same text with the newest turns added at its end, which is what a prefix cache can reuse. A window that slides by one
# exchange every turn starts at a different message every turn and matches nothing. The window is rounded DOWN in size (its start up to the
# next multiple), so the count cap and the token ceiling still hold; it is at most this many messages shorter than it would have been.
HISTORY_BLOCK_MESSAGES = 6


def short_term_turns(config) -> int:
    """How many verbatim turns to consider before the token ceiling trims them.

    "auto" (the default) means "let the budget decide", which is what every
    comparable app does: AI Dungeon gives history ~50% of the remaining tokens,
    SillyTavern fits as many recent messages as the allowance holds. A fixed 12
    left roughly 40% of the history allowance unused on a normal config.

    Also the one safe place to handle 0. `recent_turns(n)` is `turns()[-n:]`, and
    `[-0:]` is `[0:]` — the ENTIRE transcript. Someone setting 0 to mean "no
    verbatim history" would have got the whole novel in every prompt.
    """
    mem = getattr(config, "memory", None) or {}
    raw = mem.get("short_term_turns", "auto")
    if isinstance(raw, str) and raw.strip().lower() in ("", "auto"):
        return HISTORY_COUNT_CAP
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return HISTORY_COUNT_CAP
    return n if n > 0 else HISTORY_COUNT_CAP


def history_block(config) -> int:
    """The block the cache layout cuts the history at (`memory.history_block`), in messages: 'auto' (the default) is HISTORY_BLOCK_MESSAGES;
    0 or 1 keeps the window sliding by one message at a time, as it did before D-072. A bad value means the default."""
    mem = getattr(config, "memory", None) or {}
    raw = mem.get("history_block", "auto")
    if isinstance(raw, bool):
        return HISTORY_BLOCK_MESSAGES
    if isinstance(raw, str) and raw.strip().lower() in ("", "auto"):
        return HISTORY_BLOCK_MESSAGES
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return HISTORY_BLOCK_MESSAGES
    return 0 if n <= 1 else min(n, 60)


def facts_switch(memory: dict | None, key: str) -> bool:
    """`memory.follow_links`, `memory.tail_ties` (D-078) and `memory.character_memories` (D-087): on unless the config says
    otherwise. A key that IS written is on only for a real true, so a hand-typed "false" or 0 never turns one on. The engine,
    the folds and the Settings page all ask here."""
    return (memory or {}).get(key, True) is True


def history_budget(config) -> int:
    """Token ceiling for the verbatim turns. 'auto' = half the memory budget."""
    mem = getattr(config, "memory", None) or {}
    raw = mem.get("short_term_max_tokens", "auto")
    if isinstance(raw, str) and raw.strip().lower() in ("", "auto"):
        return max(1000, context_budget(config) // 2)
    try:
        return max(500, int(raw))
    except (TypeError, ValueError, OverflowError):
        # OverflowError too: YAML parses `short_term_max_tokens: .inf` as
        # float('inf'), and int(inf) raises OverflowError, not ValueError. That
        # escaped Engine.__init__ and made EVERY save fail to open until
        # config.yaml was hand-edited — breaking this module's contract that a
        # bad config degrades to defaults instead of taking the app down.
        return max(1000, context_budget(config) // 2)


# response_length is the primary length control. It used to only add a soft
# prompt hint (which strong hosted models happily ignore) while max_tokens stayed
# at 2500 for every setting, so "short" had no teeth. It now also caps the OUTPUT
# tokens; "medium" honors the user's own max_tokens so the advanced sampler still
# means something. This is the PROSE budget — see prose_tokens() for what actually
# reaches the model, because reasoning is spent out of the same allowance.
def reply_tokens(generation: dict | None) -> int:
    g = generation or {}
    length = str(g.get("response_length", "medium")).lower()
    if length == "short":
        return 1200
    if length == "long":
        return 4096
    try:
        return max(256, int(g.get("max_tokens", 2500) or 2500))
    except (TypeError, ValueError):
        return 2500


# A reasoning model spends max_tokens on THINKING first and prose second, so a
# budget sized for prose alone comes back empty rather than short. The old comment
# here claimed the caps were "generous enough that a thinking model isn't starved";
# they were not. Measured on qwen3:4b — the shipped default model — with
# response_length "short" (1200): 4 of 4 generations returned zero prose and the
# story stayed empty, in BOTH single-brain and quad mode. Same config with 4096:
# 4 of 4 landed.
#
# Headroom is ADDED rather than used as a floor on purpose. A flat floor at 4096
# collapsed short/medium/long to one number (measured: {'short': 4096, 'medium':
# 4096, 'long': 4096}), silently undoing the feature above. Adding keeps the three
# settings ordered and distinct.
#
# Length is really enforced by the "LENGTH: keep it short" prompt directive, not by
# this ceiling: at the same 4096 ceiling, "short" produced 350-605 chars and "long"
# produced 1369-1753. Raising the ceiling does not lengthen prose.
REASONING_HEADROOM = 3000


def prose_tokens(generation: dict | None) -> int:
    """max_tokens for a call that must return PROSE: the response_length budget
    plus headroom for server-side reasoning, which shares the same allowance."""
    return reply_tokens(generation) + REASONING_HEADROOM


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file + os.replace so a crash or a full disk can never
    leave a half-written config behind (MemoryStore.write does the same). A torn
    config.yaml or .env used to brick startup."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def save_yaml(data: dict, path: str | Path | None = None) -> None:
    """Persist the whole config dict back to config.yaml (comments are not kept)."""
    cfg_path = Path(path) if path else ROOT / "config.yaml"
    _atomic_write(cfg_path, yaml.safe_dump(data, sort_keys=False,
                                           default_flow_style=False,
                                           allow_unicode=True))


def read_env() -> dict[str, str]:
    path = ROOT / ".env"
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]  # strip surrounding quotes a hand-editor may have added
            out[k.strip()] = v
    return out


def write_env(updates: dict[str, str]) -> None:
    env = read_env()
    env.update({k: v for k, v in updates.items() if k})
    lines = [f"{k}={v}" for k, v in env.items()]
    _atomic_write(ROOT / ".env", "\n".join(lines) + "\n")
    # Also update the LIVE process environment for the keys we just wrote.
    # load_dotenv() runs with override=False (its default), so once a key is in
    # os.environ from process start it is NEVER refreshed by a later reload — which
    # is exactly why a changed API key used to require restarting the app. Push the
    # new values in directly so the next build_profile() (via _reload_config) sees
    # them immediately.
    for k, v in updates.items():
        if k:
            os.environ[k] = v
