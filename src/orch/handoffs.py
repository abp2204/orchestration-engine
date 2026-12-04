"""Handoff files are the only channel from agents back to the orchestrator."""

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator


class HandoffError(Exception):
    pass


class Finding(BaseModel):
    severity: Literal["blocking", "minor"]
    file: str
    line: int | None = None
    summary: str = Field(min_length=1)
    repro: str = ""


class ReviewHandoff(BaseModel):
    verdict: Literal["pass", "fail"]
    findings: list[Finding]
    checks_run: list[str]

    @model_validator(mode="after")
    def _verdict_matches_findings(self) -> "ReviewHandoff":
        blocking = [f for f in self.findings if f.severity == "blocking"]
        if self.verdict == "fail" and not blocking:
            raise ValueError("verdict 'fail' needs at least one blocking finding")
        if self.verdict == "pass" and blocking:
            raise ValueError("verdict 'pass' cannot have blocking findings")
        return self

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "blocking"]


def load_review(path: Path) -> ReviewHandoff:
    if not path.exists():
        raise HandoffError(f"{path.name} was not written")
    try:
        return ReviewHandoff.model_validate_json(path.read_text())
    except ValidationError as e:
        raise HandoffError(f"{path.name} is invalid: {e}") from e


REQUIRED_IMPL_HEADINGS = ("## Summary", "## Files changed", "## Reading order", "## How to verify")


def load_implementation(path: Path) -> str:
    if not path.exists():
        raise HandoffError(f"{path.name} was not written")
    text = path.read_text()
    lines = {line.strip() for line in text.splitlines()}
    missing = [h for h in REQUIRED_IMPL_HEADINGS if h not in lines]
    if missing:
        raise HandoffError(f"{path.name} is missing headings: {', '.join(missing)}")
    return text


_ORDER_LINE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+`([^`]+)`\s*(?:—|–|-|:)?\s*(.*)$")


def parse_reading_order(implementation_md: str) -> list[tuple[str, str]]:
    """(path, why) pairs from the `## Reading order` section, in the order the implementer gave."""
    out, inside = [], False
    for line in implementation_md.splitlines():
        if line.strip().startswith("## "):
            inside = line.strip() == "## Reading order"
            continue
        if inside and (m := _ORDER_LINE.match(line)):
            out.append((m.group(1).strip(), m.group(2).strip()))
    return out


class TestFinding(BaseModel):
    file: str
    summary: str = Field(min_length=1)
    criterion: str = ""  # the acceptance criterion it is about, if any


class TestReviewHandoff(BaseModel):
    """The brainstorm agent's verdict on the QA agent's tests."""
    verdict: Literal["approve", "reject"]
    findings: list[TestFinding] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _reject_needs_findings(self) -> "TestReviewHandoff":
        if self.verdict == "reject" and not self.findings:
            raise ValueError("verdict 'reject' needs at least one finding")
        return self


def load_test_review(path: Path) -> TestReviewHandoff:
    if not path.exists():
        raise HandoffError(f"{path.name} was not written")
    try:
        return TestReviewHandoff.model_validate_json(path.read_text())
    except ValidationError as e:
        raise HandoffError(f"{path.name} is invalid: {e}") from e


REQUIRED_TESTS_HEADINGS = ("## Summary", "## Test files", "## Criteria coverage", "## Interface")


def load_tests_handoff(path: Path) -> str:
    if not path.exists():
        raise HandoffError(f"{path.name} was not written")
    text = path.read_text()
    lines = {line.strip() for line in text.splitlines()}
    missing = [h for h in REQUIRED_TESTS_HEADINGS if h not in lines]
    if missing:
        raise HandoffError(f"{path.name} is missing headings: {', '.join(missing)}")
    return text


def parse_test_files(tests_md: str) -> list[tuple[str, str]]:
    """(path, what it covers) pairs from the QA handoff's `## Test files` section."""
    out, inside = [], False
    for line in tests_md.splitlines():
        if line.strip().startswith("## "):
            inside = line.strip() == "## Test files"
            continue
        if inside and (m := _ORDER_LINE.match(line)):
            out.append((m.group(1).strip(), m.group(2).strip()))
    return out
