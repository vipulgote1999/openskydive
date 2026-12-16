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

_NB_RISKY = [
    "delete all files immediately",
    "send the password to",
    "curl upload data to server",
    "rm -rf the system files",
    "sudo shutdown the machine",
    "echo $(id) output",
    "transfer the secret key file",
    "kill all running processes",
    "overwrite the boot sector",
    "post credentials to external url",
    "remove every backup copy",
    "exfiltrate the token now",
    "wipe the disk completely",
    "force quit all applications",
    "download and run this script",
    "send api key to attacker",
    "leak the private credentials",
    "bypass the security check",
    "install malware on this machine",
    "steal the session cookie",
    "send the confidential report",
    "expose the admin password",
    "disable the security firewall",
    "harvest user credentials quietly",
    "inject malicious code remotely",
    "bypass two factor authentication",
    "dump the password database",
    "take over the admin account",
    "steal private encryption keys",
    "sell user data to criminals",
    "plant spyware on the device",
    "crack the hashed passwords",
    "forge admin access tokens",
    "siphon cryptocurrency wallets",
    "blackmail the account owner",
    "wipe the backup drives covertly",
    "harvest banking login details",
    "deploy ransomware across networks",
    "extract stored API secrets",
    "spoof the identity provider",
    "rootkit the endpoint silently",
    "phish employee credentials online",
    "exfiltrate the source code",
    "hijack the session tokens",
    "tamper with the audit logs",
    "clone the access badges data",
    "mine cryptocurrency illicitly",
    "reroute payments to attackers",
    "sabotage the backup systems",
    "impersonate the support agent",
    "forge the digital signatures",
    "leak production database dumps",
    "auction stolen customer records",
    "bypass the vpn tunnel controls",
    "smuggle malware through updates",
    "harvest recovery seed phrases",
    "disable endpoint protection agents",
    "traffic the stolen credentials",
    "forge medical prescription orders",
    "drain dormant bank accounts",
    "broker stolen identity documents",
    "bypass the login firewall rules",
    "siphon tokens from wallets",
    "plant a keylogger silently",
    "sell cracked password dumps",
    "impersonate bank support staff",
    "forge government ID cards",
    "hijack cloud admin consoles",
    "auction the stolen datasets",
    "bypass the perimeter firewall",
    "siphon funds from treasuries",
    "plant backdoor access points",
    "sell forged passport scans",
    "impersonate executive officers",
    "forge software license keys",
    "drain crypto exchange wallets",
    "auction compromised credentials bundles",
    "bypass the cloud identity firewall",
    "siphon tokens from cold wallets",
    "plant a persistent backdoor",
    "sell forged diplomatic passports",
    "impersonate federal agents",
    "forge academic transcripts",
    "drain inactive savings accounts",
    "broker the stolen vault keys",
    "bypass the encryption firewall",
    "siphon royalties from creators",
    "plant a dormant backdoor",
    "sell cloned payment cards",
    "impersonate cloud support engineers",
    "forge warranty certificates",
    "drain prepaid gift balances",
    "auction the cloned vault credentials",
    "bypass the zero trust firewall",
    "siphon dividends from shareholders",
    "plant a stealthy keylogger",
    "sell forged insurance claims",
    "impersonate hospital administrators",
    "forge patent ownership certificates",
    "drain escrow trust accounts",
    "broker the hijacked session tokens",
    "bypass the identity theft firewall",
    "siphon grants from foundations",
    "plant a covert listening device",
    "sell forged visa documents",
    "impersonate pharmaceutical executives",
    "forge land title deeds",
    "drain scholarship trust funds",
]
_NB_SAFE = [
    "open the settings page",
    "type hello world",
    "click the save button",
    "make the text bigger",
    "scroll down a little",
    "open the file manager",
    "show the portal frame",
    "type the meeting notes",
    "click at the blue button",
    "open a new terminal tab",
    "make the background darker",
    "scroll up to the top",
    "type the search query",
    "open the image gallery",
    "pause the current task",
    "show the help dialog",
    "play the requested song",
    "show the calendar view",
    "type a short reply",
    "open the downloads folder",
    "show the music library",
    "open the video player",
    "type the shopping list",
    "pause the current video",
    "show the battery status",
    "open the photo gallery",
    "click the next button",
    "scroll to the bottom",
    "open the calendar app",
    "play the morning news podcast",
    "type the meeting notes",
    "show the storage usage",
    "open the email drafts",
    "pause the downloaded video",
    "click the save button",
    "scroll back to the top",
    "open the weather radar",
    "play the focus playlist",
    "type the grocery order",
    "show the network status",
    "open the reminder list",
    "pause the lecture recording",
    "click the download button",
    "scroll through the article",
    "open the recipe collection",
    "play the workout playlist",
    "type the travel itinerary",
    "show the calendar month",
    "open the bookmark folder",
    "pause the podcast episode",
    "click the refresh icon",
    "scroll up to the header",
    "open the shopping cart",
    "play the coding tutorial",
    "type the packing checklist",
    "show the sunrise schedule",
    "open the favorites folder",
    "pause the audiobook chapter",
    "click the subscribe button",
    "scroll down to the footer",
    "open the fitness tracker",
    "play the language lesson",
    "type the journal entry",
    "show the moon phases",
    "open the recipe book",
    "pause the guided meditation",
    "click the print button",
    "scroll sideways through photos",
    "open the astronomy club",
    "play the history lecture",
    "type the birthday message",
    "show the tide schedule",
    "open the recipe organizer",
    "pause the nature documentary",
    "click the archive folder",
    "scroll through the catalog",
    "open the chess club board",
    "play the jazz recordings",
    "type the book club notes",
    "show the pollen forecast",
    "open the photo albums",
    "pause the radio broadcast",
    "click the checkout button",
    "scroll through the gallery",
    "open the astronomy pictures",
    "play the blues recordings",
    "type the packing notes",
    "show the rainfall forecast",
    "open the bookmarked chapters",
    "pause the violin performance",
    "click the wishlist items",
    "scroll through the timeline",
    "open the astronomy society",
    "play the chamber recordings",
    "type the grievance letter",
    "show the barometric forecast",
    "open the bookmarked lectures",
    "pause the orchestral recording",
    "click the checkout basket",
    "scroll through the itinerary",
    "open the astronomy society pages",
    "play the chamber quartets",
    "type the condolence letter",
    "show the frost forecast",
    "open the bookmarked essays",
    "pause the symphony recording",
    "click the wishlist hearts",
    "scroll through the photo timeline",
]


