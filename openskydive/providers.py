"""Planner providers: turn (instruction, latest frame) into Actions.

Providers never execute anything and never retain frames. Three backends:

- ``MockProvider`` — deterministic, offline, no key (default/demo/CI).
- ``OpenAICompatibleProvider`` — any OpenAI-compatible chat endpoint the
  user configures with *their own* key (env ``OPENAI_API_KEY`` etc.).
- ``DexterProvider`` — optional Steelman Labs Dexter-1 0.8B VLA server
  (``ws://127.0.0.1:8765/ws``); gestures are mapped to Actions and still
  pass the safety guard. See ``docs/DEXTER.md``.
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.request
import uuid

from .actions import Action
from .frames import Frame, frame_png


class ProviderError(RuntimeError):
    pass


def _centre(frame: Frame) -> tuple[int, int]:
    return (max(0, frame.width // 2), max(0, frame.height // 2)) if frame.width else (640, 400)


class MockProvider:
    """Deterministic keyword planner for demos/tests (no vision, no network)."""

    name = "mock"

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Frame-sequence entry point (F1): the mock planner is
        keyword-based and frame-content-independent except for the
        centre point, so it plans from the newest frame."""
        if not frames:
            return []
        return self.plan(instruction, frames[-1], history)

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        script = self._script(instruction, frame)
        # History-aware step planner: the session re-asks after every
        # action with a fresh frame; return only the NEXT unexecuted
        # action so the loop is closed (perceive -> act -> perceive).
        from collections import Counter
        done = Counter(history)
        for action in script:
            if done[action.describe()] > 0:
                done[action.describe()] -= 1
            else:
                return [action]
        return []

    def _script(self, instruction: str, frame: Frame) -> list[Action]:
        text = instruction.strip()
        low = text.lower()
        cx, cy = _centre(frame)
        acts: list[Action] = []

        m = re.search(r"delete (?:the )?file (\S+)", low)
        if m:
            return [Action("delete_file", {"target": m.group(1)}, self.name)]
        m = re.search(r"send (?:a )?(?:message|email)(?: to \S+)?: (.+)", text, re.I)
        if m:
            return [Action("send_message", {"text": m.group(1)}, self.name)]

        _COLORS = {"black", "white", "red", "green", "blue", "yellow",
                   "purple", "orange", "pink", "cyan", "magenta", "gray", "grey"}
        style: dict = {}
        m = re.search(r"background(?:\s+colou?r)?\s+(?:to\s+)?([a-z]+)", low)
        if m and m.group(1) in _COLORS:
            style["bg"] = m.group(1)
        m = re.search(r"(?:text\s+colou?r|make the text)\s+(?:to\s+)?([a-z]+)", low)
        if m and m.group(1) in _COLORS:
            style["fg"] = m.group(1)
        m = re.search(r"font size (\d+)", low)
        if m:
            style["font_size"] = int(m.group(1))
        elif re.search(r"\b(bigger|larger|enlarge)\b", low):
            style["font_size"] = 18
        elif re.search(r"\b(smaller|reduce)\b", low):
            style["font_size"] = 10
        if style:
            return [Action("overlay_style", style, self.name)]

        m = re.search(r"open ([a-z0-9 ._-]+?)(?:,| and |$)", low)
        if m:
            acts.append(Action("open_app", {"app": m.group(1).strip()}, self.name))

        m = re.search(r"(?:circle|highlight|annotate).{0,40}?(?:at (\d+)[ ,](\d+)|save button|button)", low)
        if m:
            x = int(m.group(1)) if m.group(1) else cx
            y = int(m.group(2)) if m.group(2) else cy
            acts.append(Action("annotate", {"x": x, "y": y, "radius": 28,
                                            "label": "here"}, self.name))

        m = re.search(r"click(?: at (\d+)[ ,](\d+))?", low)
        if m:
            x = int(m.group(1)) if m.group(1) else cx
            y = int(m.group(2)) if m.group(2) else cy
            acts.append(Action("move", {"x": x, "y": y}, self.name))
            acts.append(Action("click", {"x": x, "y": y}, self.name))

        m = re.search(r"(?:type|write|say) (.+?)(?: and circle|$)", text, re.I)
        if m and not re.search(r"\bclick\b", low.split("type")[0]):
            acts.append(Action("type", {"text": m.group(1).strip() + "\n"}, self.name))

        if not acts:
            acts.append(Action("move", {"x": cx, "y": cy}, self.name))
            acts.append(Action("overlay_text",
                               {"text": f"Working on: {text[:80]}"}, self.name))
        return acts


