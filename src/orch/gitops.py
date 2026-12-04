"""All git and gh side effects go through one injectable command executor."""

import json
import re
import subprocess
from pathlib import Path
from typing import Callable, Literal

from orch.handoffs import Finding

Cmd = Callable[[list[str], Path], str]


class CmdError(Exception):
    def __init__(self, argv: list[str], returncode: int, stderr: str):
        super().__init__(f"{' '.join(argv)} exited {returncode}: {stderr.strip()}")
        self.argv, self.returncode, self.stderr = argv, returncode, stderr


def real_cmd(argv: list[str], cwd: Path) -> str:
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise CmdError(argv, r.returncode, r.stderr)
    return r.stdout


class Git:
    def __init__(self, repo: Path, cmd: Cmd = real_cmd):
        self.repo, self.cmd = Path(repo), cmd

    def _git(self, *args: str) -> str:
        return self.cmd(["git", *args], self.repo)

    def is_clean(self) -> bool:
        return self._git("status", "--porcelain", "--untracked-files=no").strip() == ""

    def current_branch(self) -> str:
        return self._git("rev-parse", "--abbrev-ref", "HEAD").strip()

    def branch_exists(self, name: str) -> bool:
        try:
            self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
            return True
        except CmdError:
            return False

    def update_base(self, base: str) -> str | None:
        """Fast-forward the local base branch to origin's, so new work starts from what's merged on
        GitHub. Best effort: returns a warning instead of failing (no remote, offline, diverged)."""
        try:
            self._git("fetch", "--quiet", "origin", base)
            if self.current_branch() == base:
                self._git("merge", "--ff-only", "--quiet", f"origin/{base}")
            else:
                self._git("fetch", "--quiet", "origin", f"{base}:{base}")
            return None
        except CmdError as e:
            return f"could not update {base} from origin ({e.stderr.strip()[:120] or e}); using the local {base}"

    def branches(self) -> list[tuple[str, str, str]]:
        """Local branches, most recent first: (name, when, last commit subject)."""
        out = self._git("for-each-ref", "--sort=-committerdate", "refs/heads",
                        "--format=%(refname:short)%09%(committerdate:relative)%09%(subject)")
        return [tuple((line.split("\t") + ["", ""])[:3]) for line in out.splitlines() if line.strip()]

    def delete_branch(self, name: str) -> None:
        self._git("branch", "-D", name)

    def switch(self, name: str) -> None:
        self._git("switch", name)

    def ensure_branch(self, name: str, base: str) -> None:
        if self.branch_exists(name):
            self._git("switch", name)
        else:
            self._git("switch", "-c", name, base)

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def commit_count(self, base: str, exclude: tuple[str, ...] = ()) -> int:
        """Commits on HEAD since `base`; commits that only touch `exclude` paths don't count."""
        spec = ["--", ".", *(f":(exclude){p}" for p in exclude)] if exclude else []
        return int(self._git("rev-list", "--count", f"{base}..HEAD", *spec).strip() or 0)

    def changed_paths(self, since: str) -> list[str]:
        """Files changed on this branch since `since` (a commit or the base branch). Renames count as
        both the old and the new path."""
        return [p for p in self._git("diff", "--name-only", "--no-renames", f"{since}...HEAD").splitlines() if p]

    def numstat(self, since: str) -> dict[str, tuple[int, int]]:
        """Lines (added, deleted) per file changed since `since`; binary files count as (0, 0)."""
        out = {}
        for line in self._git("diff", "--numstat", "--no-renames", f"{since}...HEAD").splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                add, dele, path = parts
                out[path] = (int(add) if add.isdigit() else 0, int(dele) if dele.isdigit() else 0)
        return out

    def dirty_paths(self) -> list[str]:
        """Uncommitted changes, untracked files included (git's exclude rules still apply)."""
        out = []
        for line in self._git("status", "--porcelain", "--untracked-files=all").splitlines():
            if len(line) > 3:
                out.append(line[3:].split(" -> ")[-1].strip('"'))
        return out

    def add_commit(self, paths: list[str], message: str) -> None:
        self._git("add", "--", *paths)
        self._git("commit", "-m", message)

    def push(self, branch: str) -> None:
        self._git("push", "-u", "origin", branch)


