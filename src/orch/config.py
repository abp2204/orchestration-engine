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
    timeouts: dict[str, int | None] = Field(
        default_factory=lambda: {"implement": 1200, "review": 600, "validate": 300, "brainstorm": None})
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
