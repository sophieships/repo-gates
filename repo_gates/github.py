"""Labels and closing issues, read fresh from the GitHub API through the gh CLI.

A re-run of a workflow keeps the original event payload, so labels in the payload miss
one added after the first run. Every read here goes to the API.

gh finds the repository from GH_REPO or the current checkout's remote. In Actions the
token needs pull-requests: read and issues: read; the default token of a repository set
to "read repository contents" has neither and the API answers 403.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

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

ISSUE_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) { number body labels(first: 100) { nodes { name } } }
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


def gh(*args: str) -> str:
    """Run gh and return stdout. This is the only place the package calls gh."""
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise GateError("gh is not installed; the gate reads labels with the gh CLI") from exc
    if proc.returncode:
        raise GateError(
            f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {proc.stderr.strip()}\n"
            "In Actions, give the job permissions contents: read, pull-requests: read and "
            "issues: read, and pass GH_TOKEN. Locally, run gh auth login."
        )
    return proc.stdout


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


def issue(number: int) -> Issue:
    node = _graphql(ISSUE_QUERY, number)["issue"]
    if node is None:
        raise GateError(f"issue #{number} not found")
    return _issue(node)


def current_branch_pr() -> int | None:
    """Return the open pull request for the checked-out branch, or None if there is none."""
    try:
        out = gh("pr", "view", "--json", "number", "-q", ".number")
    except GateError:
        return None
    return int(out) if out.strip().isdigit() else None
