"""Shared test doubles."""

from pathlib import Path
from typing import Callable

from orch.runners import AgentResult


class FakeRunner:
    """Scripted agent runner. script[(role, n)] is called for the n-th call of that role with the cwd."""

    def __init__(self, script: dict[tuple[str, int], Callable[[Path], AgentResult | None]]):
        self.script = script
        self.calls: list[tuple[str, str]] = []
        self.envs: list[dict[str, str]] = []

    def run(self, role, prompt, cwd, env, timeout_s, log_path, interactive=False) -> AgentResult:
        n = sum(1 for r, _ in self.calls if r == role)
        self.calls.append((role, prompt))
        self.envs.append(dict(env))
        fn = self.script.get((role, n))
        if fn is None:
            raise AssertionError(f"unexpected {role} call #{n}")
        result = fn(Path(cwd))
        return result if result is not None else AgentResult(0, False, Path(log_path))
