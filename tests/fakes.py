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
        self.interactive: list[bool] = []
        self.sessions: list = []
        self.interrupted: list[str] = []
        self.stop_when = None
        self.log_path: Path | None = None

    def interrupt(self, key: str) -> None:
        self.interrupted.append(key)

    def run(self, role, prompt, cwd, env, timeout_s, log_path, interactive=False, stop_when=None,
            session=None) -> AgentResult:
        n = sum(1 for r, _ in self.calls if r == role)
        self.sessions.append(session)
        self.calls.append((role, prompt))
        self.envs.append(dict(env))
        self.interactive.append(interactive)
        self.stop_when, self.log_path = stop_when, Path(log_path)
        fn = self.script.get((role, n))
        if fn is None:
            raise AssertionError(f"unexpected {role} call #{n}")
        result = fn(Path(cwd))
        return result if result is not None else AgentResult(0, False, Path(log_path))


class FakeCmd:
    """Records argv lists; returns canned stdout for the longest matching argv prefix."""

    def __init__(self, responses: dict[tuple[str, ...], object] | None = None):
        self.responses = dict(responses or {})
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], cwd) -> str:
        self.calls.append(list(argv))
        best = None
        for prefix, out in self.responses.items():
            if tuple(argv[: len(prefix)]) == prefix and (best is None or len(prefix) > len(best[0])):
                best = (prefix, out)
        if best is None:
            return ""
        out = best[1]
        if isinstance(out, Exception):
            raise out
        return out(argv) if callable(out) else out

    def called(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]
