"""Provider-agnostic LLM client.

Everything (local Ollama, OpenRouter, Together, ...) speaks the OpenAI-compatible
chat API, so this one client covers all of them. Only base_url / model / api_key
differ, and those come from the active profile in config.yaml.
"""
from __future__ import annotations

import contextlib
import ipaddress
import json
import re
from typing import Iterator
from urllib.parse import urlparse

from openai import OpenAI

from .config import Profile
# The pure stream-processing core lives in `streaming` (no network deps) so it can
# also run in-browser under Pyodide. Re-exported here for backwards compatibility.
from . import streaming
from .streaming import THINK_CLOSE, THINK_OPEN, ThinkFilter, filter_think  # noqa: F401


_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def is_local(base_url) -> bool:
    """True when the endpoint is a server on this machine (Ollama, llama.cpp, LM Studio ...)."""
    try:
        return (urlparse(str(base_url)).hostname or "").lower() in _LOOPBACK
    except ValueError:
        return False


def is_lan(base_url) -> bool:
    """True when the endpoint is on this machine or this network: a loopback name or address, a private or link-local
    address, or an mDNS (.local) name. Never true for a public host name, and the match is on the WHOLE host name, so
    `localhost.example.com` and `192.168.1.5.example.com` are public. It exists so that a missing API key does not hold
    back a server that takes none (LM Studio, llama.cpp), and so it must not be fooled into excusing a key at a provider."""
    base = str(base_url or "").strip()
    try:
        host = (urlparse(base if "//" in base else "//" + base).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if host in _LOOPBACK or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False                                    # a name that is not .local: a provider until shown otherwise
    return ip.is_loopback or ip.is_private or ip.is_link_local


def is_openrouter(base_url) -> bool:
    """True for OpenRouter itself, matched on the whole host name."""
    try:
        host = (urlparse(str(base_url)).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def openrouter_provider(base_url, generation) -> dict | None:
    """`generation.openrouter_provider`, sent to OpenRouter (and nowhere else) as its `provider` object: which providers may serve a
    request, and whether they may keep or train on it. It carries the user's privacy choice, so it is never dropped when a request
    fails, and a value that is not a mapping stops the request instead of going out without it (D-076)."""
    block = (generation or {}).get("openrouter_provider")
    if block in (None, "", {}) or not is_openrouter(base_url):
        return None
    if not isinstance(block, dict):
        raise ValueError("generation.openrouter_provider must be a mapping such as {zdr: true}; nothing was sent, so that your "
                         "provider settings are not ignored")
    return dict(block)


JSON_OBJECT = {"type": "json_object"}


def json_overrides(llm, messages: list[dict], schema: dict | None = None) -> dict:
    """With `generation.json_mode: true`, ask the server to hold a JSON stage's reply to one JSON object (`response_format`);
    with "schema", to the stage's exact fields when it has a schema (D-092). Only for a prompt that itself asks for JSON,
    which some providers require, and never for prose."""
    gen = getattr(llm, "gen", None)
    mode = gen.get("json_mode") if isinstance(gen, dict) else None
    if mode is not True and mode != "schema":
        return {}
    if not any("json" in str(m.get("content") or "").lower() for m in messages):
        return {}
    if mode == "schema" and schema is not None and getattr(llm, "_send_json_schema", True):
        return {"response_format": {"type": "json_schema", "json_schema": {"name": schema["name"], "strict": True,
                                                                          "schema": schema["schema"]}}}
    return {"response_format": dict(JSON_OBJECT)}


def _asks_schema(kw: dict) -> bool:
    return isinstance(kw.get("response_format"), dict) and kw["response_format"].get("type") == "json_schema"


def needs_fold(base_url, model) -> bool:
    """Does this model need fold_late_system by default? A llama-family model on a server on this machine, and nothing else.

    Measured, not assumed (D-054): llama3.1:8b through Ollama begins every reply with the word "assistant" when a system
    message follows the user's turn (6 of 6), gemma3:4b does not (0 of 6). A first version folded for EVERY local model. A fate-on
    soak on gemma3:4b then collapsed into a loop once with the fold, which looked like a cost of the fold; a later run without
    it collapsed too (D-055), so that was not shown. The fold is for the model that was measured to need it, and gemma3:4b
    gains nothing from it. qwen3, deepseek-r1 and others were not tested for the fault and keep the request as it was;
    `generation.fold_late_system: true` turns it on for one that shows it."""
    return is_local(base_url) and "llama" in str(model or "").lower()


def fold_late_system(messages: list[dict]) -> list[dict]:
    """Fold a run of system messages at the END of the request into the last user turn.

    The engine puts its per-turn directives (the chapter goal, the canon card, fate's note, the continuity pass) AFTER the
    player's action on purpose: the end of the prompt binds hardest (D-027). llama3.1:8b through Ollama renders a system
    message after a user turn as the start of ITS reply, and began every narration with the literal line "assistant"
    (6 of 6 replies with one such message, 0 of 6 with the same words inside the user turn; gemma3:4b is unaffected).
    Folding keeps the words in the same place in the prompt and makes the template read an ordinary exchange. When the
    last non-system message is not a user turn (a Continue after the narrator), the notes become a user turn of their own.
    Nothing else is touched, and the caller's list is not modified."""
    end = len(messages)
    start = end
    while start > 0 and messages[start - 1].get("role") == "system":
        start -= 1
    if start == end or start == 0:
        return messages                                 # no late system message, or only system messages
    notes = [str(m.get("content") or "").strip() for m in messages[start:]]
    note = "\n\n".join(n for n in notes if n)
    head = list(messages[:start])
    if not note:
        return head
    prev = head[-1]
    if prev.get("role") == "user" and isinstance(prev.get("content"), str):
        head[-1] = {**prev, "content": prev["content"] + "\n\n" + note}
    else:
        head.append({"role": "user", "content": note})
    return head


class LLM:
    def __init__(self, profile: Profile, generation: dict):
        self.profile = profile
        self.gen = generation
        # `generation.fold_late_system`: true or false forces it. Unset means "only where it is known to be needed" (see
        # needs_fold): every other model keeps the request exactly as it always was.
        forced = generation.get("fold_late_system") if isinstance(generation, dict) else None
        self.fold_late = forced if isinstance(forced, bool) else needs_fold(profile.base_url, profile.model)
        self.client = OpenAI(
            base_url=profile.base_url,
            api_key=profile.api_key,
            default_headers=profile.extra_headers or None,
            # The SDK's defaults are read=600s with max_retries=2, so a stalled
            # request could occupy the turn lock for ~30 MINUTES before failing.
            # That is indistinguishable from a hang, and it lands where it hurts
            # most: the fold runs AFTER the prose has streamed, so the reader is
            # left staring at finished text with a dead UI.
            #
            # Generous, not tight: a fold legitimately generates ~4,300 tokens
            # (measured on a real save), which is minutes on a slow local model.
            # The point is a ceiling that exists, not a short one.
            timeout=request_timeout(generation),
            max_retries=1,
        )
        # --- token accounting -------------------------------------------
        # The provider already tells us exactly what each call cost; we used to
        # drop those frames on the floor and estimate from character counts
        # instead. `on_usage` is set by the Engine to persist a record; `stage`
        # says which part of the pipeline is spending (writer, director, fold,
        # plan, lore, tool), so the cost of the optional brains is visible
        # rather than inferred.
        self.last_usage: dict | None = None
        self.on_usage = None
        self.stage = "writer"
        self._ask_usage = True     # cleared if the provider rejects the option
        # Same pattern for `reasoning`: an OpenRouter/OpenAI extension that a
        # plain llama.cpp or Ollama endpoint will 400 on. One rejection turns it
        # off for the life of this client rather than breaking every turn.
        self._send_reasoning = True
        # And for the two settings of D-076. `on_notice` is set by the Engine, so a
        # setting the server would not take is said in the story's health log.
        self._send_min_p = True
        self._send_json_format = True
        self._send_json_schema = True
        self.on_notice = None

    @contextlib.contextmanager
    def as_stage(self, stage: str):
        """Label every call made inside the block. Restores the previous label,
        so nesting (a fold triggered inside a turn) reports honestly."""
        prev = self.stage
        self.stage = stage
        try:
            yield
        finally:
            self.stage = prev

    def _record(self, usage) -> None:
        if usage is None:
            return
        rec = {
            "stage": self.stage,
            "model": self.profile.model,
            "in": int(getattr(usage, "prompt_tokens", 0) or 0),
            "out": int(getattr(usage, "completion_tokens", 0) or 0),
        }
        # A cached-prompt discount is worth seeing: it is most of the bill on a
        # long story, where the system block barely changes between turns.
        details = getattr(usage, "prompt_tokens_details", None)
        cached = getattr(details, "cached_tokens", None) if details else None
        if cached:
            rec["cached"] = int(cached)
        self.last_usage = rec
        if self.on_usage:
            try:
                self.on_usage(rec)
            except Exception:  # noqa: BLE001 — accounting must never kill a turn
                pass

    def _create(self, want_usage: bool, **kw):
        if want_usage:
            kw["stream_options"] = {"include_usage": True}
        return self.client.chat.completions.create(**kw)

    def _create_stream(self, **kw):
        """Ask for usage, and stop sending an optional extension a server won't have.

        `stream_options` is an OpenAI extension; some OpenAI-compatible servers
        reject the unknown field with a 400. That must not break generation, so
        one 400 downgrades this client for the rest of its life and the turn
        proceeds without accounting. `reasoning`, `min_p` and `response_format`
        are given up the same way. OpenRouter's `provider` block never is: see
        openrouter_provider.
        """
        want = self._ask_usage
        try:
            return self._create(want, **kw)
        except Exception as e:  # noqa: BLE001 — inspected, then re-raised
            if not _may_be_rejection(e):
                raise                      # a real failure: auth, network, model
            # An extension the error names goes first: losing it is a smaller loss
            # than losing token accounting, and dropping both on one 400 would
            # blind the usage log for a rejection that was never about usage.
            named = self._drop_named(e, kw)
            if named is not None:
                return self._create_stream(**named)
            if want:
                self._ask_usage = False
                return self._create_stream(**kw)
            return self._retry_bare(lambda **k: self._create(False, **k), kw, e)

    def _create_plain(self, **kw):
        """A call without streaming (the memory tool's loop), with the same care for an extension the server won't take."""
        try:
            return self.client.chat.completions.create(**kw)
        except Exception as e:  # noqa: BLE001 — inspected, then re-raised
            if not _may_be_rejection(e):
                raise
            named = self._drop_named(e, kw)
            if named is not None:
                return self._create_plain(**named)
            return self._retry_bare(self.client.chat.completions.create, kw, e)

    def _drop_named(self, error, kw: dict) -> dict | None:
        """The request without the optional extension the error names, which this client stops sending; None when it names none."""
        text = str(error).lower()
        eb = kw.get("extra_body") or {}
        if "reasoning" in text and self._send_reasoning and "reasoning" in eb:
            self._send_reasoning = False
            return _without_reasoning(kw)
        if "min_p" in text and "min_p" in eb:
            self._send_min_p = False
            self._notice(f"min_p is off for this model: {str(error)[:200]}")
            return _without_extra(kw, "min_p")
        if _asks_schema(kw) and any(s in text for s in ("response_format", "schema", "structured output", "json mode",
                                                         "json_mode", "json_object")):
            # Ask for plain JSON instead first: losing the exact fields costs less than losing JSON altogether.
            self._send_json_schema = False
            self._notice(f"exact JSON fields (a schema) are off for this model, plain JSON is asked instead: "
                         f"{str(error)[:200]}")
            return {**kw, "response_format": dict(JSON_OBJECT)}
        if "response_format" in kw and any(s in text for s in ("response_format", "json_object", "json mode", "json_mode")):
            self._send_json_format = False
            self._notice(f"strict JSON replies are off for this model: {str(error)[:200]}")
            return {k: v for k, v in kw.items() if k != "response_format"}
        return None

    def _retry_bare(self, send, kw: dict, error):
        """The last try, without `min_p` and `response_format` for an error that named neither. They are given up only if that works:
        a request that fails either way (too long, a bad model name) must not cost the settings for the rest of the session. A
        schema is first swapped for plain JSON, so a server that only dislikes schemas keeps the rest."""
        if _asks_schema(kw):
            try:
                resp = send(**{**kw, "response_format": dict(JSON_OBJECT)})
            except Exception as e:  # noqa: BLE001 — inspected, then re-raised or tried bare
                if not _may_be_rejection(e):
                    raise
                kw = {**kw, "response_format": dict(JSON_OBJECT)}
            else:
                self._send_json_schema = False
                self._notice(f"the server took the request with plain JSON in place of a schema, so this model is asked that "
                             f"from now on: {str(error)[:200]}")
                return resp
        bare = _without_extra(kw, "min_p")
        bare.pop("response_format", None)
        removed = [name for name, there in (("min_p", "min_p" in (kw.get("extra_body") or {})),
                                            ("response_format", "response_format" in kw)) if there]
        if not removed:
            raise error
        resp = send(**bare)
        if "min_p" in removed:
            self._send_min_p = False
        if "response_format" in removed:
            self._send_json_format = False
        self._notice(f"the server took the request only without {' and '.join(removed)}, so this model gets neither from now on: "
                     f"{str(error)[:200]}")
        return resp

    def _notice(self, message: str) -> None:
        if self.on_notice:
            try:
                self.on_notice(message)
            except Exception:  # noqa: BLE001 — logging must never kill a turn
                pass

    def _params(self, **overrides) -> dict:
        g = self.gen
        p = {
            "temperature": g.get("temperature", 0.9),
            "top_p": g.get("top_p", 0.95),
            "max_tokens": g.get("max_tokens", 700),
        }
        # ST-24 custom stop sequences (accepts a list or a single string).
        stop = g.get("stop")
        if stop:
            p["stop"] = stop if isinstance(stop, list) else [stop]
        # ST-26 sampler surface — the OpenAI-standard subset, only sent when the
        # user opted in (unset = provider default, no behavior change).
        for k in ("frequency_penalty", "presence_penalty", "seed"):
            if g.get(k) is not None:
                p[k] = g[k]
        p.update(overrides)
        # repetition_penalty is non-standard, so it rides extra_body, for servers that take it without breaking strict
        # OpenAI schemas. Ollama's OpenAI endpoint ignores it, and min_p too (measured, D-076). Merged AFTER
        # overrides (and via setdefault) so a caller's own extra_body isn't clobbered
        # and can still win on the same key.
        # Thinking control. Until this existed nothing here ever sent a
        # `reasoning` key, so a model's DEFAULT behaviour was what you got and
        # could not be changed from inside the app — filter_think strips <think>
        # only AFTER those tokens are generated and billed. Measured on
        # OpenRouter: deepseek-v4-flash defaults to "high" effort, and
        # ling-3.0-flash / qwen3.7-flash carry "default_enabled": true, so they
        # reasoned on every call at roughly a 4.5x multiplier on output billing.
        #
        # Reasoning also eats the OUTPUT budget before the JSON arrives, which is
        # the failure JSON_MIN_TOKENS / JSON_RETRY_CEILING exist to survive.
        #
        # Config shape (generation.reasoning), all optional:
        #   false / "off" / "none"  -> {"enabled": false}
        #   "low"|"medium"|"high"|"minimal"|"xhigh" -> {"effort": ...}
        #   a dict                  -> passed through verbatim
        # Absent means send nothing, which is the old behaviour exactly.
        block = _reasoning_block(g.get("reasoning"))
        if block is not None and self._send_reasoning:
            p.setdefault("extra_body", {})
            p["extra_body"] = {**p["extra_body"], "reasoning": block}                 if p.get("extra_body") else {"reasoning": block}
        extras = {}
        if g.get("repetition_penalty") is not None:
            extras["repetition_penalty"] = g["repetition_penalty"]
        if g.get("min_p") is not None and self._send_min_p:
            extras["min_p"] = g["min_p"]
        route = openrouter_provider(self.profile.base_url, g)
        if route:
            extras["provider"] = route
        if extras:
            eb = dict(p.get("extra_body") or {})
            for key, value in extras.items():
                eb.setdefault(key, value)
            p["extra_body"] = eb
        if not self._send_json_format:
            p.pop("response_format", None)
        elif not self._send_json_schema and _asks_schema(p):
            p["response_format"] = dict(JSON_OBJECT)
        return p

    def _wire(self, messages: list[dict]) -> list[dict]:
        """The messages as they go over the wire (see fold_late_system)."""
        return fold_late_system(messages) if self.fold_late else messages

    def _raw_stream(self, messages: list[dict], params: dict) -> Iterator[str]:
        resp = self._create_stream(
            model=self.profile.model,
            messages=self._wire(messages),
            stream=True,
            **params,
        )
        for chunk in resp:
            # The usage frame arrives last and carries no choices — this is the
            # exact frame the old code skipped, and it holds the real numbers.
            self._record(getattr(chunk, "usage", None))
            if not getattr(chunk, "choices", None):
                continue   # usage/keep-alive frames arrive with empty choices
            delta = chunk.choices[0].delta
            yield getattr(delta, "content", None) or ""

    def stream(self, messages: list[dict], **overrides) -> Iterator[str]:
        """Yield visible text chunks, suppressing <think>...</think> reasoning."""
        params = self._params(**overrides)
        yield from filter_think(self._raw_stream(messages, params))

    def complete(self, messages: list[dict], **overrides) -> str:
        return "".join(self.stream(messages, **overrides))

    def complete_with_tools(self, messages: list[dict], tools: list[dict],
                            dispatch, max_rounds: int = 3, **overrides) -> str:
        """Run a tool-calling loop: let the model call tools (via `dispatch`) until
        it produces a final answer. Used for the optional memory-lookup tool on
        capable/hosted models. Not streamed."""
        params = self._params(**overrides)
        params.pop("response_format", None)     # many servers refuse JSON mode alongside tools
        convo = list(self._wire(messages))
        for _ in range(max_rounds):
            resp = self._create_plain(
                model=self.profile.model, messages=convo,
                tools=tools, tool_choice="auto", **params,
            )
            self._record(getattr(resp, "usage", None))
            msg = resp.choices[0].message
            calls = getattr(msg, "tool_calls", None)
            if not calls:
                return _strip_think_text(msg.content or "")
            convo.append({
                "role": "assistant", "content": msg.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.function.name,
                                  "arguments": c.function.arguments}}
                    for c in calls
                ],
            })
            for c in calls:
                try:
                    args = json.loads(c.function.arguments or "{}")
                except ValueError:      # see extract_json: a huge int literal
                    args = {}           # raises a bare ValueError, not a decode error
                result = dispatch(c.function.name, args)
                convo.append({"role": "tool", "tool_call_id": c.id,
                              "content": str(result)})
        # ran out of rounds: force a final answer without tools
        resp = self._create_plain(
            model=self.profile.model, messages=convo, **params,
        )
        self._record(getattr(resp, "usage", None))
        return _strip_think_text(resp.choices[0].message.content or "")


