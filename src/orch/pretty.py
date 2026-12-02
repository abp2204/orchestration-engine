"""Turn Claude Code stream-json into readable pane output; keep the raw lines in a log."""

import argparse
import json
import sys

from rich.console import Console


def _short(value, limit: int = 100) -> str:
    text = value if isinstance(value, str) else json.dumps(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render(line: str, console: Console) -> None:
    try:
        evt = json.loads(line)
    except json.JSONDecodeError:
        console.print(line, markup=False, highlight=False)
        return
    kind = evt.get("type")
    if kind == "assistant":
        for block in evt.get("message", {}).get("content", []):
            if block.get("type") == "text" and block.get("text", "").strip():
                console.print(block["text"].strip(), markup=False)
            elif block.get("type") == "tool_use":
                inp = block.get("input", {})
                arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp
                console.print(f"[cyan]▸ {block.get('name')}[/] [dim]{_short(arg)}[/]")
    elif kind == "result":
        style = "green" if evt.get("subtype") == "success" else "red"
        console.print(f"[bold {style}]■ {evt.get('subtype')}[/] {_short(evt.get('result', ''), 300)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="orch pretty")
    ap.add_argument("--log", required=True)
    args = ap.parse_args(argv)
    console = Console()
    with open(args.log, "a") as log:
        for raw in sys.stdin:
            line = raw.rstrip("\n")
            log.write(line + "\n")
            log.flush()
            if line.strip():
                render(line, console)
    return 0


if __name__ == "__main__":
    sys.exit(main())
