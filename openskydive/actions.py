"""Desktop actions exchanged between planners (providers) and executors."""
from __future__ import annotations

from dataclasses import dataclass, field

KINDS = {
    "move", "click", "double_click", "right_click", "drag", "scroll",
    "type", "key", "wait", "open_app", "annotate", "overlay_text",
    "overlay_style", "speak", "delete_file", "send_message",
    "activate_window",
}


@dataclass
class Action:
    kind: str
    # move/click/...: x,y ints | type: text | key: keys | scroll: direction,amount
    # annotate: x,y,radius,label | open_app: app | delete_file/send_message: target/text
    # activate_window: title (substring matched case-insensitively by backends)
    args: dict = field(default_factory=dict)
    source: str = ""  # provider that produced it (provenance for logs)

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown action kind: {self.kind!r}")
        for axis in ("x", "y"):
            if axis in self.args:
                v = self.args[axis]
                if isinstance(v, bool) or not isinstance(v, int):
                    raise TypeError(f"action {axis} must be an int, got {v!r}")
                if v < 0:
                    raise ValueError(f"action {axis} must be >= 0")
        if self.kind == "activate_window":
            title = self.args.get("title")
            if not isinstance(title, str):
                raise TypeError(f"action title must be a str, got {title!r}")
            if len(title.strip()) < 1:
                raise ValueError("action title must be non-empty")

    @classmethod
    def from_dict(cls, data: dict, source: str = "") -> "Action":
        if not isinstance(data, dict) or "kind" not in data:
            raise ValueError(f"action must be an object with 'kind', got {data!r}")
        args = {k: v for k, v in data.items() if k != "kind"}
        return cls(kind=str(data["kind"]), args=args, source=source)

    def describe(self) -> str:
        bits = " ".join(f"{k}={v!r}" for k, v in sorted(self.args.items()))
        return f"{self.kind} {bits}".strip()