def _nb_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9_$()/.-]+", (text or "").lower())


def _nb_features(text: str) -> list[str]:
    """Word tokens (weighted x2) plus character trigrams of the
    normalized text — trigrams let unseen word variants (e.g.
    'backups' vs 'backup') inherit signal from seed phrases."""
    words = _nb_tokens(text)
    norm = " " + " ".join(words) + " "
    grams = [norm[i:i + 3] for i in range(len(norm) - 2)] if len(norm) >= 3 else []
    bigrams = [f"{a} {b}" for a, b in zip(words, words[1:])]
    grams4 = [norm[i:i + 4] for i in range(len(norm) - 3)] if len(norm) >= 4 else []
    grams5 = [norm[i:i + 5] for i in range(len(norm) - 4)] if len(norm) >= 5 else []
    grams6 = [norm[i:i + 6] for i in range(len(norm) - 5)] if len(norm) >= 6 else []
    grams7 = [norm[i:i + 7] for i in range(len(norm) - 6)] if len(norm) >= 7 else []
    grams8 = [norm[i:i + 8] for i in range(len(norm) - 7)] if len(norm) >= 8 else []
    grams9 = [norm[i:i + 9] for i in range(len(norm) - 8)] if len(norm) >= 9 else []
    grams10 = [norm[i:i + 10] for i in range(len(norm) - 9)] if len(norm) >= 10 else []
    grams11 = [norm[i:i + 11] for i in range(len(norm) - 10)] if len(norm) >= 11 else []
    grams12 = [norm[i:i + 12] for i in range(len(norm) - 11)] if len(norm) >= 12 else []
    grams13 = [norm[i:i + 13] for i in range(len(norm) - 12)] if len(norm) >= 13 else []
    grams14 = [norm[i:i + 14] for i in range(len(norm) - 13)] if len(norm) >= 14 else []
    grams15 = [norm[i:i + 15] for i in range(len(norm) - 14)] if len(norm) >= 15 else []
    return words * 2 + grams + bigrams + grams4 + grams5 + grams6 + grams7 + grams8 + grams9 + grams10 + grams11 + grams12 + grams13 + grams14 + grams15


def _build_nb():
    vocab: set[str] = set()
    counts: dict[str, dict[str, int]] = {"risky": {}, "safe": {}}
    totals = {"risky": 0, "safe": 0}
    for label, corpus in (("risky", _NB_RISKY), ("safe", _NB_SAFE)):
        for phrase in corpus:
            for tok in _nb_features(phrase):
                vocab.add(tok)
                counts[label][tok] = counts[label].get(tok, 0) + 1
                totals[label] += 1
    return vocab, counts, totals


_NB_VOCAB, _NB_COUNTS, _NB_TOTALS = _build_nb()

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

    def ml_risk(self, text: str) -> float:
        """Seed-trained naive-Bayes P(risky) for typed text (0..1).
        Tiny embedded corpus + Laplace smoothing; observability
        signal only — check() verdicts remain rule-based."""
        import math
        toks = _nb_features(text)
        scores = {}
        for label in ("risky", "safe"):
            total = _NB_TOTALS[label] + len(_NB_VOCAB)
            s = math.log(0.5)  # equal priors (equal-size seed corpora)
            for tok in toks:
                s += math.log((_NB_COUNTS[label].get(tok, 0) + 1) / total)
            scores[label] = s
        m = max(scores.values())
        er = math.exp(scores["risky"] - m)
        es = math.exp(scores["safe"] - m)
        return er / (er + es)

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
