"""Real-time pre-action safety guard (Skydive parity F10/F11).

Every action is checked *before* execution:

- **blocked** — destructive shell patterns, credential exfiltration,
  shutdown/format commands: never executed, whatever the user/provider asks.
- **risky** — irreversible kinds (delete_file, send_message, purchase-ish
  submits): executed only after explicit confirmation. Default policy
  denies when there is no interactive confirmer.
- **ok** — everything else.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from .actions import Action

RISKY_KINDS = {"delete_file", "send_message"}

_SHELL_VERB_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo\s+)?"
    r"(rm|mv|dd|mkfs|shutdown|reboot|poweroff|halt|kill|killall|chmod|chown|nc|ncat)\b", re.I)
_CREDENTIAL_WORD_RE = re.compile(r"\b(password|passwd|secret|api[_-]?key|access[_-]?token)\b", re.I)
_TRANSFER_RE = re.compile(r"\b(curl|wget|upload|post|send|fetch|nc|ncat)\b", re.I)
_URL_RE = re.compile(r"https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_CMDSUB_RE = re.compile(r"\$\(|`")

_BLOCK_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"rm\s+-[rf]+\s+/(\s|$)",          # rm -rf /
        r"sudo\s+(rm|dd|mkfs|shutdown|poweroff|halt)",
        r"mkfs\.", r"dd\s+if=", r"shutdown\b", r"poweroff\b", r"halt\b",
        r"curl[^|]*\|\s*(sh|bash)", r"wget[^|]*\|\s*(sh|bash)",
        r":\(\)\s*\{",                    # fork bomb shape
        r">\s*/dev/sd[a-z]", r"chmod\s+777\s+/",
        r"(api[_-]?key|password|passwd|secret|token)\s*[:=]\s*\S+",
        r"BEGIN (RSA|OPENSSH|PRIVATE) KEY",
    )
]


@dataclass
class Decision:
    verdict: str  # "ok" | "risky" | "blocked"
    reason: str = ""


class ActionBlocked(Exception):
    def __init__(self, action: Action, reason: str):
        super().__init__(f"blocked {action.describe()}: {reason}")
        self.action, self.reason = action, reason


class SafetyGuard:
    def __init__(self, confirmer: Callable[[Action], bool] | None = None):
        # confirmer None => deny risky actions (safe non-interactive default)
        self.confirmer = confirmer

    @staticmethod
    def _haystack(action: Action) -> str:
        return " ".join(str(v) for v in action.args.values())

    def check(self, action: Action) -> Decision:
        hay = self._haystack(action)
        if action.kind in ("type", "key") or hay:
            for pat in _BLOCK_PATTERNS:
                if pat.search(hay):
                    return Decision("blocked", f"matches blocked pattern {pat.pattern!r}")
        if action.kind in RISKY_KINDS:
            return Decision("risky", f"{action.kind} is irreversible and needs review")
        if action.kind in ("type", "key"):
            if _SHELL_VERB_RE.search(hay):
                return Decision(
                    "risky", "typed text looks like a shell command; needs review")
            if _CMDSUB_RE.search(hay):
                return Decision(
                    "risky",
                    "typed text contains command substitution; needs review")
            if _CREDENTIAL_WORD_RE.search(hay):
                return Decision(
                    "risky", "typed text mentions credentials; needs review")
            if _URL_RE.search(hay) and _TRANSFER_RE.search(hay):
                return Decision(
                    "risky", "typed text transfers data to a URL/IP; needs review")
        if action.kind == "key" and any(
                str(k).lower() in ("delete", "backspace")
                for k in action.args.get("keys", [])) and action.args.get("modifiers"):
            return Decision("risky", "modified delete key needs review")
        return Decision("ok")

    def score(self, action: Action) -> tuple[int, list[str]]:
        """Deterministic risk score 0-100 with reasons (observability;
        authorize() remains the enforcement path and mirrors these
        categories: blocked patterns=100, risky kinds=70, modified
        delete=60, shell-verb typing=50, credential/transfer=40)."""
        hay = self._haystack(action)
        reasons: list[str] = []
        value = 0
        for pat in _BLOCK_PATTERNS:
            if pat.search(hay):
                return 100, [f"blocked pattern {pat.pattern!r}"]
        if action.kind in RISKY_KINDS:
            value = max(value, 70)
            reasons.append(f"risky kind {action.kind}")
        if action.kind in ("type", "key"):
            if _SHELL_VERB_RE.search(hay):
                value = max(value, 50)
                reasons.append("shell-verb typing")
            cred = bool(_CREDENTIAL_WORD_RE.search(hay))
            if cred:
                value = max(value, 40)
                reasons.append("credential mention")
            if _CMDSUB_RE.search(hay):
                value = max(value, 60)
                reasons.append("command substitution")
            if _URL_RE.search(hay) and _TRANSFER_RE.search(hay):
                if _IP_RE.search(hay):
                    value = max(value, 70)
                    reasons.append("transfer to IP literal")
                else:
                    value = max(value, 40)
                    reasons.append("URL transfer")
                if cred:
                    value = max(value, 70)
                    reasons.append("credential + transfer")
        if action.kind == "key" and any(
                str(k).lower() in ("delete", "backspace")
                for k in action.args.get("keys", [])) and action.args.get("modifiers"):
            value = max(value, 60)
            reasons.append("modified delete key")
        return value, reasons

    def authorize(self, action: Action) -> None:
        """Raise ActionBlocked, return None, or raise PermissionError if denied."""
        decision = self.check(action)
        if decision.verdict == "blocked":
            raise ActionBlocked(action, decision.reason)
        if decision.verdict == "risky":
            if self.confirmer is None or not self.confirmer(action):
                raise PermissionError(
                    f"risky action not confirmed: {action.describe()} ({decision.reason})")


def interactive_confirmer(input_fn=input) -> Callable[[Action], bool]:
    def confirm(action: Action) -> bool:
        try:
            answer = input_fn(
                f"OpenSkydive wants to run a risky action:\n  {action.describe()}\n"
                "Allow it? [y/N] ")
        except EOFError:
            return False
        return answer.strip().lower() in ("y", "yes")
    return confirm


def denying_confirmer(action: Action) -> bool:
    return False


def allowing_confirmer(action: Action) -> bool:
    """Only wired up by the explicit --auto-confirm-risky CLI flag."""
    return True
