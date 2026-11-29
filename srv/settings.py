"""Settings, connection profiles, model lists, and the readiness and
semantic-recall checks."""
from __future__ import annotations

import copy
import re
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter
from fastapi import HTTPException
from coderain import __version__
from coderain import features
from coderain import models as models_mod
from coderain.config import ROOT as DATA_ROOT
from coderain.config import facts_switch
from coderain.config import read_env
from coderain.config import save_yaml
from coderain.config import write_env
from coderain.llm import LLM
from coderain.llm import is_lan
from coderain.llm import is_local

from . import core
from .core import HOSTED_KEY_ENV
from .core import _clean_quick_actions
from .core import _reload_config

router = APIRouter()


@router.get("/api/retrieval/check")
def retrieval_check():
    """Does semantic recall ACTUALLY work? Settings only reported the checkbox, so
    a provider without an embeddings endpoint (DeepSeek answers 404) read as
    'enabled' while the retriever silently degraded to a no-op — losing recall
    with nothing to show for it. This spends one tiny embedding call to find out."""
    if not bool(core._cfg.retrieval.get("enabled")):
        return {"ok": False, "state": "off",
                "detail": "Semantic recall is switched off."}
    if not features.enabled("vector"):
        return {"ok": False, "state": "unavailable",
                "detail": "The vector recall module is not in this build."}
    vector_mod = features.module("vector")
    probe = getattr(vector_mod, "probe_embedder", None)
    if probe is None:
        return {"ok": True, "state": "unknown", "detail": ""}
    who = str(core._cfg.retrieval.get("profile", "") or "").strip() or "the chat model"
    try:
        err = probe(LLM(core._cfg.profile, core._cfg.generation).client,
                    core._cfg.retrieval, core._cfg)
    except Exception as e:  # noqa: BLE001 — a broken profile must not 500 here
        err = f"{type(e).__name__}: {str(e)[:160]}"
    if err:
        return {"ok": False, "state": "failing", "embedder": who, "error": err,
                "detail": f"Embeddings are not working on {who}, so semantic "
                          "recall is doing nothing. Point 'Embed with' at a "
                          "provider that serves embeddings (local Ollama with "
                          "nomic-embed-text is free)."}
    # It works — so re-arm any live retriever whose breaker had tripped. Without
    # this the check reported "live" while every loaded story kept returning
    # nothing, because the breaker latched and only a restart cleared it.
    revived = 0
    for eng in core._engines.values():
        r = getattr(eng, "retriever", None)
        if r is not None and getattr(r, "_failed", False):
            try:
                r.reset()
                revived += 1
            except Exception:  # noqa: BLE001 — a check must not 500
                pass
    return {"ok": True, "state": "working", "embedder": who,
            "detail": f"Semantic recall is live (embedding on {who})."
                      + (f" Re-enabled it on {revived} open "
                         f"{'story' if revived == 1 else 'stories'}."
                         if revived else "")}


_EMBED_STEMS = {"all-minilm", "bge-m3", "bge-large", "paraphrase-multilingual", "minilm"}


def is_embedding(name) -> bool:
    """An embedding model cannot tell a story, so it is never offered as the storyteller (the first-run picker listed
    nomic-embed-text beside the chat models, and the readiness probe could pick it as the default)."""
    n = str(name or "").lower()
    return "embed" in n or n.split(":")[0].split("/")[-1] in _EMBED_STEMS


def _local_server() -> tuple[str, str, bool]:
    """(the URL that lists models, what to call the server, whether it is Ollama's own API) for the LOCAL profile's own
    address. It used to be the fixed http://localhost:11434, so a user on LM Studio, llama.cpp or an Ollama on another
    machine was told "Ollama isn't running" however well their server worked. Ollama (port 11434, on any host) is asked its
    native /api/tags, which also reports sizes; any other OpenAI-compatible server is asked GET <base_url>/models."""
    prof = (core._cfg.raw.get("profiles") or {}).get("local") or {}
    base = str(prof.get("base_url", "")).strip() or "http://localhost:11434/v1"
    u = urlparse(base if "//" in base else "http://" + base)
    host = u.hostname or "localhost"
    if (u.port or 11434) == 11434:
        shown = f"[{host}]" if ":" in host else host
        return f"{u.scheme or 'http'}://{shown}:11434/api/tags", "Ollama", True
    return base.rstrip("/") + "/models", "Your model server", False


