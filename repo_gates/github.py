"""Labels and closing issues, read fresh from the GitHub API through the gh CLI.

A re-run of a workflow keeps the original event payload, so labels in the payload miss
one added after the first run. Every read here goes to the API.

gh finds the repository from GH_REPO or the current checkout's remote. In Actions the
token needs pull-requests: read and issues: read; the default token of a repository set
to "read repository contents" has neither and the API answers 403.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from .gitio import GateError

PR_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    pullRequest(number: $number) {
      labels(first: 100) { nodes { name } }
      closingIssuesReferences(first: 50) {
        nodes { number body repository { nameWithOwner } labels(first: 100) { nodes { name } } }
      }
    }
  }
}
"""

@dataclass(frozen=True)
class Issue:
    number: int
    body: str
    labels: frozenset[str]


@dataclass(frozen=True)
class PullRequest:
    number: int
    labels: frozenset[str]
    closing_issues: tuple[Issue, ...]


# gh's messages for a request that never left the machine: a DNS failure, a refused or
# failed TCP connection, a TLS handshake that timed out. Repeating such a call cannot
# apply a write twice, so every method is retried.
UNSENT = re.compile(r"error connecting to |dial tcp |TLS handshake timeout")
RETRY_SECONDS = (2, 5, 10)  # waits before each retry of an unsent call


def gh(*args: str) -> str:
    """Run gh and return stdout. This is the only place the package calls gh."""
    for wait in (*RETRY_SECONDS, None):
        try:
            proc = subprocess.run(["gh", *args], capture_output=True, text=True)
        except FileNotFoundError as exc:
            raise GateError("gh is not installed; the gate reads labels with the gh CLI") from exc
        if not proc.returncode:
            return proc.stdout
        if wait is None or not UNSENT.search(proc.stderr):
            break
        time.sleep(wait)
    raise GateError(
        f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {proc.stderr.strip()}\n"
        "In Actions, give the job permissions contents: read, pull-requests: read and "
        "issues: read (ci-audit: actions: read, checks: read and issues: write), and pass GH_TOKEN. "
        "Locally, run gh auth login."
    )


ESCAPES_FLAG = "--allow-escape-sequences"


class ApiError(GateError):
    """The REST API refused a call; status is the HTTP status gh reported, if any."""

    def __init__(self, message: str, status: int | None):
        super().__init__(message)
        self.status = status


def api(path: str, method: str = "GET", fields: dict[str, str] | None = None, *,
        repository: bool = True, raw: bool = False) -> Any:
    """Call the REST API of the repository gh resolves, or an API-wide path.
    Fields go in the query of a GET and in the body otherwise."""
    endpoint = f"repos/{{owner}}/{{repo}}/{path}".rstrip("/") if repository else path
    args = ["api", "--method", method, endpoint]
    for key, value in (fields or {}).items():
        args += ["-f", f"{key}={value}"]
    try:
        try:
            out = gh(*args)
        except GateError as exc:
            # A current gh refuses to print a body holding terminal escape sequences, such as a
            # job log, without this flag; gh 2.45 (Ubuntu 24.04) has no such flag and prints it.
            if not raw or ESCAPES_FLAG not in str(exc):
                raise
            out = gh(*args, ESCAPES_FLAG)
    except GateError as exc:
        status = re.search(r"\(HTTP (\d{3})\)", str(exc))
        raise ApiError(str(exc), int(status.group(1)) if status else None) from exc
    if raw:
        return out
    return json.loads(out) if out.strip() else None


def _graphql(query: str, number: int) -> dict:
    out = gh("api", "graphql", "-f", f"query={query}", "-F", "owner={owner}", "-F", "repo={repo}",
             "-F", f"number={number}")
    data = json.loads(out)
    if data.get("errors"):
        raise GateError(f"GitHub API error: {data['errors']}")
    return data["data"]["repository"]


def _issue(node: dict) -> Issue:
    return Issue(
        number=node["number"],
        body=node.get("body") or "",
        labels=frozenset(label["name"] for label in node["labels"]["nodes"]),
    )


def pull_request(number: int) -> PullRequest:
    """Read a pull request. Only closing issues in its own repository are kept: `Closes
    owner/other#N` must not let an issue elsewhere approve this repository's change."""
    repository = _graphql(PR_QUERY, number)
    node = repository["pullRequest"]
    if node is None:
        raise GateError(f"pull request #{number} not found")
    own = repository["nameWithOwner"].lower()
    return PullRequest(
        number=number,
        labels=frozenset(label["name"] for label in node["labels"]["nodes"]),
        closing_issues=tuple(_issue(n) for n in node["closingIssuesReferences"]["nodes"]
                             if n["repository"]["nameWithOwner"].lower() == own),
    )


def current_branch_pr() -> int | None:
    """Return the open pull request for the checked-out branch, or None if there is none."""
    try:
        out = gh("pr", "view", "--json", "number", "-q", ".number")
    except GateError:
        return None
    return int(out) if out.strip().isdigit() else None


def report_issue(title: str, text: str) -> None:
    """Comment on the open issue titled title, or open one, with text in a code block."""
    # Report names can contain backticks. A fence longer than any run of
    # backticks in them keeps the whole report inside the block.
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    body = f"{fence}\n{text}\n{fence}"
    if all(os.environ.get(v) for v in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")):
        body += (f"\n\nRun: {os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
                 f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    found = json.loads(gh("issue", "list", "--state", "open", "--search", f'"{title}" in:title',
                          "--json", "number,title", "--limit", "100"))
    numbers = sorted(i["number"] for i in found if i["title"] == title)
    if numbers:
        gh("issue", "comment", str(numbers[0]), "--body", body)
        print(f"Commented on issue #{numbers[0]}.")
    else:
        print(f"Opened {gh('issue', 'create', '--title', title, '--body', body).strip()}")