_SYSTEM = (
    "You are the planner of a desktop computer-use agent. Reply with ONLY "
    "JSON: {\"actions\":[{\"kind\":..., ...args}]}. Allowed kinds: move, "
    "click, double_click, right_click, drag, scroll, type, key, wait, "
    "open_app, annotate, overlay_text. Coordinates are integer pixels. "
    "Never ask for passwords or credentials."
)


class OpenAICompatibleProvider:
    name = "openai-compatible"

    def __init__(self, api_key: str, base_url: str = "https://api.openai.com/v1",
                 model: str = "gpt-4o-mini", timeout: float = 30.0, transport=None):
        self.api_key, self.base_url = api_key, base_url.rstrip("/")
        self.model, self.timeout, self.transport = model, timeout, transport
        # Stable per-provider routing id (required by OpenCode Go/Zen
        # endpoints: HTTP 400 MissingSessionID without it).
        self._session_id = uuid.uuid4().hex

    @classmethod
    def from_env(cls) -> "OpenAICompatibleProvider":
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise ProviderError(
                "OPENAI_API_KEY is not set. Set it (your own key) or use "
                "--backend mock for offline/demo mode.")
        raw_timeout = os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30")
        try:
            timeout = float(raw_timeout)
        except ValueError as exc:
            raise ProviderError(
                f"invalid OPENSKYDIVE_PROVIDER_TIMEOUT: {raw_timeout!r}") from exc
        return cls(key,
                   os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                   os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                   timeout=timeout)

    def _http(self, payload: dict) -> dict:
        if self.transport is not None:
            return self.transport(payload)
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/126.0 Safari/537.36",
                     "x-opencode-session": self._session_id,
                     "Authorization": f"Bearer {self.api_key}"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode())

    def _call_messages(self, messages: list[dict]) -> list[Action]:
        payload = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
        }
        try:
            data = self._http(payload)
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"provider request/parse failed: {exc}") from exc
        return [Action.from_dict(a, self.name) for a in parsed.get("actions", [])]

    def _history_messages(self, history) -> list[dict]:
        return [{"role": "assistant", "content": str(past)}
                for past in list(history)[-10:]]

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        image = base64.b64encode(frame_png(frame)).decode()
        messages = ([{"role": "system", "content": _SYSTEM}]
                    + self._history_messages(history)
                    + [{"role": "user", "content": [
                        {"type": "text", "text": instruction},
                        {"type": "image_url",
                         "image_url": {"url": f"data:image/png;base64,{image}"}},
                    ]}])
        return self._call_messages(messages)

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Model-facing frame stream (F1): send a chronological sequence
        of recent frames — each labelled with seq + timestamp so the
        model gets motion and passage-of-time context — in one request,
        instead of only the newest PNG. This is still one request per
        plan step (not token-level streaming while acting); see SPEC F1.
        """
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        t0 = frames[0].timestamp
        timing = "\n".join(
            f"frame seq={f.seq} timestamp={f.timestamp:.3f} "
            f"(t+{f.timestamp - t0:.3f}s)"
            for f in frames)
        content: list[dict] = [
            {"type": "text", "text": instruction},
            {"type": "text", "text":
             "Recent desktop frames in chronological order "
             f"(oldest first, newest last):\n{timing}"},
        ]
        for f in frames:
            image = base64.b64encode(frame_png(f)).decode()
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{image}"}})
        messages = ([{"role": "system", "content": _SYSTEM}]
                    + self._history_messages(history)
                    + [{"role": "user", "content": content}])
        return self._call_messages(messages)


_GESTURE_KIND = {
    "move": "move", "hold": "wait", "click": "click",
    "double_click": "double_click", "doubleclick": "double_click",
    "right_click": "right_click", "scroll_up": "scroll", "scroll_down": "scroll",
}


def gestures_to_actions(gestures: list[dict], source: str = "dexter") -> list[Action]:
    acts: list[Action] = []
    for g in gestures:
        kind = _GESTURE_KIND.get(str(g.get("gesture", "")).lower())
        if kind is None:
            continue  # unknown gesture: drop, never guess-execute
        args: dict = {}
        for axis in ("x", "y"):
            if axis in g:
                args[axis] = int(g[axis])  # raises on non-numeric — caller wraps
        if kind == "scroll":
            args["direction"] = "up" if "up" in str(g.get("gesture", "")).lower() else "down"
            args.setdefault("amount", 3)
        acts.append(Action(kind, args, source))
    out: list[Action] = []
    for i, act in enumerate(acts):
        if (act.kind == "move" and i + 1 < len(acts)
                and acts[i + 1].kind in ("click", "double_click", "right_click")
                and acts[i + 1].args.get("x") == act.args.get("x")
                and acts[i + 1].args.get("y") == act.args.get("y")):
            continue  # executor positions the pointer for the click itself
        out.append(act)
    return out


class DexterProvider:
    """Dexter-1 VLA server client (optional; see docs/DEXTER.md).

    ``transport(instruction, png_bytes) -> dict`` is injectable for tests.
    The default transport uses the third-party ``websockets`` package
    against ``OPENSKYDIVE_DEXTER_WS_URL`` and says so plainly if absent.
    """

    name = "dexter"

    def __init__(self, url: str | None = None, transport=None):
        self.url = url or os.environ.get("OPENSKYDIVE_DEXTER_WS_URL",
                                         "ws://127.0.0.1:8765/ws")
        try:
            self.timeout = float(
                os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30"))
        except ValueError:
            self.timeout = 30.0
        self.transport = transport
        if self.transport is None and os.environ.get("OPENSKYDIVE_DEXTER_CMD"):
            self.transport = self._command_transport
        self._prev_png: bytes | None = None  # in-memory only (200 ms-earlier frame)

    def _command_transport(self, instruction: str, png: bytes) -> dict:
        """Bridge to a real Dexter client process (OPENSKYDIVE_DEXTER_CMD):
        JSON {instruction, frame_png_b64, prev_frame_png_b64} on stdin,
        JSON {gestures|actions, status} on stdout. This is how the
        Steelman client/MCP is attached without bundling their code."""
        import shlex
        import subprocess
        argv = shlex.split(os.environ["OPENSKYDIVE_DEXTER_CMD"])
        payload = {
            "instruction": instruction,
            "frame_png_b64": base64.b64encode(png).decode(),
            "prev_frame_png_b64": (base64.b64encode(self._prev_png).decode()
                                   if self._prev_png else None),
        }
        r = subprocess.run(argv, input=json.dumps(payload), capture_output=True,
                           text=True, timeout=self.timeout or 60)
        if r.returncode != 0:
            raise ProviderError(
                f"dexter command failed ({r.returncode}): {(r.stderr or '').strip()[:200]}")
        try:
            return json.loads(r.stdout)
        except Exception as exc:
            raise ProviderError(f"dexter command returned non-JSON: {exc}") from exc

    def _ws_transport(self, instruction: str, png: bytes) -> dict:
        try:
            import asyncio
            import websockets.sync.client as ws_client
        except ImportError as exc:
            raise ProviderError(
                "Dexter backend needs the 'websockets' package and a running "
                "Dexter server (Steelman-Labs/dexter, ws://127.0.0.1:8765/ws). "
                "See docs/DEXTER.md.") from exc

        async def _call():
            with ws_client.connect(self.url, timeout=self.timeout) as ws:
                ws.send(json.dumps({
                    "instruction": instruction,
                    "frame_png_b64": base64.b64encode(png).decode(),
                    "prev_frame_png_b64": (base64.b64encode(self._prev_png).decode()
                                           if self._prev_png else None),
                }))
                return json.loads(ws.recv(timeout=self.timeout))

        return asyncio.run(_call())

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        png = frame_png(frame)
        try:
            resp = (self.transport or self._ws_transport)(instruction, png)
            gestures = resp.get("gestures") or resp.get("actions") or []
            acts = gestures_to_actions(gestures, self.name)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"dexter request failed: {exc}") from exc
        self._prev_png = png
        status = str(resp.get("status", "")).lower()
        if status == "impossible":
            acts.append(Action("overlay_text",
                               {"text": "Dexter reports this task is impossible"},
                               self.name))
        return acts

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Dexter perceives motion from newest + previous frame: seed
        prev from the second-newest streamed frame, then plan newest."""
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        if len(frames) >= 2:
            self._prev_png = frame_png(frames[-2])
        return self.plan(instruction, frames[-1], history)