def _list_local_models() -> list[dict]:
    """The local server's models as {name, size, embedding}; raises when it cannot be reached."""
    url, _label, native = _local_server()
    # A refused connection to a port nobody listens on takes about 2.25 s on Windows, and the synchronous client tries `::1`
    # and then `127.0.0.1` for "localhost" one after the other: 4.4 s to learn that Ollama is not running, and the first-run
    # screen asks three times. A server on this machine answers in milliseconds, so the connection gets one second. A server
    # elsewhere on the network keeps three.
    r = httpx.get(url, timeout=httpx.Timeout(3.0, connect=1.0 if is_local(url) else 3.0))
    r.raise_for_status()
    body = r.json()
    if native:
        found = [{"name": m.get("name", ""),
                  "size": f"{round((m.get('size', 0) or 0) / 1e9, 1)} GB"} for m in body.get("models", [])]
    else:
        found = [{"name": str(m.get("id", "")), "size": ""} for m in body.get("data", []) if isinstance(m, dict)]
    for m in found:
        m["embedding"] = is_embedding(m["name"])
    return found


@router.get("/api/ready")
def ready():
    """Is there a model this install can actually talk to?

    The app used to boot straight into the library with no check at all, so a
    new user with no Ollama and no API key clicked New story -> Begin and got a
    blank page with an unreadable error. Nothing told them a model was needed.
    This is the gate the first-run chooser hangs off.

    Cheap and honest: for local we ask Ollama what it has installed (a model
    must actually be pulled, not just the daemon running); for hosted we check a
    key and a model are configured. No tokens are spent.
    """
    mode = "hosted" if core._cfg.raw.get("active_profile") == "hosted" else "local"
    if mode == "hosted":
        prof = (core._cfg.raw.get("profiles") or {}).get("hosted") or {}
        has_key = bool(read_env().get(HOSTED_KEY_ENV, "").strip())
        model = str(prof.get("model", "")).strip()
        base = str(prof.get("base_url", "")).strip()
        # LM Studio and llama.cpp take no key, and are set up as an OpenAI-compatible ("hosted") profile with a loopback or
        # LAN address. Demanding a key there held them at the first-run screen until they typed a made-up one. A key stays
        # required for any address that is not on this machine or network (ready_test pins both sides). The client already
        # sends a placeholder when no key is configured (config.build_profile).
        keyless = not has_key and is_lan(base)
        if not has_key and not keyless:
            return {"ok": False, "mode": mode, "reason": "no_key",
                    "detail": "No API key saved yet."}
        if not model or not base:
            return {"ok": False, "mode": mode, "reason": "no_model",
                    "detail": "No hosted model chosen yet."}
        return {"ok": True, "mode": mode, "model": model, **({"keyless": True} if keyless else {})}

    _url, label, _native = _local_server()
    try:
        names = [m["name"] for m in _list_local_models()]
    except Exception:                                   # noqa: BLE001
        return {"ok": False, "mode": mode, "reason": "no_ollama", "server": label,
                "detail": f"{label} isn't running (or isn't installed)."}
    chat = [n for n in names if not is_embedding(n)]
    if not names:
        return {"ok": False, "mode": mode, "reason": "no_models", "server": label,
                "detail": f"{label} is running but has no models pulled yet."}
    if not chat:
        return {"ok": False, "mode": mode, "reason": "no_chat_models", "server": label,
                "detail": f"{label} has only embedding models, which cannot tell a story. Pull a chat model "
                          "(for example gemma3:4b)."}
    want = str((core._cfg.raw.get("profiles") or {}).get("local", {})
               .get("model", "")).strip()
    # Ollama reports "qwen3:4b"; a config may say "qwen3" — match on the stem.
    if want and not any(n == want or n.split(":")[0] == want.split(":")[0]
                        for n in names):
        return {"ok": False, "mode": mode, "reason": "model_missing", "server": label,
                "detail": f"The selected model ({want}) isn't installed.",
                "installed": names}
    return {"ok": True, "mode": mode, "model": want or chat[0], "server": label,
            "installed": names}


