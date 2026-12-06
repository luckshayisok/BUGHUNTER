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
class Finding:
    """One bug, written for a human: what is wrong, why it matters, where it is."""

    check: str  # machine name of the check that produced it
    severity: Severity
    title: str  # one line, plain language
    detail: str  # why it matters and how to fix it
    urls: list[str] = field(default_factory=list)  # affected pages
    evidence: list[str] = field(default_factory=list)  # exact statuses, messages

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
        }


@dataclass
class CheckOutcome:
    """The result of one check: its findings, or a note saying what passed."""

    name: str
    findings: list[Finding] = field(default_factory=list)
    passed_note: str | None = None