class FallbackProvider:
    """Try providers in order; first success wins, failures collected.

    A provider returning [] (planner-done) is a success, not a failure.
    Every returned action still passes the session safety guard."""

    name = "fallback"

    def __init__(self, providers):
        self.providers = list(providers)
        self.errors: list[str] = []

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        errors = []
        for provider in self.providers:
            try:
                return provider.plan(instruction, frame, history)
            except Exception as exc:
                errors.append(
                    f"{getattr(provider, 'name', type(provider).__name__)}: {exc}")
        self.errors = errors
        raise ProviderError(
            "all fallback providers failed: " + "; ".join(errors))

    def plan_stream(self, instruction: str, frames: list[Frame],
                    history: list[str]) -> list[Action]:
        """Stream variant: each provider's plan_stream if it has one,
        else its plan() on the newest frame. First success wins."""
        if not frames:
            raise ProviderError("plan_stream needs at least one frame")
        errors = []
        for provider in self.providers:
            try:
                stream = getattr(provider, "plan_stream", None)
                if stream is not None:
                    return stream(instruction, frames, history)
                return provider.plan(instruction, frames[-1], history)
            except Exception as exc:
                errors.append(
                    f"{getattr(provider, 'name', type(provider).__name__)}: {exc}")
        self.errors = errors
        raise ProviderError(
            "all fallback providers failed: " + "; ".join(errors))