@router.post("/api/connection/test")
def connection_test(body: dict | None = None):
    """Does the hosted connection answer, and does it take the key? Asked on demand from Settings, never by /api/ready (which
    is polled and must not leave this machine).

    It reads the provider's model LIST (GET <base>/models), which OpenAI-compatible servers answer without spending a token.
    Fields left out of the body fall back to what is saved. A typed key is used for this one request and is neither stored
    nor sent back, and a redirect is reported, not followed (a redirect would carry the key somewhere the author did not
    choose). `ok` is true only when the server answered the list."""
    body = body if isinstance(body, dict) else {}
    prof = (core._cfg.raw.get("profiles") or {}).get("hosted") or {}
    # strip BEFORE falling back: a field holding only spaces is blank, and must not hide the saved value
    base = (str(body.get("base_url") or "").strip() or str(prof.get("base_url") or "").strip()).rstrip("/")
    key = str(body.get("api_key") or "").strip() or read_env().get(HOSTED_KEY_ENV, "").strip()
    model = str(body.get("model") or "").strip() or str(prof.get("model") or "").strip()
    if not base:
        return {"ok": False, "reason": "no_base", "detail": "There is no base URL to test."}
    if not key and not is_lan(base):
        return {"ok": False, "reason": "no_key", "detail": "There is no API key to test with."}
    host = urlparse(base if "//" in base else "//" + base).hostname or base
    try:
        r = httpx.get(base + "/models", headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=8)
    except httpx.HTTPError as e:
        return {"ok": False, "reason": "unreachable", "detail": f"Could not reach {host} ({e.__class__.__name__})."}
    if r.status_code in (401, 403):
        return {"ok": False, "reason": "rejected", "detail": f"{host} answered, but it did not accept this key."}
    if 300 <= r.status_code < 400:
        return {"ok": False, "reason": "redirect", "detail": f"{host} sent the request somewhere else, so the key was not "
                "sent on. Check the base URL."}
    if r.status_code == 404:
        return {"ok": False, "reason": "no_model_list", "detail": f"{host} answered but has no model list, so the key cannot "
                "be checked here. The first turn will show whether it works."}
    if r.status_code >= 400:
        return {"ok": False, "reason": "error", "detail": f"{host} answered with an error ({r.status_code})."}
    try:
        rows = r.json().get("data")
        listed = [str(m.get("id", "")) for m in rows if isinstance(m, dict)] if isinstance(rows, list) else []
    except (ValueError, AttributeError):
        listed = []
    if model and listed and model not in listed:
        return {"ok": True, "reason": "model_not_listed", "model_listed": False,
                "detail": f"Connected to {host}. It does not list the model {model}, so check the spelling."}
    return {"ok": True, "reason": "connected", "model_listed": bool(model and listed) or None,
            "detail": f"Connected to {host}" + (" and it lists that model." if model and listed else ".")}


@router.get("/api/models/local")
def local_models():
    """Installed Ollama models for the local dropdowns (live from the daemon;
    static suggestions as a fallback when it's not running)."""
    installed: list[dict] = []
    error = ""
    _url, label, _native = _local_server()
    try:
        installed = _list_local_models()
    except Exception as e:  # noqa: BLE001
        error = f"{label} not reachable ({e.__class__.__name__})"
    return {"installed": installed, "error": error, "server": label,
            "howto": models_mod.LOCAL_HOWTO,
            "suggestions": [{"name": n, "kind": kind, "size": size,
                             "note": note}
                            for n, kind, size, note
                            in models_mod.LOCAL_SUGGESTIONS]}


def _local_pin(trinity: dict, stage: str) -> str:
    """The Ollama model this stage is pinned to, or "" when it follows the
    active profile. Only a pin that explicitly names the LOCAL profile counts —
    a stage pinned to another hosted model is not a local supporting model."""
    st = (trinity or {}).get(stage)
    if not isinstance(st, dict):
        return ""
    if str(st.get("profile", "")).strip() != "local":
        return ""
    return str(st.get("model", "")).strip()


