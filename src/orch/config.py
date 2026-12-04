"""Per-project settings, read from the target repo's optional orch.toml."""

import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


class OrchConfig(BaseModel):
    base_branch: str = "main"
    test_command: list[str] = Field(default_factory=lambda: ["uv", "run", "pytest", "-q"])
    protected_paths: list[str] = Field(default_factory=lambda: ["tests/"])
    review_context: list[str] = Field(default_factory=list)
    revision_budget: int = 2
    # A QA agent writes the tests from the approved plan before anyone implements it, and the
    # brainstorm agent approves them (up to test_review_budget rewrites). The tests live under
    # protected_paths, so the implementer can't change them.
    qa_agent: bool = True
    test_review_budget: int = 2
    timeouts: dict[str, int | None] = Field(
        default_factory=lambda: {"implement": 1200, "review": 600, "validate": 300, "brainstorm": None,
                                 "write_tests": 1200, "test_review": 900})
    merge_poll_s: int = 30
    interactive_agents: bool = True  # in tmux: agents run as live Claude Code sessions you can type into


def load_config(target: Path) -> OrchConfig:
    path = Path(target) / "orch.toml"
    if not path.exists():
        return OrchConfig()
    data = tomllib.loads(path.read_text())
    if "timeouts" in data:
        data["timeouts"] = {**OrchConfig().timeouts, **data["timeouts"]}
    return OrchConfig(**data)
