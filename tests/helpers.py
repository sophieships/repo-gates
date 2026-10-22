"""A throwaway git repository and an in-process run of the CLI with gh stubbed."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from unittest import mock

from repo_gates import cli
from repo_gates.gitio import GateError


def git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def code_lines(n: int, tag: str, indent: str = "") -> str:
    """n distinct lines, each long enough for git's moved-block detection."""
    return "".join(f'{indent}{tag}_{i} = "{tag}-payload-value-number-{i:05d}"\n' for i in range(n))


@dataclass
class Result:
    code: int
    out: str
    err: str


class FakeGitHub:
    """Answers the gh calls in repo_gates.github from dictionaries.

    prs: {number: {"labels": [...], "closing": [issue numbers]}}
    issues: {number: {"labels": [...], "body": "...", "repo": "owner/name"}}; an issue's repo
      defaults to REPO, the repository the pull requests are in
    api_error: when set, `gh api graphql` fails with this message, as gh does on HTTP 403
    """

    def __init__(self, prs=None, issues=None, branch_pr=None, api_error=None):
        self.prs = prs or {}
        self.issues = issues or {}
        self.branch_pr = branch_pr
        self.api_error = api_error
        self.calls: list[tuple[str, ...]] = []

    REPO = "sophieships/app"

    def _issue(self, number):
        issue = self.issues[number]
        return {"number": number, "body": issue.get("body", ""),
                "repository": {"nameWithOwner": issue.get("repo", self.REPO)},
                "labels": {"nodes": [{"name": n} for n in issue.get("labels", [])]}}

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        if args[:2] == ("pr", "view"):
            if self.branch_pr is None:
                raise GateError("no pull requests found for branch")
            return f"{self.branch_pr}\n"
        if self.api_error is not None:
            raise GateError(f"gh api graphql failed: {self.api_error}")
        fields = dict(a.split("=", 1) for a in args if "=" in a and not a.startswith("query="))
        query = next(a for a in args if a.startswith("query="))
        number = int(fields["number"])
        assert "pullRequest(" in query
        pr = self.prs.get(number)
        node = None if pr is None else {
            "labels": {"nodes": [{"name": n} for n in pr.get("labels", [])]},
            "closingIssuesReferences": {"nodes": [self._issue(i) for i in pr.get("closing", [])]},
        }
        return json.dumps({"data": {"repository": {"nameWithOwner": self.REPO, "pullRequest": node}}})


class RepoCase(unittest.TestCase):
    """Each test gets a repository with one commit on main and a `change` branch."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = self._tmp.name
        self._cwd = os.getcwd()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "ci@example.invalid")
        git(self.repo, "config", "user.name", "CI")
        git(self.repo, "config", "commit.gpgsign", "false")
        self.write("README", "start\n")
        self.commit("base")
        git(self.repo, "checkout", "-q", "-b", "change")
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def write(self, path: str, content: str) -> None:
        target = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as f:
            f.write(content)

    def write_raw(self, path: str, content: bytes) -> None:
        target = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(content)

    def write_bytes(self, path: str, size: int) -> None:
        self.write(path, "x" * (size - 1) + "\n")

    def remove(self, path: str) -> None:
        os.remove(os.path.join(self.repo, path))

    def commit(self, message: str = "change") -> None:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)

    @contextlib.contextmanager
    def on_main(self):
        """Write files on main, then merge main into the change branch."""
        git(self.repo, "checkout", "-q", "main")
        yield
        self.commit("main")
        git(self.repo, "checkout", "-q", "change")
        git(self.repo, "merge", "-q", "--no-edit", "main")

    def cli(self, *argv: str, github: FakeGitHub | None = None) -> Result:
        out, err = io.StringIO(), io.StringIO()
        fake = github or FakeGitHub()
        with mock.patch("repo_gates.github.gh", fake), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return Result(code, out.getvalue(), err.getvalue())

    def size(self, *extra: str, github: FakeGitHub | None = None) -> Result:
        return self.cli("size", "--base", "main", *extra, github=github)

    def size_line(self, result: Result) -> str:
        return result.out.splitlines()[0]