def stage(llm, name: str):
    """Label an LLM's calls, tolerating a client that isn't a full LLM.

    Trinity, the summarizer and the planner all accept an injected client (a
    pinned per-stage model, or a stub in the tests). Accounting is a nicety, so
    a client without `as_stage` just doesn't get labelled — it must never turn
    into an AttributeError mid-turn.
    """
    fn = getattr(llm, "as_stage", None)
    return fn(name) if callable(fn) else contextlib.nullcontext()


def _strip_think_text(text: str) -> str:
    return "".join(filter_think(iter([text])))


def extract_json(text: str) -> dict | None:
    """Pull a JSON dict out of arbitrary model text. Returns None if there isn't
    one.

    Now genuinely brace-balanced (streaming.json_objects), which is what this
    docstring always claimed. It used to be `re.compile(r"\\{.*\\}", re.DOTALL)`
    — greedy, first brace to LAST brace — so a model that wrote valid JSON and
    then added a closing sentence containing a brace produced no object at all.

    It takes the first candidate that PARSES rather than the first that exists,
    because a reasoning model often narrates a brace before committing to the
    real object ("I'll return {scene_summary: ...} shaped output:"). Stopping at
    the first balanced span would hand back that sketch instead of the answer.
    """
    for raw in streaming.json_objects(text):
        try:
            obj = json.loads(raw)
        except ValueError:
            # ValueError, not JSONDecodeError: json.loads also raises a BARE
            # ValueError for an integer literal past Python's 4300-digit
            # conversion limit ({"day": 9999...}, the degenerate
            # digit-repetition failure mode). That escaped this function and
            # killed the turn with an uncaught exception and an EMPTY health
            # log — invariant 2 both ways at once. JSONDecodeError is a
            # ValueError subclass, so this still covers it.
            continue
        if isinstance(obj, dict):
            return obj
    return None