@router.get("/api/models/hosted")
def hosted_models():
    return {"presets": models_mod.HOSTED_PRESETS,
            "hints": models_mod.context_hint_lines(),
            "platforms": models_mod.platform_comparison_lines(),
            "howto": models_mod.HOSTED_HOWTO,
            "recommended_min": models_mod.RECOMMENDED_MIN_CONTEXT}


@router.get("/api/settings")
def get_settings():
    raw = core._cfg.raw
    trinity = raw.get("trinity") or {}
    local = raw.get("profiles", {}).get("local", {})
    hosted = raw.get("profiles", {}).get("hosted", {})
    return {
        "mode": "hosted" if raw.get("active_profile") == "hosted" else "local",
        "local": {
            "director": (trinity.get("director") or {}).get("model")
            or local.get("model", ""),
            # No base-model fallback: the lore-keeper is OPT-IN, so an unset
            # stage must read back as "" (the dropdown's "(none)") — otherwise
            # the UI would imply a continuity pass that isn't actually running.
            "lorekeeper": (trinity.get("lorekeeper") or {}).get("model", ""),
            "writer": (trinity.get("writer") or {}).get("model")
            or local.get("model", ""),
            "context_tokens": local.get("context_tokens", 16384),
        },
        "hosted": {
            "model": hosted.get("model", ""),
            "base_url": hosted.get("base_url", ""),
            "context_tokens": hosted.get("context_tokens", 131072),
            "key_set": bool(read_env().get(HOSTED_KEY_ENV, "")),
            # Supporting stages may run on a LOCAL model while the hosted model
            # writes: the Director and Lore-keeper are structured/analytic work
            # that a small local model does adequately and for free, and they run
            # on every turn. Empty string = that stage uses the hosted model.
            "director_local": _local_pin(trinity, "director"),
            "lorekeeper_local": _local_pin(trinity, "lorekeeper"),
        },
        # Which data folder this instance reads and writes. The desktop build and a
        # source run use DIFFERENT homes (%LOCALAPPDATA%\Coderain vs the repo), so a
        # key saved in one looks "not saved" in the other. Showing it makes that
        # visible instead of feeling like settings failed to persist.
        "home": str(DATA_ROOT),
        "version": __version__,
        "generation": {
            "response_length":
                core._cfg.generation.get("response_length", "medium"),
            "trinity_brain": bool(core._cfg.generation.get("trinity_brain", True)),
            "use_memory_tool": bool(core._cfg.generation.get("use_memory_tool", False)),
            "ai_acts_as_player":
                bool(core._cfg.generation.get("ai_acts_as_player", False)),
            "chapter_outline":
                bool(core._cfg.generation.get("chapter_outline", True)),
            "chapter_horizon": int(core._cfg.generation.get("chapter_horizon", 4)),
            "lore_check": bool(core._cfg.generation.get("lore_check", False)),
            "lore_check_every": int(core._cfg.generation.get("lore_check_every", 1)),
            "start_reply_with": core._cfg.generation.get("start_reply_with", ""),
            "stop": core._cfg.generation.get("stop", []),
            "temperature": core._cfg.generation.get("temperature", 0.9),
            "top_p": core._cfg.generation.get("top_p", 0.95),
            "max_tokens": core._cfg.generation.get("max_tokens", 2500),
            "frequency_penalty": core._cfg.generation.get("frequency_penalty"),
            "presence_penalty": core._cfg.generation.get("presence_penalty"),
            "repetition_penalty": core._cfg.generation.get("repetition_penalty"),
            "seed": core._cfg.generation.get("seed"),
            "min_p": core._cfg.generation.get("min_p"),
            "json_mode": _json_mode(core._cfg.generation.get("json_mode")),
            "openrouter_provider": _routing_shown(core._cfg.generation.get("openrouter_provider")),
        },
        "quick_actions": _clean_quick_actions(core._cfg.raw.get("quick_actions")),
        # Your model's price per MILLION tokens. Left at 0 the app reports tokens
        # only — deliberately not a bundled price list, because those go stale and
        # a wrong number is worse than no number.
        "price_in": float(core._cfg.raw.get("price_in", 0) or 0),
        "price_out": float(core._cfg.raw.get("price_out", 0) or 0),
        # Previously web-invisible: these existed in config.yaml and the legacy
        # Tk app but had no endpoint, so semantic recall was permanently OFF and
        # the memory depth/budget could not be tuned from the main UI at all.
        "memory": {
            # the engine reads these two as on only for a real true (D-059, D-063), so that is what the switches show
            "follow_links": facts_switch(core._cfg.memory, "follow_links"),
            "tail_ties": facts_switch(core._cfg.memory, "tail_ties"),
            "character_memories": facts_switch(core._cfg.memory, "character_memories"),
            "voice_lines": core._cfg.memory.get("voice_lines") is True,
            "story_search": core._cfg.memory.get("story_search") is True,
            "background_folds": core._cfg.memory.get("background_folds") is True,
            "short_term_turns": core._cfg.memory.get("short_term_turns", 12),
            "medium_fold_after": core._cfg.memory.get("medium_fold_after", 12),
            "medium_fold_size": core._cfg.memory.get("medium_fold_size", 5),
            "long_fold_after": core._cfg.memory.get("long_fold_after", 8),
            "long_fold_size": core._cfg.memory.get("long_fold_size", 4),
            "context_budget_tokens":
                core._cfg.memory.get("context_budget_tokens", "auto"),
        },
        "retrieval": {
            "enabled": bool(core._cfg.retrieval.get("enabled", False)),
            "embed_model": core._cfg.retrieval.get("embed_model", "nomic-embed-text"),
            "top_k": core._cfg.retrieval.get("top_k", 4),
            "half_life_turns": core._cfg.retrieval.get("half_life_turns", 40),
            "min_similarity": core._cfg.retrieval.get("min_similarity", 0.25),
            "available": features.enabled("vector"),
            "profile": core._cfg.retrieval.get("profile", ""),
            "profiles": sorted((core._cfg.raw.get("profiles") or {}).keys()),
        },
    }


