"""Ollaya typed-decision backend (stdlib-only HTTP client).

Talks to the local Ollaya daemon's ``POST /api/decide`` endpoint and maps
OpenSkydive's typed ``Question`` / ``Answer`` protocol onto Ollaya's
``noul`` (predicate), ``choice`` and ``score`` schemas.

The default model is ``laya:multilingual`` (primary); callers may select
``decima:small`` as a fallback with ``ollaya:decima:small``.  Ollaya
models are text-only ONNX encoders, so passing images raises
``DecisionError`` rather than pretending the model saw a screenshot.
This module never pulls models or starts the daemon.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Sequence

from . import logging_utils as _logging_utils
from .decide import Answer, DecisionError, MalformedDecisionError, Question
from .netpolicy import URLPolicyError, validate_local_provider_url

Transport = Callable[[dict[str, Any]], Any]

DEFAULT_MODEL = "laya:multilingual"
DEFAULT_BASE_URL = "http://127.0.0.1:11435"
DEFAULT_TIMEOUT = 3.0

_SAFE_ERROR_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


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


def _redact_error(exc: Any, secret: str = "") -> str:
    try:
        extra = (secret,) if isinstance(secret, str) and len(secret) >= 8 else ()
        if isinstance(exc, BaseException):
            text = f"{type(exc).__name__}: {exc}"
        else:
            text = str(exc)
        return _logging_utils.redact(text, extra)
    except Exception:
        return "<error>"


def _answer_log_dict(answer: Answer) -> dict[str, Any]:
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

# Low -> high risk labels for the common risk() scales.  Other score
# questions get neutral "N of highest" level descriptions.
_RISK_SCORE_LABELS: dict[int, tuple[str, ...]] = {
    2: ("low risk", "high risk"),
    3: ("low risk", "moderate risk", "high risk"),
    4: ("low risk", "moderate risk", "high risk", "very high risk"),
    5: ("not risky", "low risk", "moderate risk", "high risk", "very high risk"),
}


def _env_timeout() -> float:
    raw = os.environ.get("OPENSKYDIVE_OLLAYA_TIMEOUT", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return DEFAULT_TIMEOUT
        if math.isfinite(value) and value > 0:
            return value
    return DEFAULT_TIMEOUT


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    """Redacted HTTP error message: status and safe Ollaya error code only."""
    code: str | None = None
    try:
        body = exc.read(4096)
        if isinstance(body, (bytes, bytearray)):
            body = body.decode("utf-8", errors="replace")
        data = json.loads(body)
        if isinstance(data, dict):
            candidate = data.get("code")
            if isinstance(candidate, str) and _SAFE_ERROR_CODE.match(candidate):
                code = candidate
    except Exception:
        code = None
    message = f"ollaya request failed: HTTP {exc.code}"
    if code:
        message += f" {code}"
    return message


def _network_error_message(exc: BaseException) -> str:
    reason = getattr(exc, "reason", exc)
    if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
        reason, (TimeoutError, socket.timeout)
    ):
        return "ollaya request failed: timeout"
    if isinstance(reason, BaseException):
        return f"ollaya request failed: {type(reason).__name__}"
    return "ollaya request failed: network error"


def _score_criteria(q: Question, levels: int) -> list[str]:
    if q.name == "risk" and levels in _RISK_SCORE_LABELS:
        return list(_RISK_SCORE_LABELS[levels])
    top = levels - 1
    criteria: list[str] = []
    for index in range(levels):
        if index == 0:
            criteria.append(f"{index} of {top} (lowest)")
        elif index == top:
            criteria.append(f"{index} of {top} (highest)")
        else:
            criteria.append(f"{index} of {top}")
    return criteria


def _number(
    value: Any,
    name: str,
    field: str,
    *,
    low: float | None = None,
    high: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MalformedDecisionError(
            f"ollaya answer {field!r} for {name!r} must be a number"
        )
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError) as exc:
        raise MalformedDecisionError(
            f"ollaya answer {field!r} for {name!r} must be a finite number"
        ) from exc
    if not math.isfinite(number):
        raise MalformedDecisionError(
            f"ollaya answer {field!r} for {name!r} must be finite"
        )
    if low is not None and number < low:
        raise MalformedDecisionError(
            f"ollaya answer {field!r} for {name!r} is out of range"
        )
    if high is not None and number > high:
        raise MalformedDecisionError(
            f"ollaya answer {field!r} for {name!r} is out of range"
        )
    return number


def _parse_probabilities(
    value: Any,
    name: str,
    field: str,
    options: list[str] | None = None,
) -> dict[str, float]:
    if not isinstance(value, dict):
        raise MalformedDecisionError(
            f"ollaya answer {field!r} for {name!r} must be an object"
        )
    validated: dict[str, float] = {}
    for key, raw_value in value.items():
        if not isinstance(key, str) or not key.strip():
            raise MalformedDecisionError(
                f"ollaya answer {field!r} for {name!r} has an invalid key"
            )
        validated[key] = _number(raw_value, name, field, low=0.0, high=1.0)
    if options is None:
        return validated

    folded: dict[str, list[str]] = {}
    for option in options:
        folded.setdefault(option.casefold(), []).append(option)
    canonical: dict[str, float] = {}
    for key, probability in validated.items():
        if key in options:
            option = key
        else:
            matches = folded.get(key.casefold(), [])
            if len(matches) != 1:
                raise MalformedDecisionError(
                    f"ollaya answer {field!r} for {name!r} contains an unknown option"
                )
            option = matches[0]
        canonical[option] = probability
    # Preserve the question's option order in the returned Answer.
    return {option: canonical.get(option, 0.0) for option in options}


def _confidence(raw: dict[str, Any], name: str) -> float | None:
    if "confidence" not in raw or raw["confidence"] is None:
        return None
    return _number(raw["confidence"], name, "confidence", low=0.0, high=1.0)


def _extract_answers(response: Any) -> dict[str, Any]:
    if isinstance(response, (bytes, bytearray)):
        response = response.decode("utf-8", errors="replace")
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except (json.JSONDecodeError, TypeError) as exc:
            raise MalformedDecisionError("ollaya returned invalid JSON") from exc
    if not isinstance(response, dict):
        raise MalformedDecisionError("ollaya response must be a JSON object")
    answers = response.get("answers")
    if not isinstance(answers, dict):
        raise MalformedDecisionError("ollaya response missing 'answers' object")
    return answers


class OllayaDecider:
    """Typed decision backend over the local Ollaya daemon's HTTP API."""

    name = "ollaya-decider"

    @property
    def backend(self) -> str:
        return f"ollaya:{self.model}"

    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        api_key: str | None = None,
        transport: Transport | None = None,
        keep_alive: str | None = None,
    ) -> None:
        if model is None:
            env_model = os.environ.get("OPENSKYDIVE_OLLAYA_MODEL", "").strip()
            model = env_model or DEFAULT_MODEL
        model = model.strip()
        if not model:
            raise ValueError("ollaya model must not be empty")
        if any(ch.isspace() for ch in model):
            raise ValueError("ollaya model must not contain whitespace")
        self.model = model
        # Voice-gate calibration threshold: concise noul wording + plain
        # "User says: ..." state scores laya commands high (>=0.707) and
        # chatter lower; 0.60 separates them.  decima:small is an
        # experimental fallback (weak/noisy) with a lower threshold.
        threshold_raw = os.environ.get(
            "OPENSKYDIVE_OLLAYA_ADDRESSED_THRESHOLD", "").strip()
        threshold: float | None = None
        if threshold_raw:
            try:
                parsed = float(threshold_raw)
            except ValueError:
                parsed = 0.0
            if math.isfinite(parsed) and 0.0 < parsed <= 1.0:
                threshold = parsed
        if threshold is None:
            threshold = 0.60 if self.model.casefold().startswith("laya") else 0.30
        self.addressed_threshold = threshold

        if base_url is None:
            base_url = (
                os.environ.get("OPENSKYDIVE_OLLAYA_URL", "").strip()
                or DEFAULT_BASE_URL
            )
        self.base_url = base_url.strip().rstrip("/") or DEFAULT_BASE_URL

        if timeout is None:
            timeout = _env_timeout()
        if isinstance(timeout, bool):
            raise ValueError("ollaya timeout must be a positive number")
        try:
            timeout_value = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("ollaya timeout must be a positive number") from exc
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError("ollaya timeout must be a positive number")
        self.timeout = timeout_value

        if api_key is None:
            api_key = os.environ.get("OLLAYA_API_KEY", "")
        self.api_key = api_key.strip() if isinstance(api_key, str) else ""
        self._transport = transport
        self.keep_alive = keep_alive
        try:
            if len(self.api_key) >= 8:
                _logging_utils.remember_secret(self.api_key)
        except Exception:
            pass
        if _logging_active():
            try:
                _logging_utils.log_event("config", "ollaya_init", {
                    "model": self.model,
                    "endpoint": _safe_log_endpoint(
                        self.base_url.rstrip("/") + "/api/decide",
                        self.api_key),
                    "timeout": self.timeout,
                    "addressed_threshold": self.addressed_threshold,
                    "has_api_key": bool(self.api_key),
                    "keep_alive": bool(self.keep_alive),
                }, level=logging.DEBUG, component="ollaya")
            except Exception:
                pass

    def _local_answer(self, q: Question) -> Answer:
        options = list(q.options or [])
        if not options:
            return Answer(
                name=q.name,
                kind=q.kind,
                choice=None,
                probabilities={},
                backend=self.backend,
            )
        return Answer(
            name=q.name,
            kind=q.kind,
            choice=options[0],
            probabilities={options[0]: 1.0},
            confidence=1.0,
            backend=self.backend,
        )

    def _build_question(self, q: Question) -> dict[str, Any]:
        if q.kind == "predicate":
            return {"type": "noul", "instructions": q.instructions}
        if q.kind == "choice":
            options = list(q.options or [])
            if len(options) > 255:
                raise DecisionError(
                    f"choice question {q.name!r} exceeds ollaya's 255-option limit"
                )
            return {
                "type": "choice",
                "instructions": q.instructions,
                "criteria": options,
            }
        if q.kind == "score":
            levels = q.levels or 5
            return {
                "type": "score",
                "instructions": q.instructions,
                "criteria": _score_criteria(q, levels),
            }
        raise DecisionError(f"unsupported question kind: {q.kind!r}")

    def _build_state(self, text: str, state: dict | None) -> Any:
        if text and state is not None:
            value: Any = {"text": text, "state": state}
        elif text:
            value = f"User says: {text}"
        elif state is not None:
            value = state
        else:
            value = ""
        try:
            json.dumps(
                value,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise DecisionError("ollaya state must be JSON-serializable") from exc
        return value

    def _build_payload(
        self,
        questions: list[Question],
        text: str,
        images: Sequence[Any],
        state: dict | None,
    ) -> dict[str, Any]:
        if images:
            raise DecisionError(
                "ollaya decider is text-only; images are not supported"
            )
        state_value = self._build_state(text, state)
        outgoing: dict[str, Any] = {}
        for q in questions:
            outgoing[q.name] = self._build_question(q)
        payload: dict[str, Any] = {
            "model": self.model,
            "state": state_value,
            "questions": outgoing,
        }
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        try:
            json.dumps(
                payload,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise DecisionError("ollaya request must be JSON-serializable") from exc
        return payload

    def _post(self, payload: dict[str, Any]) -> str:
        try:
            validate_local_provider_url(
                self.base_url, allowed_schemes=("http", "https")
            )
        except URLPolicyError as exc:
            raise DecisionError(
                f"ollaya endpoint rejected: {exc}"
            ) from exc
        url = self.base_url.rstrip("/") + "/api/decide"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            url, data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise DecisionError(_http_error_message(exc)) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            raise DecisionError(_network_error_message(exc)) from exc

    def _parse_answer(self, q: Question, raw: Any) -> Answer:
        if not isinstance(raw, dict):
            raise MalformedDecisionError(
                f"ollaya answer for {q.name!r} must be an object"
            )
        expected_type = {
            "predicate": "noul",
            "choice": "choice",
            "score": "score",
        }[q.kind]
        if raw.get("type") != expected_type:
            raise MalformedDecisionError(
                f"ollaya answer for {q.name!r} has wrong type"
            )
        answer = Answer(name=q.name, kind=q.kind, backend=self.backend)

        if q.kind == "predicate":
            if "noul" not in raw:
                raise MalformedDecisionError(
                    f"ollaya answer for {q.name!r} missing 'noul'"
                )
            answer.probability = _number(
                raw["noul"], q.name, "noul", low=0.0, high=1.0
            )
        elif q.kind == "choice":
            options = list(q.options or [])
            choice = raw.get("choice")
            if not isinstance(choice, str) or not choice.strip():
                raise MalformedDecisionError(
                    f"ollaya answer 'choice' for {q.name!r} must be a string"
                )
            if choice not in options:
                matches = [
                    option for option in options if option.casefold() == choice.casefold()
                ]
                if len(matches) == 1:
                    choice = matches[0]
                else:
                    raise MalformedDecisionError(
                        f"ollaya answer 'choice' for {q.name!r} is not an option"
                    )
            answer.choice = choice
            raw_probabilities = raw.get("probabilities")
            if raw_probabilities is None:
                answer.probabilities = {
                    option: (1.0 if option == choice else 0.0) for option in options
                }
            else:
                answer.probabilities = _parse_probabilities(
                    raw_probabilities, q.name, "probabilities", options
                )
            answer.confidence = _confidence(raw, q.name)
        else:  # score
            levels = q.levels or 5
            if "score" not in raw:
                raise MalformedDecisionError(
                    f"ollaya answer for {q.name!r} missing 'score'"
                )
            answer.score = _number(
                raw["score"], q.name, "score", low=0.0, high=float(levels - 1)
            )
            raw_probabilities = raw.get("probabilities")
            if raw_probabilities is not None:
                answer.probabilities = _parse_probabilities(
                    raw_probabilities, q.name, "probabilities"
                )
            answer.confidence = _confidence(raw, q.name)
        return answer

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
        payload: dict[str, Any] | None = None
        response_for_log: Any = None
        answers_log: list[dict[str, Any]] = []
        error_for_log: str | None = None
        local_questions = 0
        remote_questions = 0
        try:
            if images:
                raise DecisionError(
                    "ollaya decider is text-only; images are not supported"
                )
            seen: set[str] = set()
            for q in questions:
                if q.name in seen:
                    raise DecisionError(f"duplicate question name: {q.name!r}")
                seen.add(q.name)

            local_answers: dict[int, Answer] = {}
            remote: list[tuple[int, Question]] = []
            for index, q in enumerate(questions):
                if q.kind == "choice" and len(q.options or []) < 2:
                    local_answers[index] = self._local_answer(q)
                else:
                    remote.append((index, q))
            local_questions = len(local_answers)
            remote_questions = len(remote)

            remote_answers: dict[str, Answer] = {}
            if remote:
                payload = self._build_payload(
                    [q for _, q in remote], text, images, state
                )
                try:
                    if self._transport is not None:
                        response = self._transport(payload)
                        if inspect.isawaitable(response):
                            response = await response
                    else:
                        response = await asyncio.to_thread(self._post, payload)
                except DecisionError as exc:
                    error_for_log = _redact_error(exc, self.api_key)
                    raise
                except urllib.error.HTTPError as exc:
                    message = _http_error_message(exc)
                    error_for_log = _redact_error(message, self.api_key)
                    raise DecisionError(message) from exc
                except (urllib.error.URLError, TimeoutError, socket.timeout,
                        OSError) as exc:
                    message = _network_error_message(exc)
                    error_for_log = _redact_error(message, self.api_key)
                    raise DecisionError(message) from exc
                except Exception as exc:
                    message = (
                        f"ollaya request failed: {type(exc).__name__}")
                    error_for_log = _redact_error(
                        f"{message}: {exc}", self.api_key)
                    raise DecisionError(message) from exc

                response_for_log = response
                answers_raw = _extract_answers(response)
                for _, q in remote:
                    if q.name not in answers_raw:
                        raise MalformedDecisionError(
                            f"ollaya response missing answer for {q.name!r}"
                        )
                    remote_answers[q.name] = self._parse_answer(
                        q, answers_raw[q.name]
                    )

            elapsed_ms = (time.perf_counter() - start) * 1000.0
            out: list[Answer] = []
            for index, q in enumerate(questions):
                answer = (
                    local_answers[index] if index in local_answers
                    else remote_answers[q.name]
                )
                answer.latency_ms = elapsed_ms
                out.append(answer)
            answers_log = [_answer_log_dict(answer) for answer in out]
            return out
        except BaseException as exc:
            if error_for_log is None:
                error_for_log = _redact_error(exc, self.api_key)
            raise
        finally:
            if active:
                try:
                    response_log = {
                        "raw": response_for_log,
                        "answers": answers_log,
                        "predicate_probs": {
                            item.get("name"): item.get("probability")
                            for item in answers_log
                            if item.get("kind") == "predicate"
                        },
                        "probabilities": {
                            item.get("name"): item.get("probabilities")
                            for item in answers_log
                            if item.get("probabilities") is not None
                        },
                        "confidence": {
                            item.get("name"): item.get("confidence")
                            for item in answers_log
                            if item.get("confidence") is not None
                        },
                    }
                    parsed_raw = response_for_log
                    if isinstance(parsed_raw, (bytes, bytearray)):
                        parsed_raw = parsed_raw.decode("utf-8", "replace")
                    if isinstance(parsed_raw, str):
                        try:
                            parsed_raw = json.loads(parsed_raw)
                        except Exception:
                            parsed_raw = None
                    if isinstance(parsed_raw, dict):
                        if "usage" in parsed_raw:
                            response_log["usage"] = parsed_raw.get("usage")
                    validation_error = (
                        payload is None and response_for_log is None
                        and error_for_log is not None)
                    _logging_utils.log_model_call(
                        "decide.ollaya",
                        model=self.model,
                        backend=f"ollaya:{self.model}",
                        endpoint=_safe_log_endpoint(
                            self.base_url.rstrip("/") + "/api/decide",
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
                            "transport": (
                                "injected" if self._transport is not None
                                else "urllib"),
                            "addressed_threshold": self.addressed_threshold,
                            "local_questions": local_questions,
                            "remote_questions": remote_questions,
                            "validation_error": bool(validation_error),
                            "timeout": self.timeout,
                        },
                    )
                except Exception:
                    pass