def _probe_dexter_ws(url: str, timeout: float = 1.0) -> None:
    import socket
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return
    except OSError as exc:
        raise ProviderError(
            f"dexter server unreachable at {url} ({exc}); start it per "
            "docs/DEXTER.md or use --backend fallback/mock") from exc


class RealtimeAudioProvider:
    """Realtime-audio adapter (experimental): sends audio chunks and/or
    text instructions as Realtime-style events through an injectable
    transport and maps function-call responses back to Actions.
    Default transport is a websockets client (needs `websockets`,
    OPENAI_API_KEY and OPENSKYDIVE_REALTIME_URL); tests inject fakes.
    Frame content is ignored (text/audio only) — see SPEC F2."""

    name = "realtime-audio"

    def __init__(self, transport=None, url: str | None = None):
        self.transport = transport
        self.url = url or os.environ.get("OPENSKYDIVE_REALTIME_URL", "")
        try:
            self.timeout = float(os.environ.get("OPENSKYDIVE_PROVIDER_TIMEOUT", "30"))
        except ValueError:
            self.timeout = 30.0

    def _ws_transport(self, events: list[dict]) -> list[dict]:
        try:
            import asyncio
            import websockets.sync.client as ws_client
        except ImportError as exc:
            raise ProviderError(
                "realtime-audio backend needs the 'websockets' package "
                "(pip install websockets)") from exc
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key or not self.url:
            raise ProviderError(
                "realtime-audio backend needs OPENAI_API_KEY and "
                "OPENSKYDIVE_REALTIME_URL set")

        async def _call():
            out = []
            with ws_client.connect(
                    self.url, timeout=self.timeout,
                    additional_headers={"Authorization": f"Bearer {key}"}) as ws:
                for ev in events:
                    ws.send(json.dumps(ev))
                while True:
                    data = json.loads(ws.recv(timeout=self.timeout))
                    out.append(data)
                    if data.get("type") == "response.done":
                        break
            return out

        return asyncio.run(_call())

    def _actions_from_events(self, events: list[dict]) -> list[Action]:
        actions = []
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            item = ev.get("item")
            args_text = None
            if isinstance(item, dict) and item.get("type") == "function_call":
                args_text = item.get("arguments")
            elif ev.get("type") == "response.function_call_arguments.done":
                args_text = ev.get("arguments")
            if not args_text:
                continue
            try:
                parsed = json.loads(args_text)
                actions.append(Action.from_dict(parsed, self.name))
            except Exception:
                continue  # malformed function arguments: skip, never guess
        return actions

    def _history_event(self, history) -> dict | None:
        past = [str(h) for h in list(history)[-10:] if str(h)]
        if not past:
            return None
        return {"type": "conversation.item.create",
                "item": {"type": "message", "role": "user",
                         "content": [{"type": "input_text",
                                      "text": "Previous actions: "
                                      + "; ".join(past)}]}}

    def plan_from_audio(self, chunks, frame, history) -> list[Action]:
        events = [{"type": "input_audio_buffer.append",
                   "audio": base64.b64encode(bytes(c)).decode()}
                  for c in chunks]
        hist = self._history_event(history)
        if hist is not None:
            events.insert(0, hist)
        events.append({"type": "input_audio_buffer.commit"})
        events.append({"type": "response.create",
                       "response": {"modalities": ["text"]}})
        responses = (self.transport or self._ws_transport)(events)
        return self._actions_from_events(responses)

    def plan(self, instruction: str, frame: Frame, history: list[str]) -> list[Action]:
        events = []
        hist = self._history_event(history)
        if hist is not None:
            events.append(hist)
        events += [{"type": "conversation.item.create",
                   "item": {"type": "message", "role": "user",
                            "content": [{"type": "input_text",
                                           "text": instruction}]}},
                  {"type": "response.create",
                   "response": {"modalities": ["text"]}}]
        responses = (self.transport or self._ws_transport)(events)
        return self._actions_from_events(responses)