# The part of OpenRouter's `provider` block the Settings page writes (D-076). Other keys written by hand (only, ignore, sort ...)
# are kept as they are.
_ROUTING_KEYS = ("order", "allow_fallbacks", "data_collection", "zdr", "require_parameters")
_PROVIDER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")


def _json_mode(value):
    """False, True (one JSON object) or "schema" (the stage's exact fields, D-092): only those, spelled exactly."""
    return value if value is True or value == "schema" else False


def _routing_shown(block) -> dict:
    return dict(block) if isinstance(block, dict) else {}


def _put_routing(gen: dict, body: dict) -> None:
    """Write the page's routing choices into `generation.openrouter_provider`. A name that cannot be a provider is refused rather
    than dropped, since dropping it would loosen what the user asked for without saying so."""
    order = body.get("order")
    if isinstance(order, str):
        order = order.split(",")
    order = [str(s).strip() for s in (order if isinstance(order, list) else []) if str(s).strip()]
    bad = [s for s in order if not _PROVIDER_NAME.match(s)]
    if bad:
        raise HTTPException(400, f"not a provider name: '{bad[0][:40]}' (OpenRouter's names have no spaces, such as deepinfra)")
    only = body.get("allow_fallbacks") is False
    if only and not order:
        raise HTTPException(400, "'Use only these' needs at least one provider in the list")
    old = gen.get("openrouter_provider")
    block = {k: v for k, v in old.items() if k not in _ROUTING_KEYS} if isinstance(old, dict) else {}
    if order:
        block["order"] = order[:20]
    if only:
        block["allow_fallbacks"] = False
    if body.get("data_collection") == "deny":
        block["data_collection"] = "deny"
    for key in ("zdr", "require_parameters"):
        if body.get(key) is True:
            block[key] = True
    if block:
        gen["openrouter_provider"] = block
    elif isinstance(old, dict) or old is None:
        gen.pop("openrouter_provider", None)      # a hand-written value that is not a mapping stays, so requests keep saying so