class GitHub:
    def __init__(self, repo: Path, cmd: Cmd = real_cmd):
        self.repo, self.cmd = Path(repo), cmd
        self._name: str | None = None

    def _gh(self, *args: str) -> str:
        return self.cmd(["gh", *args], self.repo)

    def name_with_owner(self) -> str:
        if self._name is None:
            self._name = json.loads(self._gh("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]
        return self._name

    def pr_url(self, pr: int) -> str:
        return f"https://github.com/{self.name_with_owner()}/pull/{pr}"

    def find_pr(self, branch: str) -> int | None:
        prs = json.loads(self._gh("pr", "list", "--head", branch, "--state", "open", "--json", "number") or "[]")
        return prs[0]["number"] if prs else None

    def create_draft_pr(self, branch: str, base: str, title: str, body_file: Path) -> int:
        existing = self.find_pr(branch)
        if existing is not None:
            return existing
        args = ["--head", branch, "--base", base, "--title", title, "--body-file", str(body_file)]
        try:
            out = self._gh("pr", "create", "--draft", *args)
        except CmdError as e:
            if "draft" not in e.stderr.lower():
                raise
            out = self._gh("pr", "create", *args)  # draft PRs unavailable (e.g. private repo on GitHub Free)
        m = re.search(r"/pull/(\d+)", out)
        if not m:
            raise CmdError(["gh", "pr", "create"], 0, f"could not parse PR number from {out!r}")
        return int(m.group(1))

    def edit_body(self, pr: int, body_file: Path) -> None:
        self._gh("pr", "edit", str(pr), "--body-file", str(body_file))

    def comment_review(self, pr: int, body_file: Path) -> None:
        self._gh("pr", "review", str(pr), "--comment", "--body-file", str(body_file))

    def comment(self, pr: int, body_file: Path) -> None:
        self._gh("pr", "comment", str(pr), "--body-file", str(body_file))

    def inline_comment(self, pr: int, commit: str, f: Finding) -> None:
        if f.line is None:
            return
        body = f"**{f.severity}**: {f.summary}" + (f"\n\nRepro: {f.repro}" if f.repro else "")
        self._gh("api", f"repos/{self.name_with_owner()}/pulls/{pr}/comments",
                 "-f", f"body={body}", "-f", f"commit_id={commit}", "-f", f"path={f.file}",
                 "-F", f"line={f.line}", "-f", "side=RIGHT")

    def close_pr(self, pr: int, delete_branch: bool = False) -> None:
        self._gh("pr", "close", str(pr), *(["--delete-branch"] if delete_branch else []))

    def merge_commit(self, pr: int) -> str | None:
        data = json.loads(self._gh("pr", "view", str(pr), "--json", "mergeCommit") or "{}")
        return (data.get("mergeCommit") or {}).get("oid")

    def create_pr(self, branch: str, base: str, title: str, body_file: Path) -> int:
        out = self._gh("pr", "create", "--head", branch, "--base", base, "--title", title, "--body-file", str(body_file))
        m = re.search(r"/pull/(\d+)", out)
        if not m:
            raise CmdError(["gh", "pr", "create"], 0, f"could not parse PR number from {out!r}")
        return int(m.group(1))

    def mark_ready(self, pr: int) -> None:
        try:
            self._gh("pr", "ready", str(pr))
        except CmdError as e:
            if "already" not in e.stderr.lower():  # a PR opened outside orch may not be a draft
                raise

    def pr_state(self, pr: int) -> Literal["OPEN", "MERGED", "CLOSED"]:
        return json.loads(self._gh("pr", "view", str(pr), "--json", "state"))["state"]