# JSON stages on reasoning models (qwen3 etc.) need headroom: the server-side
# thinking spends 1-2k tokens BEFORE the JSON — and scales with payload size (a
# live threads-stage run truncated even at 4096) — so a too-small budget cuts the
# object mid-brace (finish=length), which then looks like "the model failed".
JSON_MIN_TOKENS = 8192

# Wall clock for ONE model request, seconds. Overridable per install via
# generation.request_timeout_s for a very slow local model on a big fold.
REQUEST_TIMEOUT_S = 300


def _may_be_rejection(e) -> bool:
    """Could this failure be a server turning down an optional field? Auth, network and server errors are not."""
    status = getattr(e, "status_code", None)
    text = str(e).lower()
    return status in (400, 422) or "stream_options" in text or "unknown" in text or "unsupported" in text


def _without_reasoning(kw: dict) -> dict:
    """A copy of the request kwargs with the `reasoning` extension removed, for
    the retry after a provider rejects it."""
    return _without_extra(kw, "reasoning")


def _without_extra(kw: dict, name: str) -> dict:
    """A copy of the request kwargs without one `extra_body` field."""
    eb = kw.get("extra_body")
    if not isinstance(eb, dict) or name not in eb:
        return dict(kw)
    trimmed = {k: v for k, v in eb.items() if k != name}
    out = dict(kw)
    if trimmed:
        out["extra_body"] = trimmed
    else:
        out.pop("extra_body", None)
    return out


REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")


def _reasoning_block(raw) -> dict | None:
    """Normalise `generation.reasoning` into the OpenRouter/OpenAI shape.

    Returns None for "say nothing", which must stay the default: sending
    `{"enabled": true}` where the user expressed no preference would turn
    thinking ON for models that default it off.

    Note what this CANNOT do. A model whose catalogue entry says
    `{"mandatory": true}` (aion-labs/aion-2.0, aion-3.0) reasons regardless —
    the key is accepted and ignored. Disabling only works where the provider
    reports reasoning as optional.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, bool):
        return {"enabled": raw}
    s = str(raw).strip().lower()
    if s in ("off", "none", "false", "no", "disabled"):
        return {"enabled": False}
    if s in ("on", "true", "yes", "enabled"):
        return {"enabled": True}
    if s in REASONING_EFFORTS:
        return {"effort": s}
    return None                 # unrecognised -> behave as if unset


def request_timeout(generation: dict | None) -> float:
    """Per-request ceiling. Floored at 30s so a typo cannot make every call fail
    instantly, which would look exactly like the model being unreachable."""
    try:
        return max(30.0, float((generation or {}).get("request_timeout_s",
                                                      REQUEST_TIMEOUT_S)))
    except (TypeError, ValueError):
        return float(REQUEST_TIMEOUT_S)

# 8192 is not always enough either, and chasing the number upward is a losing
# game — reasoning length scales with the payload, and a fold's payload grows
# with the story. The retry has to be able to RECOVER instead.
#
# Measured on qwen3:4b: scene fold 1 failed "JSON truncated (unclosed brace)",
# scene fold 2 failed "model returned empty output" — both at the 8192 floor, and
# both permanent, because a fold is one-way and its pointer advances regardless.
# Isolated, the same call at a 1176-token prompt succeeded while spending ~2861
# tokens on reasoning before 300 characters of JSON; a real fold prompt is
# several times larger.
#
# The old retry could not have helped: it re-sent at the SAME budget with a nudge
# ("That was not valid JSON"), so a truncation failure truncated identically the
# second time. Escalating the ceiling is what makes the retry mean something.
JSON_RETRY_CEILING = 24576

# The prose edition of the same disease lives in config.prose_tokens /
# REASONING_HEADROOM. It used to be a PROSE_MIN_TOKENS constant here, which was
# imported by trinity.py and then never used — the call site hardcoded a 1024
# floor that could not engage — so the bug it was written for stayed live.


def without_nulls(value):
    """A schema reply without its nulls: "or null" is how a strict schema says optional (D-092), and the app reads a missing
    field, not an empty one."""
    if isinstance(value, dict):
        return {k: without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [without_nulls(v) for v in value if v is not None]
    return value


def emit_json_ex(llm, system: str, payload: str = "", retry: int = 1,
                 messages: list[dict] | None = None, schema: dict | None = None,
                 **overrides) -> tuple[dict | None, str | None]:
    """Structured-emit with error reporting: returns (obj, None) on success or
    (None, reason) on failure — callers decide whether to degrade or surface it.

    The reusable seam shared by the summarizer, the scenario generator, and the
    Trinity Brain. Takes any object exposing `.complete(messages)` (the real LLM or
    a test stub). Pass `messages=` to keep a full conversation (e.g. the Director
    needs the story history); else system+payload builds a 2-message convo. Bumps
    max_tokens to JSON_MIN_TOKENS so reasoning can't starve the JSON output."""
    convo = list(messages) if messages is not None else [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]
    # Only the real client gets the token bump — test stubs often define a bare
    # complete(messages) and must keep working without kwargs.
    if hasattr(llm, "gen"):
        overrides.setdefault(
            "max_tokens", max(JSON_MIN_TOKENS,
                              int(llm.gen.get("max_tokens", 0) or 0)))
        for key, value in json_overrides(llm, convo, schema).items():
            overrides.setdefault(key, value)
    err = "no attempts made"
    for _ in range(retry + 1):
        try:
            text = llm.complete(convo, **overrides)
        except Exception as e:  # noqa: BLE001 — network/model failure -> no JSON
            return None, f"model call failed: {e}"
        obj = extract_json(text)
        if obj is not None:
            return (without_nulls(obj) if schema is not None else obj), None
        tail = text.strip()[-80:].replace("\n", " ")
        # Two of these three mean "the model ran out of room", not "the model got
        # it wrong", and they are the two that actually happen on a reasoning
        # model. They need a bigger budget, not a scolding.
        starved = False
        if "{" in text and text.count("{") > text.count("}"):
            err = (f"JSON truncated (unclosed brace — likely max_tokens too small "
                   f"for a reasoning model); tail: …{tail}")
            starved = True
        elif not tail:
            err = "model returned empty output"
            starved = True
        else:
            err = f"no valid JSON in output; tail: …{tail}"
        if starved and overrides.get("max_tokens"):
            # Raise the ceiling for the next attempt. This is a cap, not a target:
            # a model that finishes early still finishes early, so the only cost
            # of headroom is the room to not fail.
            grown = min(JSON_RETRY_CEILING, int(overrides["max_tokens"]) * 2)
            if grown > overrides["max_tokens"]:
                overrides["max_tokens"] = grown
                err += f" [retrying at max_tokens={grown}]"
        convo.append({"role": "user", "content": (
            "Your previous reply ran out of room before the JSON was finished. "
            "Answer again with a SHORT JSON object and nothing else — keep every "
            "string brief." if starved else
            "That was not valid JSON. Return ONLY the JSON object, nothing else.")})
    return None, err


def emit_json(llm, system: str, payload: str, retry: int = 1,
              **overrides) -> dict | None:
    """Back-compat wrapper: emit_json_ex minus the error reason."""
    obj, _ = emit_json_ex(llm, system, payload, retry, **overrides)
    return obj
