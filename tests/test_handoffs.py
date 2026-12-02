import json

import pytest
from pydantic import ValidationError

from orch.handoffs import Finding, HandoffError, ReviewHandoff, load_implementation, load_review

BLOCK = {"severity": "blocking", "file": "main.py", "line": 40, "summary": "ambiguous plant resolution", "repro": "run x"}


def test_valid_fail_review(tmp_path):
    p = tmp_path / "review.json"
    p.write_text(json.dumps({"verdict": "fail", "findings": [BLOCK], "checks_run": ["pytest"]}))
    r = load_review(p)
    assert r.verdict == "fail" and r.findings[0] == Finding(**BLOCK)


def test_fail_without_blocking_rejected():
    with pytest.raises(ValidationError):
        ReviewHandoff(verdict="fail", findings=[{**BLOCK, "severity": "minor"}], checks_run=[])


def test_pass_with_blocking_rejected():
    with pytest.raises(ValidationError):
        ReviewHandoff(verdict="pass", findings=[BLOCK], checks_run=[])


def test_missing_review_file_raises(tmp_path):
    with pytest.raises(HandoffError):
        load_review(tmp_path / "review.json")


def test_malformed_json_raises(tmp_path):
    p = tmp_path / "review.json"
    p.write_text("{not json")
    with pytest.raises(HandoffError):
        load_review(p)


def test_impl_missing_heading_names_it(tmp_path):
    p = tmp_path / "implementation.md"
    p.write_text("## Summary\nx\n## Files changed\n- a\n")
    with pytest.raises(HandoffError) as err:
        load_implementation(p)
    assert "## How to verify" in str(err.value)


def test_impl_ok_returns_text(tmp_path):
    text = "## Summary\nx\n## Files changed\n- a\n## How to verify\nrun it\n"
    p = tmp_path / "implementation.md"
    p.write_text(text)
    assert load_implementation(p) == text


def test_missing_impl_file_raises(tmp_path):
    with pytest.raises(HandoffError):
        load_implementation(tmp_path / "implementation.md")
