"""Handoff files are the only channel from agents back to the orchestrator."""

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


REQUIRED_IMPL_HEADINGS = ("## Summary", "## Files changed", "## How to verify")


def load_implementation(path: Path) -> str:
    if not path.exists():
        raise HandoffError(f"{path.name} was not written")
    text = path.read_text()
    lines = {line.strip() for line in text.splitlines()}
    missing = [h for h in REQUIRED_IMPL_HEADINGS if h not in lines]
    if missing:
        raise HandoffError(f"{path.name} is missing headings: {', '.join(missing)}")
    return text