@router.put("/api/settings")
def put_settings(body: dict):
    # Build against a COPY: a later validation failure (e.g. hosted mode with no
    # model) used to abort with 400 after already mutating the live config, so
    # the running process reported a temperature/sampler that was never written
    # to disk and silently reverted on restart.
    raw = copy.deepcopy(core._cfg.raw)
    mode = body.get("mode") if body.get("mode") in ("local", "hosted") \
        else "local"
    if "quick_actions" in body:                 # ST-30 global quick actions
        raw["quick_actions"] = _clean_quick_actions(body.get("quick_actions"))
    gen = body.get("generation") or {}
    raw.setdefault("generation", {})
    if gen.get("response_length") in ("short", "medium", "long"):
        raw["generation"]["response_length"] = gen["response_length"]
    if "trinity_brain" in gen:
        raw["generation"]["trinity_brain"] = bool(gen["trinity_brain"])
    if "use_memory_tool" in gen:
        raw["generation"]["use_memory_tool"] = bool(gen["use_memory_tool"])
    if "ai_acts_as_player" in gen:
        raw["generation"]["ai_acts_as_player"] = bool(gen["ai_acts_as_player"])
    if "chapter_outline" in gen:
        raw["generation"]["chapter_outline"] = bool(gen["chapter_outline"])
    if "lore_check" in gen:
        raw["generation"]["lore_check"] = bool(gen["lore_check"])
    if "lore_check_every" in gen and gen["lore_check_every"] not in (None, ""):
        try:
            raw["generation"]["lore_check_every"] = max(
                1, min(10, int(gen["lore_check_every"])))
        except (TypeError, ValueError):
            pass
    if "chapter_horizon" in gen and gen["chapter_horizon"] not in (None, ""):
        try:
            raw["generation"]["chapter_horizon"] = max(2, min(8, int(gen["chapter_horizon"])))
        except (TypeError, ValueError):
            pass

    # Memory depth / budget — was config-file-only, so a web user could not trade
    # history depth against context budget.
    mem = body.get("memory") or {}
    if mem:
        raw.setdefault("memory", {})
        for key in ("follow_links", "tail_ties", "story_search", "background_folds", "character_memories", "voice_lines"):
            if key in mem:
                raw["memory"][key] = mem[key] is True
        for key, lo, hi in (("short_term_turns", 2, 200),
                            ("medium_fold_after", 2, 200),
                            ("medium_fold_size", 1, 100),
                            ("long_fold_after", 1, 200),
                            ("long_fold_size", 1, 100)):
            if key in mem and mem[key] not in (None, ""):
                try:
                    raw["memory"][key] = max(lo, min(hi, int(mem[key])))
                except (TypeError, ValueError):
                    pass
        if "context_budget_tokens" in mem:
            v = mem["context_budget_tokens"]
            if isinstance(v, str) and v.strip().lower() == "auto":
                raw["memory"]["context_budget_tokens"] = "auto"
            else:
                try:
                    raw["memory"]["context_budget_tokens"] = max(1000, int(v))
                except (TypeError, ValueError):
                    pass

    # Model price per million tokens (0 = report tokens only, no cost).
    for key in ("price_in", "price_out"):
        if key in body:
            try:
                raw[key] = max(0.0, round(float(body[key] or 0), 4))
            except (TypeError, ValueError):
                pass

    # Semantic recall (vector retrieval) — a headline memory feature that was
    # permanently off for anyone who never hand-edited config.yaml.
    ret = body.get("retrieval") or {}
    if ret:
        raw.setdefault("retrieval", {})
        if "enabled" in ret:
            raw["retrieval"]["enabled"] = bool(ret["enabled"])
        if str(ret.get("embed_model", "")).strip():
            raw["retrieval"]["embed_model"] = str(ret["embed_model"]).strip()
        if "profile" in ret:
            # Which profile does the EMBEDDING (may differ from the chat model:
            # a hosted story model often has no embeddings endpoint at all).
            name = str(ret.get("profile", "") or "").strip()
            if name and name not in (raw.get("profiles") or {}):
                raise HTTPException(400, f"no such profile: {name}")
            raw["retrieval"]["profile"] = name
        for key, lo, hi, cast in (("top_k", 1, 20, int),
                                  ("half_life_turns", 1, 500, int),
                                  ("min_similarity", 0.0, 1.0, float)):
            if key in ret and ret[key] not in (None, ""):
                try:
                    raw["retrieval"][key] = max(lo, min(hi, cast(ret[key])))
                except (TypeError, ValueError):
                    pass
    # ST-22 persistent reply prefix (literal; every generated turn starts with it)
    if "start_reply_with" in gen:
        raw["generation"]["start_reply_with"] = str(gen["start_reply_with"] or "")[:300]
    # ST-24 custom stop sequences (accepts a list or newline-separated string)
    if "stop" in gen:
        stop = gen["stop"]
        if isinstance(stop, str):
            stop = stop.split("\n")
        raw["generation"]["stop"] = ([s.strip() for s in stop
                                      if isinstance(s, str) and s.strip()][:8]
                                     if isinstance(stop, list) else [])
    # ST-26 core samplers (always set; clamped to sane ranges)
    for key, lo, hi, cast in (("temperature", 0.0, 2.0, float),
                              ("top_p", 0.0, 1.0, float),
                              ("max_tokens", 1, 100000, int)):
        if key in gen and gen[key] not in (None, ""):
            try:
                raw["generation"][key] = max(lo, min(hi, cast(gen[key])))
            except (TypeError, ValueError):
                pass
    # ST-26 opt-in samplers: set within range, or clear (None/"") -> provider default
    for key, lo, hi, cast in (("frequency_penalty", -2.0, 2.0, float),
                              ("presence_penalty", -2.0, 2.0, float),
                              ("repetition_penalty", 0.0, 2.0, float),
                              ("min_p", 0.0, 1.0, float),
                              ("seed", 0, 2**31 - 1, int)):
        if key in gen:
            if gen[key] in (None, ""):
                raw["generation"].pop(key, None)
            else:
                try:
                    raw["generation"][key] = max(lo, min(hi, cast(gen[key])))
                except (TypeError, ValueError):
                    pass
    if "json_mode" in gen:
        if _json_mode(gen["json_mode"]):
            raw["generation"]["json_mode"] = _json_mode(gen["json_mode"])
        else:
            raw["generation"].pop("json_mode", None)
    if isinstance(gen.get("openrouter_provider"), dict):
        _put_routing(raw["generation"], gen["openrouter_provider"])

    if mode == "local":
        loc = body.get("local") or {}
        profile = raw.setdefault("profiles", {}).setdefault("local", {})
        profile.setdefault("base_url", "http://localhost:11434/v1")
        profile.setdefault("api_key_env", "OLLAMA_API_KEY")
        try:
            profile["context_tokens"] = max(
                models_mod.MIN_CONTEXT_TOKENS,
                int(loc.get("context_tokens",
                            profile.get("context_tokens", 16384))))
        except (TypeError, ValueError):
            pass
        director = str(loc.get("director", "")).strip()
        writer = str(loc.get("writer", "")).strip()
        keeper = str(loc.get("lorekeeper", "")).strip()
        if director:
            profile["model"] = director
        trinity = {}
        for stage, model in (("director", director), ("lorekeeper", keeper),
                             ("writer", writer)):
            if model:
                trinity[stage] = {"profile": "local", "model": model}
        # Choosing a lore-keeper model is what TURNS THE PASS ON — "(none)"
        # leaves the stage absent, so trinity.lore_llm_pass stays False.
        if keeper:
            trinity["lorekeeper"]["llm_pass"] = True
        if trinity:
            raw["trinity"] = trinity
        else:
            raw.pop("trinity", None)
        raw["active_profile"] = "local"
    else:
        ho = body.get("hosted") or {}
        model = str(ho.get("model", "")).strip()
        base_url = str(ho.get("base_url", "")).strip()
        if not model or not base_url:
            raise HTTPException(400, "hosted mode needs a model and base URL")
        try:
            ctx = max(models_mod.MIN_CONTEXT_TOKENS,
                      int(ho.get("context_tokens", 131072)))
        except (TypeError, ValueError):
            ctx = 131072
        raw.setdefault("profiles", {})["hosted"] = {
            "base_url": base_url, "model": model,
            "api_key_env": HOSTED_KEY_ENV, "context_tokens": ctx,
        }
        key = str(ho.get("api_key", "")).strip()
        if key:
            write_env({HOSTED_KEY_ENV: key})
        # Supporting stages MAY stay local while the hosted model writes. This
        # used to strip every per-stage pin unconditionally ("one big dual-mode
        # model serves every stage"), which made a hosted writer with a free
        # local Director impossible to configure from the UI even though the
        # engine has always honoured such a pin. Now: a stage the user pinned to
        # a local model is written through; a stage left blank follows hosted.
        tri = raw.get("trinity")
        tri = tri if isinstance(tri, dict) else {}
        kept = {k: {kk: vv for kk, vv in v.items()
                    if kk not in ("profile", "model")}
                for k, v in tri.items() if isinstance(v, dict)}
        for stage in ("director", "lorekeeper"):
            pin = str(ho.get(f"{stage}_local", "") or "").strip()
            if pin:
                kept.setdefault(stage, {}).update(
                    {"profile": "local", "model": pin})
        kept = {k: v for k, v in kept.items() if v}
        if kept:
            raw["trinity"] = kept
        else:
            raw.pop("trinity", None)
        raw["active_profile"] = "hosted"

    save_yaml(raw)
    _reload_config()
    return get_settings()


