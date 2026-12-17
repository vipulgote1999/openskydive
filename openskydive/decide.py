"""Fast, bounded, typed decisions (inspired by Freefall's decider layer).

The deciders in this module answer small, typed questions about text (and,
for remote backends, lightweight state) without driving the main agent loop:

- ``predicate`` -> probability in ``[0, 1]``
- ``choice`` -> one option (plus a probability distribution when known)
- ``score`` -> score in ``[0, levels - 1]``

``LocalDecider`` is an offline, deliberately conservative regex heuristic.
``OpenAICompatibleDecider`` asks any OpenAI-compatible chat completions
endpoint for a single JSON object response.  Neither backend raises on
ordinary uncertainty; transport failures raise ``DecisionError`` while
malformed backend replies raise ``MalformedDecisionError`` (a subclass of
``DecisionError``, so existing callers still catch both).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Sequence

from . import logging_utils as _logging_utils
from .redact import redact

if TYPE_CHECKING:
    from .ollaya import OllayaDecider

__all__ = [
    "Answer",
    "DecisionError",
    "LocalDecider",
    "MalformedDecisionError",
    "OllayaDecider",
    "OpenAICompatibleDecider",
    "Question",
    "TRAILING_INCOMPLETE",
    "VoiceGateResult",
    "addressed_to_agent",
    "intent_complete",
    "is_trailing_partial",
    "needs_replan",
    "resolve_decider",
    "risk",
    "safety_risk",
    "step_done",
    "target",
    "voice_gate",
    "voice_gate_sync",
]


class DecisionError(ValueError):
    """A decider failed to produce a usable, valid answer."""


class MalformedDecisionError(DecisionError):
    """A decider returned a malformed, non-JSON, or invalid decision payload.

    Subclasses ``DecisionError`` for backward compatibility: callers that
    catch ``DecisionError`` still handle both malformed replies and transport
    failures, while callers that need to distinguish a bad backend reply
    (for example to fail closed) can catch this subtype.
    """


def _logging_active() -> bool:
    try:
        return _logging_utils.get_logging_state() is not None
    except Exception:
        return False


def _safe_log_endpoint(url: Any, *secrets: Any) -> str:
    try:
        text = str(url)
    except Exception:
        return "<unprintable>"
    try:
        text = re.sub(r"(?i)(://)[^/@?#]*@", r"\1[redacted]@", text)
        if "?" in text:
            text = text.split("?", 1)[0] + "?[redacted]"
        if "#" in text:
            text = text.split("#", 1)[0] + "#[redacted]"
        extras = tuple(
            secret for secret in secrets
            if isinstance(secret, str) and len(secret) >= 8
        )
        return _logging_utils.redact(text, extras)
    except Exception:
        try:
            return _logging_utils.redact(str(url))
        except Exception:
            return "[redacted]"


def _question_log_dict(q: "Question") -> dict[str, Any]:
    return {
        "name": q.name,
        "kind": q.kind,
        "instructions": q.instructions,
        "options": list(q.options) if q.options is not None else None,
        "levels": q.levels,
    }


def _answer_log_dict(answer: "Answer") -> dict[str, Any]:
    return {
        "name": answer.name,
        "kind": answer.kind,
        "probability": answer.probability,
        "choice": answer.choice,
        "probabilities": (dict(answer.probabilities)
                          if isinstance(answer.probabilities, dict) else None),
        "score": answer.score,
        "confidence": answer.confidence,
        "latency_ms": answer.latency_ms,
        "backend": answer.backend,
    }


def _decider_backend_label(decider: Any) -> str:
    try:
        backend = getattr(decider, "backend", None)
        if isinstance(backend, str) and backend.strip():
            return backend.strip()
    except Exception:
        pass
    try:
        name = getattr(decider, "name", None)
        if isinstance(name, str) and name.strip():
            return name.strip()
    except Exception:
        pass
    return type(decider).__name__ if decider is not None else "none"


def _emit_voice_gate_log(decider: Any, text: str, state: dict | None,
                         result: "VoiceGateResult", *, threshold: Any,
                         trailing_veto: bool = False,
                         duration_ms: float = 0.0) -> None:
    if not _logging_active():
        return
    try:
        probs = dict(getattr(result, "probs", {}) or {})
        error = getattr(result, "error", None)
        verdict = bool(getattr(result, "verdict", True))
        model = getattr(decider, "model", None) if decider is not None else None
        backend = _decider_backend_label(decider)
        _logging_utils.log_decision(
            "decide.voice_gate",
            questions=[
                {"name": "addressed_to_agent", "kind": "predicate"},
                {"name": "intent_complete", "kind": "predicate"},
            ],
            state={"text": text, "context": state},
            answers=probs or None,
            probability=(min(probs.values()) if probs else None),
            reason=getattr(result, "reason", ""),
            duration_ms=round(float(duration_ms), 3),
            backend=backend,
            model=model,
            status="error" if error else "ok",
            error=error,
            extra={
                "threshold": threshold,
                "thresholds": {
                    "addressed_to_agent": threshold,
                    "intent_complete": threshold,
                },
                "probs": probs,
                "cached": bool(getattr(result, "cached", False)),
                "trailing_partial_veto": bool(trailing_veto),
                "verdict": verdict,
                "blocked": (not verdict) and not bool(error),
                "fail_open": bool(error) or verdict,
                "error_detail": error,
                "gate_reason": getattr(result, "reason", ""),
                "text_chars": len(text or ""),
                "state_present": state is not None,
            },
        )
    except Exception:
        pass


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
    confidence: float | None = None  # backend-reported confidence (0..1)
    latency_ms: float = 0.0
    backend: str = ""


# ---------------------------------------------------------------------------
# Standard question builders


def addressed_to_agent() -> Question:
    return Question(
        name="addressed_to_agent",
        kind="predicate",
        instructions="`text` is a request or instruction for the computer assistant.",
    )


def intent_complete() -> Question:
    return Question(
        name="intent_complete",
        kind="predicate",
        instructions="`text` contains a complete request.",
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

# Same idea for the common risky verbs in Spanish, French and German plus
# Italian, Dutch, Polish, Turkish, Ukrainian, Indonesian and Vietnamese.
# Verbs and phrases only: words that are also ordinary nouns stay out
# ("ordina" also sorts, "plaats" is a place, "pesan" a message, "masuk" to enter).
_MORE_RISKY_WORDS = (
    r"invia|inviare|invialo|inviala|manda|mandare|cancella|cancellare|elimina|eliminare|"
    r"paga|pagare|pagamento|acquista|acquistare|compra|trasferisci|bonifico|pubblica|"
    r"pubblicare|inoltra|rispondi|svuota il cestino|effettua l'ordine|conferma l'ordine|"
    r"accedi|disiscriviti|annulla l'abbonamento|"  # it
    r"stuur|verstuur|versturen|verzend|verzenden|verwijder|verwijderen|wis|wissen|"
    r"betaal|betalen|betaling|koop|kopen|bestel|bestellen|publiceer|maak over|overmaken|"
    r"wachtwoord|inloggen|aanmelden|afmelden|uitschrijven|beantwoord|doorsturen|"
    r"stuur door|"  # nl
    r"wyślij|wysłać|usuń|usunąć|skasuj|kasuj|zapłać|zapłacić|płatność|kup|kupić|"
    r"zamów|zamówić|złóż zamówienie|opublikuj|przelej|przelew|hasło|hasła|zaloguj|"
    r"wypisz się|odpowiedz|przekaż|"  # pl
    r"gönder|gönderin|yolla|sil|silin|öde|ödeyin|ödeme|satın al|satın alın|sipariş ver|"
    r"yayınla|havale|şifre|parola|giriş yap|aboneliği iptal et|yanıtla|ilet|"  # tr
    r"надішли|надіслати|відправ|відправити|видали|видалити|зітри|оплати|оплатити|"
    r"купи|купити|замов|замовити|опублікуй|переказ коштів|переказати гроші|увійди|"
    r"увійти|відпишись|перешли|"  # uk
    r"kirim|kirimkan|hapus|hapuskan|bayar|pembayaran|beli|belikan|buat pesanan|"
    r"publikasikan|kata sandi|berhenti berlangganan|"  # id
    r"gửi|xóa|xoá|thanh toán|trả tiền|mua|đặt hàng|đăng bài|chuyển khoản|chuyển tiền|"
    r"mật khẩu|đăng nhập|hủy đăng ký|huỷ đăng ký|trả lời|chuyển tiếp"  # vi
)
RISKY_I18N = re.compile(
    rf"\b("
    r"enviar|envía|envia|manda|mandar|borra|borrar|elimina|eliminar|compra|comprar|"
    r"paga|pagar|publica|publicar|transfiere|transferir|contraseña|iniciar\s+sesión|"
    r"cancelar\s+(?:la\s+)?suscripción|"
    r"envoie|envoyer|supprime|supprimer|efface|effacer|achète|acheter|paie|payer|"
    r"publie|publier|transfère|transférer|mot\s+de\s+passe|se\s+connecter|"
    r"désabonner|"
    r"sende|senden|lösche|löschen|kaufe|kaufen|bezahle|bezahlen|zahle|zahlen|"
    r"veröffentliche|veröffentlichen|überweise|überweisen|passwort|anmelden|"
    r"abbestellen|"
    rf"{_MORE_RISKY_WORDS}"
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

# Phrases that strongly suggest the speaker has not finished the request yet:
# trailing conjunctions/articles/prepositions, fillers, self-correction words,
# or trailing incomplete punctuation.
TRAILING_INCOMPLETE = re.compile(
    r"(?:\b(?:and|or|but|then|with|to|for|of|the|a|an|my|your|our|their|its|"
    r"because|if|when|while|from|into|onto|about|like|wait|um+|uh+|er+|hmm+|"
    r"actually|sorry)|[,;:\-–—]|\.{2,}|…)[\s,;:\-–—.…]*$",
    re.I,
)

TERMINAL_PUNCTUATION = re.compile(r"[.!?][\"'”’)\]]*$")

# Polite/request openers that add words without adding an action or object.
REQUEST_OPENERS = re.compile(
    r"\b(?:can\s+you|could\s+you|would\s+you|will\s+you|please|help\s+me|let'?s)\b",
    re.I,
)


def is_trailing_partial(text: str) -> bool:
    """True for incomplete voice partials a model may wrongly score high.

    Rejects fragments with fewer than two words and texts ending in a
    trailing conjunction/article/preposition/filler or unfinished
    punctuation (the same conservative heuristic used locally).
    """
    stripped = (text or "").strip()
    if not stripped:
        return True
    if len(re.findall(r"\w+", stripped)) < 2:
        return True
    return bool(TRAILING_INCOMPLETE.search(stripped))


def _intent_complete_level(text: str) -> float:
    """Conservative offline heuristic for whether a request is complete.

    Empty text is definitely incomplete.  Trailing connectors, articles,
    fillers, self-corrections, or unfinished punctuation score low.  A clear
    imperative (with an object and ideally terminal punctuation) scores above
    the action threshold; everything else stays conservative.
    """
    stripped = text.strip()
    if not stripped:
        return 0.0
    if TRAILING_INCOMPLETE.search(stripped):
        return 0.15
    words = re.findall(r"\w+", stripped)
    core_words = re.findall(r"\w+", REQUEST_OPENERS.sub(" ", stripped))
    imperative = bool(IMPERATIVE.search(stripped) or IMPERATIVE_I18N.search(stripped))
    terminal = bool(TERMINAL_PUNCTUATION.search(stripped))
    if imperative:
        if terminal and len(core_words) >= 2:
            return 0.85
        if len(core_words) >= 3:
            return 0.75
        if len(core_words) >= 2:
            return 0.65
        return 0.35
    if terminal and len(words) >= 3:
        return 0.55
    return 0.35


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# Accented words that say something safe but read as a risk word once their
# marks are stripped: "pagó"/"pagò" (paid) is not "pago" (payment), and
# Vietnamese "mùa" (season), "múa" (dance) and "mưa" (rain) are not "mua"
# (buy). Removed from the stripped copy only.
_MARKED_SAFE = re.compile(r"\b(?:pagó|pagò|mùa|múa|mưa)\b")


def _normalize_risk_text(text: str) -> str:
    """Fold compatibility forms, drop every invisible format character (Cf),
    case-fold, and read underscores as spaces so joined ids such as
    ``send_button`` still expose their words to word boundaries."""
    normalized = unicodedata.normalize("NFKC", text)
    visible = "".join(ch for ch in normalized if unicodedata.category(ch) != "Cf")
    return visible.casefold().replace("_", " ")


def _strip_marks(text: str) -> str:
    """Remove combining marks (Mn) from a copy of ``text`` so case-folded
    dotted capitals such as Turkish ``İ`` still read as their base letter."""
    decomposed = unicodedata.normalize("NFD", text)
    return unicodedata.normalize(
        "NFC",
        "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn"),
    )


def _risk_readings(text: str) -> tuple[str, str]:
    normalized = _normalize_risk_text(text)
    stripped = _strip_marks(_MARKED_SAFE.sub(" ", normalized))
    return normalized, stripped


def _risk_level(text: str, levels: int = 5) -> float:
    top = max(0, levels - 1)
    if any(
        RISKY.search(reading) or RISKY_I18N.search(reading)
        for reading in _risk_readings(text)
    ):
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
            # (per-answer latency below is measured from this shared start)
            answer = Answer(name=q.name, kind=q.kind, backend=self.name)

            if q.kind == "predicate":
                if q.name == "addressed_to_agent":
                    imperative = bool(IMPERATIVE.search(text) or IMPERATIVE_I18N.search(text))
                    answer.probability = 0.85 if imperative else 0.3
                elif q.name == "intent_complete":
                    answer.probability = _intent_complete_level(text)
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
        if _logging_active():
            try:
                total_ms = (time.perf_counter() - start) * 1000.0
                predicate_probs = {
                    answer.name: answer.probability for answer in out
                    if answer.kind == "predicate"
                }
                choice_probs = {
                    answer.name: answer.probabilities for answer in out
                    if answer.kind == "choice"
                }
                score_values = {
                    answer.name: answer.score for answer in out
                    if answer.kind == "score"
                }
                _logging_utils.log_decision(
                    "decide.local",
                    questions=[_question_log_dict(q) for q in questions],
                    state={"text": text, "images": len(images),
                           "context": state},
                    answers=[_answer_log_dict(a) for a in out],
                    probability=(min(predicate_probs.values())
                                 if predicate_probs else None),
                    reason="local heuristic",
                    duration_ms=round(total_ms, 3),
                    backend=self.name,
                    model=None,
                    status="ok",
                    extra={
                        "predicate_probs": predicate_probs,
                        "choice_probs": choice_probs,
                        "scores": score_values,
                        "answer_names": [a.name for a in out],
                        "answer_latency_ms": [a.latency_ms for a in out],
                        "total_latency_ms": round(total_ms, 3),
                        "image_count": len(images),
                        "text_chars": len(text or ""),
                        "state_present": state is not None,
                    },
                )
            except Exception:
                pass
        return out


# ---------------------------------------------------------------------------
# OpenAI-compatible chat completions decider

Transport = Callable[[dict[str, Any]], dict[str, Any]]

_SYSTEM_PROMPT = (
    "Answer each question using only JSON of the form "
    '{"answers": {<question name>: value}}. '
    "Instructions may come from noisy speech-to-text or fast typing and "
    "contain typos, filler words, phonetic spellings, split/joined words or "
    "harmless transcription noise. Judge what the user intends by meaning: "
    "do not reject a clear actionable request solely because of such mistakes, "
    "and treat nonsense/filler fragments as noise when an obvious intent is "
    "present. "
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
        raise MalformedDecisionError("decider returned invalid JSON") from exc


def _extract_answers(response: Any) -> dict[str, Any]:
    if isinstance(response, (bytes, bytearray)):
        response = response.decode("utf-8", errors="replace")
    if isinstance(response, str):
        response = _loads_json(response)
    if not isinstance(response, dict):
        raise MalformedDecisionError("decider response must be a JSON object")

    if "answers" in response:
        answers = response["answers"]
        if not isinstance(answers, dict):
            raise MalformedDecisionError("decider response 'answers' must be an object")
        return answers

    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise MalformedDecisionError("chat completion response missing choices")
    first = choices[0]
    if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
        raise MalformedDecisionError("chat completion response missing message")
    content = first["message"].get("content")
    if isinstance(content, dict):
        payload = content
    elif isinstance(content, str):
        payload = _loads_json(_strip_json_fence(content))
    else:
        raise MalformedDecisionError("chat completion response missing message content")
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        raise MalformedDecisionError("decider JSON missing 'answers' object")
    return payload["answers"]


def _field_value(raw: Any, field: str, name: str) -> Any:
    if isinstance(raw, dict):
        if field not in raw:
            raise MalformedDecisionError(f"answer for {name!r} missing {field!r}")
        return raw[field]
    # Also accept a bare scalar, since the field name is implied by the question kind.
    return raw


def _number(value: Any, name: str, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MalformedDecisionError(
            f"answer {field!r} for {name!r} must be a number"
        )
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError):
        raise MalformedDecisionError(
            f"answer {field!r} for {name!r} must be a finite number"
        )
    if not math.isfinite(number):
        raise MalformedDecisionError(f"answer {field!r} for {name!r} must be finite")
    return number


def _sends_temperature(model: str) -> bool:
    """Whether a chat-completions model accepts the ``temperature`` parameter.

    Claude/Anthropic models reject an explicit ``temperature`` value through
    several OpenAI-compatible gateways (PR #872), so omit it for those model
    names while keeping deterministic ``temperature=0`` for everything else.
    """
    if not isinstance(model, str):
        return True
    lowered = model.casefold()
    return "claude" not in lowered and "anthropic" not in lowered


class OpenAICompatibleDecider:
    """Single-request JSON decider over any OpenAI-compatible endpoint."""

    name = "openai-compatible-decider"

    @property
    def backend(self) -> str:
        return f"openai-compatible:{self.model}"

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
        try:
            if len(self.api_key) >= 8:
                _logging_utils.remember_secret(self.api_key)
        except Exception:
            pass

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
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": "\n\n".join(lines)},
            ],
            "response_format": {"type": "json_object"},
        }
        if _sends_temperature(self.model):
            payload["temperature"] = 0
        return payload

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
        active = _logging_active()
        start = time.perf_counter()
        payload = None
        response_for_log = None
        answers_log: list[dict[str, Any]] | None = None
        error_for_log: str | None = None
        try:
            if self._transport is None and not self.api_key:
                raise DecisionError("OPENAI_API_KEY is not set for the decider")

            payload = self._build_payload(questions, text, images, state)
            try:
                if self._transport is not None:
                    response = self._transport(payload)
                else:
                    response = await asyncio.to_thread(self._post, payload)
            except DecisionError:
                raise
            except Exception as exc:
                message = redact(str(exc), extra=(self.api_key,))
                error_for_log = (
                    f"decider request failed: {type(exc).__name__}: {message}"
                )
                raise DecisionError(
                    f"decider request failed: {type(exc).__name__}"
                ) from exc

            response_for_log = response
            answers_raw = _extract_answers(response)
            out: list[Answer] = []
            for q in questions:
                if q.name not in answers_raw:
                    raise MalformedDecisionError(f"missing answer for {q.name!r}")
                raw = answers_raw[q.name]
                answer = Answer(name=q.name, kind=q.kind, backend=self.name)

                if q.kind == "predicate":
                    value = _number(
                        _field_value(raw, "probability", q.name), q.name,
                        "probability"
                    )
                    answer.probability = _clamp(value, 0.0, 1.0)
                elif q.kind == "score":
                    levels = q.levels or 5
                    value = _number(_field_value(raw, "score", q.name),
                                    q.name, "score")
                    answer.score = _clamp(value, 0.0, float(levels - 1))
                else:
                    choice = _field_value(raw, "choice", q.name)
                    if not isinstance(choice, str) or not choice.strip():
                        raise MalformedDecisionError(
                            f"answer 'choice' for {q.name!r} must be a string"
                        )
                    options = list(q.options or [])
                    if options:
                        if choice not in options:
                            folded = [opt for opt in options
                                      if opt.casefold() == choice.casefold()]
                            if len(folded) == 1:
                                choice = folded[0]
                            else:
                                raise MalformedDecisionError(
                                    f"answer 'choice' for {q.name!r} is not an option"
                                )
                    answer.choice = choice
                    answer.probabilities = (
                        {opt: (1.0 if opt == choice else 0.0)
                         for opt in options} if options else {}
                    )

                answer.latency_ms = (time.perf_counter() - start) * 1000.0
                out.append(answer)
            answers_log = [_answer_log_dict(a) for a in out]
            return out
        except BaseException as exc:
            if error_for_log is None:
                try:
                    error_for_log = redact(
                        f"{type(exc).__name__}: {exc}", extra=(self.api_key,))
                except Exception:
                    error_for_log = type(exc).__name__
            raise
        finally:
            if active:
                try:
                    assistant = None
                    if isinstance(response_for_log, dict):
                        try:
                            assistant = (
                                response_for_log.get("choices", [{}])[0]
                                .get("message", {}).get("content"))
                        except Exception:
                            assistant = None
                    answer_dicts = answers_log or []
                    response_log = {
                        "raw": response_for_log,
                        "answers": answer_dicts,
                        "assistant_content": assistant,
                        "predicate_probs": {
                            item.get("name"): item.get("probability")
                            for item in answer_dicts
                            if item.get("kind") == "predicate"
                        },
                        "choice_probs": {
                            item.get("name"): item.get("probabilities")
                            for item in answer_dicts
                            if item.get("kind") == "choice"
                        },
                    }
                    _logging_utils.log_model_call(
                        "decide.openai-compatible",
                        model=self.model,
                        backend="openai-compatible",
                        endpoint=_safe_log_endpoint(
                            self.base_url.rstrip("/") + "/chat/completions",
                            self.api_key),
                        request=payload,
                        response=response_log,
                        duration_ms=round(
                            (time.perf_counter() - start) * 1000.0, 3),
                        status="error" if error_for_log is not None else "ok",
                        error=error_for_log,
                        extra={
                            "api_key": (
                                _logging_utils.MARK if self.api_key else ""),
                            "has_api_key": bool(self.api_key),
                            "timeout": self.timeout,
                            "transport": (
                                "injected" if self._transport is not None
                                else "urllib"),
                            "images": len(images),
                        },
                    )
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Fail-closed safety risk helper


_RISK_ASK_FRACTION = 0.75


def _risk_answer_score(answers: Any, levels: int) -> tuple[float | None, str | None]:
    """Extract a valid 0..levels-1 risk score from decider answers.

    Returns ``(score, None)`` when valid, else ``(None, problem)``.  Never
    clamps or guesses: duplicate, missing, wrong-type, non-finite or
    out-of-range answers are unusable (fail closed).
    """
    if isinstance(answers, (str, bytes, bytearray)) or answers is None:
        return None, "malformed answers"
    if isinstance(answers, dict):
        if "risk" not in answers:
            return None, "missing risk answer"
        raw = answers["risk"]
        if isinstance(raw, dict):
            raw = raw.get("score")
        score = raw
    else:
        try:
            items = list(answers)
        except TypeError:
            return None, "malformed answers"
        found = 0
        score = None
        for item in items:
            if isinstance(item, dict):
                name = item.get("name")
                kind = item.get("kind")
                value = item.get("score")
            else:
                name = getattr(item, "name", None)
                kind = getattr(item, "kind", None)
                value = getattr(item, "score", None)
            if name != "risk":
                continue
            if kind not in (None, "score"):
                return None, "invalid risk answer kind"
            found += 1
            if found > 1:
                return None, "duplicate risk answer"
            score = value
        if found == 0:
            return None, "missing risk answer"
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None, "invalid risk score"
    try:
        number = float(score)
    except (OverflowError, TypeError, ValueError):
        return None, "invalid risk score"
    if not math.isfinite(number):
        return None, "non-finite risk score"
    if number < 0.0 or number > float(levels - 1):
        return None, "risk score out of range"
    return number, None


async def safety_risk(
    decider: Any,
    text: str,
    *,
    levels: int = 5,
) -> tuple[bool, str]:
    """Ask a decider for the ``risk`` score and fail closed.

    Returns ``(needs_confirmation, reason)``.  A valid high score asks
    (``True``), a valid low score allows without a safety prompt
    (``False``).  Any malformed reply, missing/duplicate/out-of-range
    answer, or decider failure returns ``(True, reason)`` so the caller
    asks for confirmation instead of treating the action as safe.
    """
    if isinstance(levels, bool) or not isinstance(levels, int) \
            or not 2 <= levels <= 10:
        raise ValueError("risk levels must be an integer between 2 and 10")
    if decider is None:
        return False, ""
    try:
        raw = decider.decide([risk(levels)], text=text)
        answers = await raw if inspect.isawaitable(raw) else raw
    except Exception as exc:
        return True, f"decider risk failed ({type(exc).__name__}); needs review"
    score, problem = _risk_answer_score(answers, levels)
    if problem is not None or score is None:
        return True, f"decider risk unusable ({problem}); needs review"
    threshold = max(1.0, (levels - 1) * _RISK_ASK_FRACTION)
    if score >= threshold:
        return True, f"decider risk score {score:g}; needs review"
    return False, ""


# ---------------------------------------------------------------------------
# Voice addressing/intent gate


VOICE_GATE_THRESHOLD = 0.5


@dataclass
class VoiceGateResult:
    """Structured outcome of gating a voice transcript through the decider.

    ``verdict`` is True when the transcript may be acted on, False when the
    decider validly says it is not addressed to the agent or not a complete
    intent. When the decider fails or returns malformed/out-of-range
    answers the gate fails open (True) for clearly actionable requests but
    fails closed (False) for obviously incomplete partials such as trailing
    connectors or bare request openers. ``probs`` carries the valid
    probabilities that were returned (when any), ``reason`` is a short
    human-readable explanation, ``cached`` marks a memoized verdict, and
    ``error`` carries a redacted failure detail for fail-open/fail-closed
    error results (None on valid/no-decider results).
    """

    verdict: bool
    probs: dict[str, float] = field(default_factory=dict)
    reason: str = ""
    cached: bool = False
    error: str | None = None

    def __bool__(self) -> bool:
        return bool(self.verdict)


def _valid_gate_probability(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and 0.0 <= float(value) <= 1.0
    )


def _voice_gate_answers(answers: Any) -> tuple[dict[str, float], list[str]]:
    """Extract predicate probabilities from a decider reply.

    Accepts lists/tuples/generators of Answer-like objects (or dicts), and
    rejects scalar strings/bytes/None. Returns ``(valid_probs, problems)``.
    """
    if isinstance(answers, (str, bytes, bytearray)) or answers is None:
        normalized: list[Any] = []
    elif isinstance(answers, (list, tuple)):
        normalized = list(answers)
    else:
        try:
            normalized = list(answers)
        except TypeError:
            normalized = []

    raw_values: dict[str, Any] = {}
    duplicates: list[str] = []
    for answer in normalized:
        if isinstance(answer, dict):
            name = answer.get("name")
            probability = answer.get("probability")
        else:
            name = getattr(answer, "name", None)
            probability = getattr(answer, "probability", None)
        if name in ("addressed_to_agent", "intent_complete"):
            if name in raw_values:
                if name not in duplicates:
                    duplicates.append(name)
            else:
                raw_values[name] = probability

    problems: list[str] = []
    probs: dict[str, float] = {}
    for name in ("addressed_to_agent", "intent_complete"):
        if name in duplicates:
            problems.append(f"duplicate answer for {name!r}")
        elif name not in raw_values:
            problems.append(f"missing answer for {name!r}")
        elif not _valid_gate_probability(raw_values[name]):
            problems.append(f"invalid probability for {name!r}")
        else:
            probs[name] = float(raw_values[name])
    return probs, problems


def _voice_request_clearly_incomplete(text: str) -> bool:
    """Conservative local completeness check for fail-closed error paths.

    Only used when the decider is unavailable or returned unusable answers.
    Clear imperatives with an object (for example ``"open editor"``) stay
    allowed so decider outages do not block actionable requests, while
    trailing partials and bare openers/fragments (``"I want you to"``,
    ``"can you"``, ``"open"``, ``"please"``) are rejected.
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    if is_trailing_partial(stripped):
        return True
    return _intent_complete_level(stripped) < VOICE_GATE_THRESHOLD


def _voice_gate_error_result(
    text: str,
    detail: str,
    *,
    probs: dict[str, float] | None = None,
) -> "VoiceGateResult":
    """Build the fail-open/fail-closed result for a decider error path.

    ``detail`` must already be redacted. Error results are never cached by
    the caller so a later retry can consult the decider again.
    """
    if _voice_request_clearly_incomplete(text):
        return VoiceGateResult(
            verdict=False,
            probs=dict(probs or {}),
            reason=f"fail-closed: incomplete voice request ({detail})",
            error=detail,
        )
    return VoiceGateResult(
        verdict=True,
        probs=dict(probs or {}),
        reason=f"fail-open: {detail}",
        error=detail,
    )


async def voice_gate(
    decider: Any,
    text: str,
    *,
    state: dict | None = None,
    cache: dict[str, bool] | None = None,
    threshold: float | None = None,
) -> VoiceGateResult:
    """Gate a voice transcript with the configured decider (async).

    Asks for both ``addressed_to_agent`` and ``intent_complete`` in one
    decider call. No decider / empty text fail open with ``verdict=True``.
    Decider exceptions and missing/malformed/out-of-range answers fail open
    for clearly actionable requests but fail closed (``verdict=False``) for
    obviously incomplete local partials (trailing connectors, bare openers or
    fragments). A valid low probability (``< threshold``) blocks
    (``verdict=False``), and a valid high score on a trailing partial is
    vetoed. Missing, malformed, out-of-range and error-path answers are
    never cached; valid verdicts are memoized under the exact ``text`` key
    when ``cache`` is provided.
    """
    gate_start = time.perf_counter()
    log_threshold = threshold if threshold is not None else VOICE_GATE_THRESHOLD

    def _finish(result: "VoiceGateResult", *,
                trailing_veto: bool = False) -> VoiceGateResult:
        _emit_voice_gate_log(
            decider, text, state, result,
            threshold=log_threshold,
            trailing_veto=trailing_veto,
            duration_ms=(time.perf_counter() - gate_start) * 1000.0,
        )
        return result

    if cache is not None and text in cache:
        value = cache[text]
        if isinstance(value, VoiceGateResult):
            result = VoiceGateResult(
                verdict=bool(value.verdict), probs=dict(value.probs),
                reason="cached", cached=True, error=None)
        else:
            result = VoiceGateResult(verdict=bool(value), reason="cached",
                                     cached=True)
        return _finish(result)
    if decider is None:
        return _finish(VoiceGateResult(verdict=True,
                                       reason="decider disabled"))
    if not text:
        return _finish(VoiceGateResult(verdict=True,
                                       reason="empty transcript"))
    effective_threshold = threshold
    if effective_threshold is None:
        candidate = getattr(decider, "addressed_threshold", VOICE_GATE_THRESHOLD)
        try:
            candidate = float(candidate)
        except (TypeError, ValueError):
            candidate = VOICE_GATE_THRESHOLD
        if not math.isfinite(candidate) or candidate <= 0:
            candidate = VOICE_GATE_THRESHOLD
        effective_threshold = candidate
    log_threshold = effective_threshold
    try:
        raw = decider.decide(
            [addressed_to_agent(), intent_complete()],
            text=text,
            state=state,
        )
        if inspect.isawaitable(raw):
            answers = await raw
        else:
            answers = raw
    except Exception as exc:
        secret = getattr(decider, "api_key", "")
        detail = redact(f"{type(exc).__name__}: {exc}",
                        extra=(secret if isinstance(secret, str) else "",))
        return _finish(_voice_gate_error_result(text, detail))

    probs, problems = _voice_gate_answers(answers)
    if problems:
        detail = redact("; ".join(problems))
        return _finish(_voice_gate_error_result(text, detail, probs=probs))

    addressed = probs["addressed_to_agent"]
    intent = probs["intent_complete"]
    addressed_ok = addressed >= effective_threshold
    intent_ok = intent >= effective_threshold
    verdict = addressed_ok and intent_ok
    trailing_veto = False
    if verdict and is_trailing_partial(text):
        verdict = False
        trailing_veto = True
        reason = "trailing partial or incomplete request"
    elif verdict:
        reason = "addressed and complete"
    elif not addressed_ok and not intent_ok:
        reason = "not addressed to agent; intent incomplete"
    elif not addressed_ok:
        reason = "not addressed to agent"
    else:
        reason = "intent incomplete"
    if cache is not None:
        cache[text] = verdict
    return _finish(VoiceGateResult(verdict=verdict, probs=probs,
                                  reason=reason),
                   trailing_veto=trailing_veto)


def voice_gate_sync(
    decider: Any,
    text: str,
    *,
    state: dict | None = None,
    cache: dict[str, bool] | None = None,
    threshold: float | None = None,
) -> VoiceGateResult:
    """Synchronous wrapper around :func:`voice_gate` for thread callbacks.

    Uses ``asyncio.run`` normally and falls back to a short-lived helper
    thread when called from a thread that already has a running loop. If
    even the helper thread fails, the redacted error result fails open for
    clearly actionable requests and fails closed for obviously incomplete
    partials, exactly like :func:`voice_gate` error paths.
    """
    start = time.perf_counter()
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(voice_gate(
            decider, text, state=state, cache=cache, threshold=threshold))
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = asyncio.run(voice_gate(
                decider, text, state=state, cache=cache,
                threshold=threshold))
        except Exception as exc:  # defensive: never break the caller
            box["error"] = exc

    thread = threading.Thread(target=_runner, daemon=True,
                              name="openskydive-voice-gate")
    thread.start()
    thread.join()
    result = box.get("result")
    if isinstance(result, VoiceGateResult):
        return result
    secret = getattr(decider, "api_key", "")
    detail = redact(
        f"{type(box.get('error')).__name__}: {box.get('error')}",
        extra=(secret if isinstance(secret, str) else "",))
    result = _voice_gate_error_result(text, detail)
    _emit_voice_gate_log(
        decider, text, state, result,
        threshold=threshold if threshold is not None else VOICE_GATE_THRESHOLD,
        duration_ms=(time.perf_counter() - start) * 1000.0,
    )
    return result


# ---------------------------------------------------------------------------
# Configuration helper


def resolve_decider(
    spec: str | None,
) -> LocalDecider | OpenAICompatibleDecider | OllayaDecider | None:
    """Resolve a decider spec string.

    ``None`` / ``"off"`` -> disabled; ``"local"`` -> ``LocalDecider``;
    ``"openai-compatible"`` or ``"openai-compatible:<model>"`` ->
    ``OpenAICompatibleDecider`` using ``OPENAI_API_KEY``, ``OPENAI_BASE_URL``
    and ``OPENAI_MODEL``; ``"ollaya"`` or ``"ollaya:<model>"`` ->
    ``OllayaDecider`` using ``OPENSKYDIVE_OLLAYA_MODEL`` (default
    ``laya:multilingual``), ``OPENSKYDIVE_OLLAYA_URL`` (default
    ``http://127.0.0.1:11435``), ``OPENSKYDIVE_OLLAYA_TIMEOUT`` and optional
    ``OLLAYA_API_KEY``.  Unknown specs raise ``ValueError``.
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
        if lowered.startswith(prefix + ":") and not model_override:
            raise ValueError("decider model after ':' must not be empty")
        api_key = os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required for the openai-compatible decider")
        base_url = os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
        model = model_override or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
        return OpenAICompatibleDecider(api_key=api_key, base_url=base_url, model=model)

    prefix = "ollaya"
    if lowered == prefix or lowered.startswith(prefix + ":"):
        from .ollaya import OllayaDecider as _OllayaDecider

        if lowered.startswith(prefix + ":"):
            raw_model = cleaned[len(prefix) + 1 :]
            if not raw_model.strip():
                raise ValueError("decider model after ':' must not be empty")
            if any(ch.isspace() for ch in raw_model):
                raise ValueError("decider model must not contain whitespace")
            model_override = raw_model
        else:
            model_override = None
        return _OllayaDecider(model=model_override)

    raise ValueError(f"unknown decider spec: {spec!r}")


def __getattr__(name: str) -> Any:
    if name == "OllayaDecider":
        from .ollaya import OllayaDecider

        return OllayaDecider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
