"""Per-user orch settings that persist across runs and repos (~/.config/orch/settings.json)."""

import json
import os
from pathlib import Path

DEFAULTS = {"tips": True,  # tips: show the tmux cheat sheet in the orch pane
            "agent_view": "one"}  # one: a single agent pane on the right, Ctrl-b Tab cycles; all: side by side


def path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "orch" / "settings.json"


def load() -> dict:
    try:
        return {**DEFAULTS, **json.loads(path().read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def set_value(key: str, value) -> None:
    data = load()
    data[key] = value
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, p)