# ---------- ST-25 connection profiles (named connection bundles) ----------
def _profiles_saved() -> dict:
    p = core._cfg.raw.get("connection_profiles")
    return p if isinstance(p, dict) else {}


@router.get("/api/profiles")
def list_profiles():
    saved = _profiles_saved()
    active = core._cfg.raw.get("active_profile_name", "")
    return {"profiles": sorted(saved.keys()),
            "active": active if active in saved else ""}   # never a dangling pointer


@router.post("/api/profiles")
def save_profile(body: dict):
    """Snapshot the CURRENT active connection under a name."""
    name = str(body.get("name", "")).strip()
    if not name or "/" in name or "\\" in name or len(name) > 60:
        raise HTTPException(400, "profile name must be 1-60 chars with no slashes")
    raw = core._cfg.raw
    kind = raw.get("active_profile", "local")
    src = (raw.get("profiles") or {}).get(kind, {})
    # Never snapshot an empty connection: a profile without base_url/model would
    # persist a config that crashes load_config on the next boot.
    if not (src.get("base_url") and src.get("model")):
        raise HTTPException(400, "the active connection has no model/URL to save yet")
    saved = raw.setdefault("connection_profiles", {})
    saved[name] = {"kind": kind, **{k: src[k] for k in
                   ("base_url", "model", "api_key_env", "context_tokens")
                   if k in src}}
    raw["active_profile_name"] = name
    save_yaml(raw)
    _reload_config()
    return list_profiles()


@router.post("/api/profiles/activate")
def activate_profile(body: dict):
    name = str(body.get("name", "")).strip()
    saved = _profiles_saved().get(name)
    if not isinstance(saved, dict):
        raise HTTPException(404, f"no such profile: {name}")
    raw = core._cfg.raw
    kind = saved.get("kind", "local")
    raw.setdefault("profiles", {})[kind] = {k: v for k, v in saved.items()
                                            if k != "kind"}
    raw["active_profile"] = kind
    raw["active_profile_name"] = name
    save_yaml(raw)
    _reload_config()
    return get_settings()


@router.delete("/api/profiles/{name}")
def delete_profile(name: str):
    raw = core._cfg.raw
    if isinstance(raw.get("connection_profiles"), dict):
        raw["connection_profiles"].pop(name, None)
        if raw.get("active_profile_name") == name:
            raw["active_profile_name"] = ""
        save_yaml(raw)
        _reload_config()
    return list_profiles()