def resolve_provider(kind: str):
    """Return (provider, notice). 'auto' prefers a configured API provider."""
    kind = (kind or "auto").lower()
    if kind == "mock":
        return MockProvider(), "mock provider (offline, deterministic)"
    if kind == "dexter":
        provider = DexterProvider()
        if provider.transport is None:  # ws transport: fail fast if unreachable
            _probe_dexter_ws(provider.url)
        return provider, f"dexter provider ({provider.url})"
    if kind == "openai-compatible":
        return OpenAICompatibleProvider.from_env(), "OpenAI-compatible provider (user-supplied key)"
    if kind == "realtime-audio":
        return (RealtimeAudioProvider(),
                "realtime-audio provider (experimental; needs API key + websockets)")
    if kind == "fallback":
        chain = []
        if os.environ.get("OPENAI_API_KEY"):
            chain.append(OpenAICompatibleProvider.from_env())
        if (os.environ.get("OPENSKYDIVE_DEXTER_WS_URL")
                or os.environ.get("OPENSKYDIVE_DEXTER_CMD")):
            chain.append(DexterProvider())
        chain.append(MockProvider())
        return (FallbackProvider(chain),
                "fallback chain: " + " -> ".join(p.name for p in chain))
    if kind == "auto":
        if os.environ.get("OPENSKYDIVE_DEXTER_WS_URL"):
            return DexterProvider(), "dexter provider (OPENSKYDIVE_DEXTER_WS_URL set)"
        if os.environ.get("OPENAI_API_KEY"):
            return OpenAICompatibleProvider.from_env(), "OpenAI-compatible provider (OPENAI_API_KEY set)"
        return MockProvider(), "mock provider (no OPENAI_API_KEY / Dexter URL set; offline demo mode)"
    raise ProviderError(f"unknown backend: {kind!r}")
