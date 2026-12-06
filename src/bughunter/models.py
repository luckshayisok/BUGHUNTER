"""Data types shared by every check."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum


class Severity(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3

    @property
    def label(self) -> str:
        return self.name.capitalize()


@dataclass
class Demo:
    """How to show one bug on screen, for the bug video."""

    url: str  # page to open
    caption: str  # one plain sentence shown under the video
    highlight: str = ""  # visible text to outline on the page
    link: str = ""  # or: the address of a link to outline
    field: str = ""  # calculator field (label, name or id) to type into first
    value: str | None = None  # what to type into it

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in ("", None)}

    @classmethod
    def from_dict(cls, data: dict) -> "Demo":
        return cls(**{k: data[k] for k in ("url", "caption", "highlight", "link", "field", "value") if k in data})


@dataclass
class Finding:
    """One bug, written for a human: what is wrong, why it matters, where it is."""

    check: str  # machine name of the check that produced it
    severity: Severity
    title: str  # one line, plain language
    detail: str  # why it matters and how to fix it
    urls: list[str] = field(default_factory=list)  # affected pages
    evidence: list[str] = field(default_factory=list)  # exact statuses, messages
    demos: list[Demo] = field(default_factory=list)  # how to show it on screen, if it can be shown

    @property
    def weight(self) -> int:
        """How widespread the bug is; used to order findings of equal severity."""
        return max(len(self.urls), len(self.evidence))

    def to_dict(self) -> dict:
        return {
            "check": self.check,
            "severity": self.severity.label,
            "title": self.title,
            "detail": self.detail,
            "urls": self.urls,
            "evidence": self.evidence,
            "demos": [d.to_dict() for d in self.demos],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Finding":
        return cls(data["check"], Severity[data["severity"].upper()], data["title"], data["detail"],
                   data.get("urls", []), data.get("evidence", []),
                   [Demo.from_dict(d) for d in data.get("demos", [])])


@dataclass
class CheckOutcome:
    """The result of one check: its findings, or a note saying what passed."""

    name: str
    findings: list[Finding] = field(default_factory=list)
    passed_note: str | None = None
