"""Fast, bounded, typed decisions (inspired by Freefall's decider layer).

The deciders in this module answer small, typed questions about text (and,
for remote backends, lightweight state) without driving the main agent loop:

- ``predicate`` -> probability in ``[0, 1]``
- ``choice`` -> one option (plus a probability distribution when known)
- ``score`` -> score in ``[0, levels - 1]``

``LocalDecider`` is an offline, deliberately conservative regex heuristic.
``OpenAICompatibleDecider`` asks any OpenAI-compatible chat completions
endpoint for a single JSON object response.  Neither backend raises on
ordinary uncertainty; transport/protocol failures raise ``DecisionError``.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Literal, Sequence

__all__ = [
    "Answer",
    "DecisionError",
    "LocalDecider",
    "OpenAICompatibleDecider",
    "Question",
    "addressed_to_agent",
    "needs_replan",
    "resolve_decider",
    "risk",
    "step_done",
    "target",
]


class DecisionError(ValueError):
    """A decider failed to produce a usable, valid answer."""


@dataclass
class Question:
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None  # for choice
    levels: int | None = None  # for score (2-10)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Question.name must be a non-empty string")
        if self.kind not in ("predicate", "choice", "score"):
            raise ValueError(f"invalid Question.kind: {self.kind!r}")
        if not isinstance(self.instructions, str):
            raise ValueError("Question.instructions must be a string")

        if self.kind == "choice":
            if self.levels is not None:
                raise ValueError("choice questions cannot set levels")
            if self.options is not None:
                if not isinstance(self.options, list):
                    raise ValueError("choice options must be a list of strings")
                for option in self.options:
                    if not isinstance(option, str) or not option.strip():
                        raise ValueError("choice options must be non-empty strings")
                if len(set(self.options)) != len(self.options):
                    raise ValueError("choice options must be unique")
        elif self.kind == "score":
            if self.options is not None:
                raise ValueError("score questions cannot set options")
            if self.levels is not None:
                if isinstance(self.levels, bool) or not isinstance(self.levels, int):
                    raise ValueError("score levels must be an integer")
                if not 2 <= self.levels <= 10:
                    raise ValueError("score levels must be between 2 and 10")
        else:  # predicate
            if self.options is not None:
                raise ValueError("predicate questions cannot set options")
            if self.levels is not None:
                raise ValueError("predicate questions cannot set levels")


@dataclass
class Answer:
    name: str
    kind: str
    probability: float | None = None  # predicate
    choice: str | None = None  # choice
    probabilities: dict[str, float] | None = None
    score: float | None = None  # score (0 .. levels-1; may be fractional)
    latency_ms: float = 0.0
    backend: str = ""


# ---------------------------------------------------------------------------
# Standard question builders


def addressed_to_agent() -> Question:
    return Question(
        name="addressed_to_agent",
        kind="predicate",
        instructions=(
            "Is this transcript chunk a request or instruction addressed to the computer "
            "assistant (as opposed to background talk, a phone call, or the user talking "
            "to someone else)?"
        ),
    )


def target(options: list[str]) -> Question:
    return Question(
        name="target",
        kind="choice",
        instructions=(
            "The user referred to something on screen (for example 'this' or 'that'). "
            "Which candidate element do they most likely mean?"
        ),
        options=options,
    )


def step_done() -> Question:
    return Question(
        name="step_done",
        kind="predicate",
        instructions=(
            "Looking at the latest screenshot, has the expected effect described in "
            "the text happened?"
        ),
    )


def risk(levels: int = 5) -> Question:
    return Question(
        name="risk",
        kind="score",
        instructions=(
            "Is executing this computer action right now irreversible and high-risk? "
            "High only for: sending a message, email or post (pressing Send, or Return "
            "in a message box), deleting files or data, purchases and payments, entering "
            "a password or other credentials. Everything else is low, even when it "
            "changes something: opening, navigating, scrolling, typing into ordinary "
            "fields, editing a draft, saving, closing or quitting an app, dragging, "
            "copying, pasting."
        ),
        levels=levels,
    )


def needs_replan() -> Question:
    return Question(
        name="needs_replan",
        kind="predicate",
        instructions=(
            "Given the latest screenshot and the plan in the text, is the plan stale "
            "(the screen changed in a way that makes the remaining steps wrong, e.g. a "
            "dialog, error, login wall or a different app appeared)?"
        ),
    )


# ---------------------------------------------------------------------------
# Offline local heuristic decider

# Action word forms are spelled out so longer unrelated words that merely
# share a prefix ("postcard", "payload", "spending", "consent") do not match.
RISKY = re.compile(
    r"\b("
    r"send(?:s|ing)?|sent|submit(?:s|ting)?|submissions?|"
    r"delet(?:e|es|ed|ing|ion|ions)|remov(?:e|es|ed|ing|al)|eras(?:e|es|ing)|"
    r"trash(?:es|ing)?|uninstall(?:s|ing)?|"
    r"buy(?:s|ing)?|purchas(?:e|es|ing)|pay(?:s|ing)?|payments?|checkout|"
    r"transfer(?:s|ring)?|passwords?|passcodes?|credentials?|"
    r"sign(?:s|ing)?[\s-]*in|log(?:s|ging)?[\s-]*in|logins?|"
    r"order\s+now|place\s+(?:an?\s+|the\s+|your\s+)?orders?|"
    r"cancel(?:s|ing|ling)?\s+(?:my\s+|the\s+|your\s+)?"
    r"(?:subscriptions?|membership|plan|account|order)|"
    r"unsubscrib(?:e|es|ing)|publish(?:es|ing)?"
    r")\b",
    re.I,
)

# Same idea, just the common risky verbs in Spanish, French and German.
RISKY_I18N = re.compile(
    r"\b("
    r"enviar|envía|envia|manda|mandar|borra|borrar|elimina|eliminar|compra|comprar|"
    r"paga|pagar|publica|publicar|transfiere|transferir|contraseña|iniciar\s+sesión|"
    r"cancelar\s+(?:la\s+)?suscripción|"
    r"envoie|envoyer|supprime|supprimer|efface|effacer|achète|acheter|paie|payer|"
    r"publie|publier|transfère|transférer|mot\s+de\s+passe|se\s+connecter|"
    r"désabonner|"
    r"sende|senden|lösche|löschen|kaufe|kaufen|bezahle|bezahlen|zahle|zahlen|"
    r"veröffentliche|veröffentlichen|überweise|überweisen|passwort|anmelden|"
    r"abbestellen"
    r")\b",
    re.I,
)

MILD = re.compile(
    r"\b(sav(?:e|es|ed|ing)|download(?:s|ed|ing)?|install(?:s|ed|ing)?|"
    r"accept(?:s|ed|ing)?|allow(?:s|ed|ing)?|shar(?:e|es|ed|ing)|"
    r"invit(?:e|es|ed|ing)|repl(?:y|ies|ied|ying)|clos(?:e|es|ed|ing)|"
    r"quit(?:s|ting)?)\b",
    re.I,
)

IMPERATIVE = re.compile(
    r"\b(open|search|click|go to|find|show|type|scroll|close|play|send|write|"
    r"move|start|stop|can you|could you|please|help me|let'?s|"
    r"navigate|press|select|turn on|turn off|launch|set|switch|minimize|maximize)\b",
    re.I,
)

IMPERATIVE_I18N = re.compile(
    r"\b("
    r"abre|abrir|busca|buscar|haz\s+clic|pulsa|escribe|muestra|cierra|encuentra|"
    r"por\s+favor|"
    r"ouvre|ouvrir|cherche|écris|montre|va\s+sur|ferme|trouve|"
    r"s'il\s+te\s+plaît|s'il\s+vous\s+plaît|"
    r"öffne|öffnen|suche|klick|klicke|tippe|schreib|schreibe|zeig|zeige|"
    r"geh\s+zu|schließe|finde|bitte"
    r")\b",
    re.I,
)

SUCCESS = re.compile(
    r"\b(done|complete|completed|success|successful|successfully|succeeded|"
    r"opened|created|saved|sent)\b",
    re.I,
)

REPLAN = re.compile(
    r"\b(dialog(?:ue)?|error(?:s)?|login|log[\s-]?in|sign[\s-]?in|permission(?:s)?|"
    r"modal|pop[\s-]?up|alert(?:s)?|denied|failed|failure|expired|captcha|"
    r"2fa|verification)\b",
    re.I,
)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _risk_level(text: str, levels: int = 5) -> float:
    top = max(0, levels - 1)
    if RISKY.search(text) or RISKY_I18N.search(text):
        return float(top)
    if MILD.search(text):
        return float(max(1, top // 2))
    return 0.0


def _mentioned_option(text: str, options: list[str]) -> str | None:
    """The longest option literally mentioned in ``text`` (case-insensitive)."""
    best: str | None = None
    for option in options:
        pattern = r"(?<!\w)" + re.escape(option.strip()) + r"(?!\w)"
        if re.search(pattern, text, re.I):
            if best is None or len(option) > len(best):
                best = option
    return best


class LocalDecider:
    """Offline regex/heuristic decider. Fast, deterministic, no network.

    It is intentionally conservative: heuristic predicates such as
    ``step_done`` cannot inspect images and are only rough signals, not
    ground truth.
    """

    name = "local"

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[Any] = (),
        state: dict | None = None,
    ) -> list[Answer]:
        start = time.perf_counter()
        out: list[Answer] = []
        for q in questions:
            answer = Answer(name=q.name, kind=q.kind, backend=self.name)

            if q.kind == "predicate":
                if q.name == "addressed_to_agent":
                    imperative = bool(IMPERATIVE.search(text) or IMPERATIVE_I18N.search(text))
                    answer.probability = 0.85 if imperative else 0.3
                elif q.name == "needs_replan":
                    answer.probability = 0.7 if REPLAN.search(text) else 0.2
                elif q.name == "step_done":
                    # Conservative offline heuristic, not ground truth: there
                    # is no screenshot analysis here.
                    if not text.strip():
                        answer.probability = 0.0
                    elif SUCCESS.search(text):
                        answer.probability = 0.65
                    else:
                        answer.probability = 0.35
                else:
                    answer.probability = 0.5

            elif q.kind == "choice":
                options = list(q.options or [])
                if q.name == "target":
                    if not options:
                        answer.choice = None
                        answer.probabilities = {}
                    else:
                        matched = _mentioned_option(text, options)
                        if matched is not None:
                            answer.choice = matched
                            if len(options) == 1:
                                answer.probabilities = {matched: 1.0}
                            else:
                                rest = 0.3 / (len(options) - 1)
                                answer.probabilities = {
                                    opt: (0.7 if opt == matched else rest) for opt in options
                                }
                        else:
                            answer.choice = options[0]
                            uniform = 1.0 / len(options)
                            answer.probabilities = {opt: uniform for opt in options}
                else:
                    if not options:
                        answer.choice = None
                        answer.probabilities = {}
                    else:
                        answer.choice = options[0]
                        uniform = 1.0 / len(options)
                        answer.probabilities = {opt: uniform for opt in options}

            else:  # score
                if q.name == "risk":
                    answer.score = _risk_level(text, q.levels or 5)
                else:
                    levels = q.levels or 5
                    answer.score = levels / 2.0

            answer.latency_ms = (time.perf_counter() - start) * 1000.0
            out.append(answer)
        return out


# ---------------------------------------------------------------------------
# OpenAI-compatible chat completions decider

Transport = Callable[[dict[str, Any]], dict[str, Any]]

_SYSTEM_PROMPT = (
    "Answer each question using only JSON of the form "
    '{"answers": {<question name>: value}}. '
    'For a predicate answer {"probability": number from 0 to 1}. '
    'For a choice answer {"choice": one of the options}. '
    'For a score answer {"score": number from 0 to levels-1}. '
    "Reply with JSON only."
)


def _strip_json_fence(content: str) -> str:
    text = content.strip()
    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            text = "\n".join(lines[1:-1]).strip()
    return text


def _loads_json(data: str) -> Any:
    try:
        return json.loads(data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise DecisionError("decider returned invalid JSON") from exc


def _extract_answers(response: Any) -> dict[str, Any]:
    if isinstance(response, (bytes, bytearray)):
        response = response.decode("utf-8", errors="replace")
    if isinstance(response, str):
        response = _loads_json(response)
    if not isinstance(response, dict):
        raise DecisionError("decider response must be a JSON object")

    if "answers" in response:
        answers = response["answers"]
        if not isinstance(answers, dict):
            raise DecisionError("decider response 'answers' must be an object")
        return answers

    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise DecisionError("chat completion response missing choices")
    first = choices[0]
    if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
        raise DecisionError("chat completion response missing message")
    content = first["message"].get("content")
    if isinstance(content, dict):
        payload = content
    elif isinstance(content, str):
        payload = _loads_json(_strip_json_fence(content))
    else:
        raise DecisionError("chat completion response missing message content")
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        raise DecisionError("decider JSON missing 'answers' object")
    return payload["answers"]


def _field_value(raw: Any, field: str, name: str) -> Any:
    if isinstance(raw, dict):
        if field not in raw:
            raise DecisionError(f"answer for {name!r} missing {field!r}")
        return raw[field]
    # Also accept a bare scalar, since the field name is implied by the question kind.
    return raw


def _number(value: Any, name: str, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionError(f"answer {field!r} for {name!r} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise DecisionError(f"answer {field!r} for {name!r} must be finite")
    return number


class OpenAICompatibleDecider:
    """Single-request JSON decider over any OpenAI-compatible endpoint."""

    name = "openai-compatible-decider"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini",
        timeout: float = 10.0,
        transport: Transport | None = None,
    ) -> None:
        self.api_key = api_key or ""
        self.base_url = base_url
        self.model = model
        self.timeout = timeout
        self._transport = transport

    def _build_payload(
        self,
        questions: list[Question],
        text: str,
        images: Sequence[Any],
        state: dict | None,
    ) -> dict[str, Any]:
        lines: list[str] = []
        if text:
            lines.append(f"Text:\n{text}")
        if state is not None:
            try:
                state_json = json.dumps(state, default=str, sort_keys=True)
            except (TypeError, ValueError):
                state_json = repr(state)
            lines.append(f"State (JSON):\n{state_json}")
        if images:
            # Keep the request small: summarize rather than embedding image data.
            lines.append(f"Images available: {len(images)} (not included in this request)")
        lines.append("Questions:")
        for q in questions:
            detail = f"- {q.name} ({q.kind}): {q.instructions}"
            if q.kind == "choice":
                detail += f" Options: {json.dumps(q.options or [])}"
            elif q.kind == "score":
                levels = q.levels or 5
                detail += f" Levels: {levels} (score 0 to {levels - 1})"
            lines.append(detail)
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": "\n\n".join(lines)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = self.base_url.rstrip("/") + "/chat/completions"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            body = response.read().decode("utf-8")
        return _loads_json(body)

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[Any] = (),
        state: dict | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        if self._transport is None and not self.api_key:
            raise DecisionError("OPENAI_API_KEY is not set for the decider")

        start = time.perf_counter()
        payload = self._build_payload(questions, text, images, state)
        try:
            if self._transport is not None:
                response = self._transport(payload)
            else:
                response = await asyncio.to_thread(self._post, payload)
        except DecisionError:
            raise
        except Exception as exc:
            raise DecisionError(f"decider request failed: {type(exc).__name__}") from exc

        answers_raw = _extract_answers(response)
        out: list[Answer] = []
        for q in questions:
            if q.name not in answers_raw:
                raise DecisionError(f"missing answer for {q.name!r}")
            raw = answers_raw[q.name]
            answer = Answer(name=q.name, kind=q.kind, backend=self.name)

            if q.kind == "predicate":
                value = _number(
                    _field_value(raw, "probability", q.name), q.name, "probability"
                )
                answer.probability = _clamp(value, 0.0, 1.0)
            elif q.kind == "score":
                levels = q.levels or 5
                value = _number(_field_value(raw, "score", q.name), q.name, "score")
                answer.score = _clamp(value, 0.0, float(levels - 1))
            else:
                choice = _field_value(raw, "choice", q.name)
                if not isinstance(choice, str) or not choice.strip():
                    raise DecisionError(f"answer 'choice' for {q.name!r} must be a string")
                options = list(q.options or [])
                if options:
                    if choice not in options:
                        folded = [opt for opt in options if opt.casefold() == choice.casefold()]
                        if len(folded) == 1:
                            choice = folded[0]
                        else:
                            raise DecisionError(
                                f"answer 'choice' for {q.name!r} is not an option"
                            )
                answer.choice = choice
                answer.probabilities = (
                    {opt: (1.0 if opt == choice else 0.0) for opt in options} if options else {}
                )

            answer.latency_ms = (time.perf_counter() - start) * 1000.0
            out.append(answer)
        return out


# ---------------------------------------------------------------------------
# Configuration helper


def resolve_decider(spec: str | None) -> LocalDecider | OpenAICompatibleDecider | None:
    """Resolve a decider spec string.

    ``None`` / ``"off"`` -> disabled; ``"local"`` -> ``LocalDecider``;
    ``"openai-compatible"`` or ``"openai-compatible:<model>"`` ->
    ``OpenAICompatibleDecider`` using ``OPENAI_API_KEY``, ``OPENAI_BASE_URL``
    and ``OPENAI_MODEL``.  Unknown specs raise ``ValueError``.
    """
    if spec is None:
        return None
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("decider spec must not be empty (use 'off' to disable)")
    lowered = cleaned.lower()
    if lowered == "off":
        return None
    if lowered == "local":
        return LocalDecider()

    prefix = "openai-compatible"
    if lowered == prefix or lowered.startswith(prefix + ":"):
        model_override = cleaned[len(prefix) + 1 :].strip() if lowered.startswith(prefix + ":") else ""
        api_key = os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required for the openai-compatible decider")
        base_url = os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        model = model_override or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
        return OpenAICompatibleDecider(api_key=api_key, base_url=base_url, model=model)

    raise ValueError(f"unknown decider spec: {spec!r}")
