"""GitHub operations shared by the merge train."""

from __future__ import annotations

import functools
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import quote

from .github import ApiError, api
from .gitio import GateError

PREFIX = "train/"
SUSPECT = "queue-suspect"
CLEARED = "queue-cleared"
DEFAULT_PRIORITY_LABEL = "queue-priority"
STATUS = "merge train"  # commit status on the default branch's head after a landing
MERGE_MESSAGE = "Merge pull request #{number} into the merge train"
MEMBER = re.compile(r"^Merge pull request #(\d+) into the merge train(?:\n\nStacked on #(\d+))?")
# GitHub's closing keywords. A merge made with the workflow token does not close the issues a
# pull request body names, but the same keywords in a merge commit on the default branch do.
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+#(\d+)\b", re.IGNORECASE)
RUN_POLLS = 12  # a dispatched run is listed within seconds; wait up to a minute for it
RUN_POLL_SECONDS = 5
MERGE_TRIES = 6  # while GitHub recomputes mergeability it answers a merge with 405 and a read with null


@dataclass(frozen=True)
class Settings:
    workflow: str
    check: str
    label: str
    max_batch: int
    wait: int = 0  # seconds to wait for a train's run that is still in progress
    hosted_authors: tuple[str, ...] = ()
    hosted_input: str = ""
    priority_label: str = DEFAULT_PRIORITY_LABEL
    targeted_input: str = ""
    stacked: bool = False  # a pull request based on another queued one's branch rides as its child
    # Pull requests this call removed from the queue, or that changed under it. GitHub can show the
    # labels for a while after the removal, so they stay out until the next call, which starts with
    # new settings.
    passed_over: set[int] = field(default_factory=set, init=False, compare=False)

    @property
    def queue_labels(self) -> tuple[str, str]:
        return self.label, self.priority_label


@dataclass(frozen=True)
class Member:
    number: int
    head: str  # the pull request head the train merged
    tree: str  # the train's tree with this member
    tree_before: str  # the train's tree before this member
    parent: int | None = None


@dataclass(frozen=True)
class QueuedPull:
    pull: dict
    why: str
    parent: int | None


def default_branch() -> str:
    return api("")["default_branch"]


def train_refs() -> list[dict]:
    return [ref for ref in api(f"git/matching-refs/heads/{PREFIX}")
            if ref["ref"].startswith(f"refs/heads/{PREFIX}")]


def branch_head(branch: str) -> str:
    return api(f"git/ref/heads/{quote(branch, safe='/')}")["object"]["sha"]


def create_branch(branch: str, sha: str) -> None:
    api("git/refs", "POST", {"ref": f"refs/heads/{branch}", "sha": sha})


def delete_branch(branch: str) -> None:
    api(f"git/refs/heads/{branch}", "DELETE")


def get_commit(ref: str) -> dict:
    return api(f"commits/{quote(ref, safe='')}")


def tree(ref: str) -> str:
    return get_commit(ref)["commit"]["tree"]["sha"]


def get_pull(number: int) -> dict:
    return api(f"pulls/{number}")


def settled_pull(number: int) -> dict:
    """The pull request once GitHub has computed whether it can merge; `mergeable` stays None when it does not."""
    for attempt in range(1, MERGE_TRIES + 1):
        pull = get_pull(number)
        if pull["mergeable"] is not None or attempt == MERGE_TRIES:
            return pull
        time.sleep(RUN_POLL_SECONDS)


def labels(pull: dict) -> set[str]:
    return {label["name"] for label in pull["labels"]}


def numbers(members: list[Member]) -> str:
    return ", ".join(f"#{m.number}" for m in members)


def comment(number: int, body: str) -> None:
    api(f"issues/{number}/comments", "POST", {"body": body})


def has_comment_marker(number: int, since: str, marker: str) -> bool:
    page = 1
    while True:
        comments = api(f"issues/{number}/comments", fields={"since": since, "per_page": "100", "page": str(page)})
        if any(comment["body"].endswith(marker) for comment in comments):
            return True
        if len(comments) < 100:
            return False
        page += 1


def add_label(number: int, name: str) -> None:
    api(f"issues/{number}/labels", "POST", {"labels[]": name})


def unlabel(pull: dict, *names: str) -> None:
    present = labels(pull)
    for name in dict.fromkeys(names):
        if name in present:
            api(f"issues/{pull['number']}/labels/{quote(name, safe='')}", "DELETE")


def eject(pull: dict, settings: Settings, why: str, *, marker: str = "") -> None:
    """Remove the pull request from the queue and say why, at most once per call of the train."""
    if pull["number"] in settings.passed_over:
        return
    settings.passed_over.add(pull["number"])
    if settings.targeted_input:
        unlabel(pull, SUSPECT, CLEARED, *settings.queue_labels)
    else:
        unlabel(pull, *settings.queue_labels, SUSPECT)
    suffix = f"\n\n{marker}" if marker else ""
    comment(pull["number"], f"The merge train removed this pull request from the queue: {why}\n\n"
                            f"Add the `{settings.label}` label again when that is resolved.{suffix}")
    print(f"#{pull['number']} removed from the queue: {why}")


def passed(sha: str, check: str) -> bool:
    """Whether the newest check run named check on sha succeeded. A skipped run (a draft
    push) is not a pass, though a ruleset accepts it."""
    runs = api(f"commits/{sha}/check-runs", fields={"check_name": check, "per_page": "100"})["check_runs"]
    newest = max(runs, key=lambda run: run["id"], default=None)
    return newest is not None and newest["status"] == "completed" and newest["conclusion"] == "success"


def queued(settings: Settings, default: str) -> dict[int, QueuedPull]:
    """Each open pull request with either queue label that this call has not ejected, lowest
    number first, and why it is not ready ('' when it is)."""
    pull_numbers = set()
    for label in dict.fromkeys(settings.queue_labels):
        issues = api("issues", fields={"labels": label, "state": "open", "per_page": "100"})
        pull_numbers.update(issue["number"] for issue in issues if "pull_request" in issue)
    pulls, heads = {}, {}
    for number in sorted(pull_numbers - settings.passed_over):
        pull = get_pull(number)
        if pull["state"] == "open" and not labels(pull).isdisjoint(settings.queue_labels):
            pulls[number] = pull
            if repo := pull["head"]["repo"]:
                heads.setdefault((repo["full_name"], pull["head"]["ref"]), []).append(number)

    @functools.cache
    def protected(branch: str) -> bool:
        return api(f"branches/{quote(branch, safe='')}")["protected"]

    found = {}
    for number, pull in pulls.items():
        base = pull["base"]["ref"]
        repo = pull["base"]["repo"]["full_name"]
        own_branch = (pull["head"]["repo"] or {}).get("full_name") == repo
        parent = None
        if base != default and own_branch and settings.stacked:
            parent = next((n for n in heads.get((repo, base), ()) if n != number), None)
            # A protected branch, such as a long-lived release branch, stays after its pull
            # request merges, and a fix based on it is meant for it, not the default branch.
            if parent is not None and protected(base):
                parent = None
        if pull["draft"]:
            why = "draft"
        elif base != default and parent is None:
            why = f"its base is {base}"
        elif not own_branch:
            # The train's run gets the workflow's token and secrets; a fork's own run does not.
            why = "its branch is in another repository"
        elif not passed(pull["head"]["sha"], settings.check):
            why = f"`{settings.check}` has not passed on its head"
        else:
            why = ""
        found[number] = QueuedPull(pull, why, parent)
    return found


def runs_of(settings: Settings, branch: str, tip: str) -> list[dict]:
    runs = api(f"actions/workflows/{quote(settings.workflow, safe='')}/runs",
               fields={"branch": branch, "event": "workflow_dispatch", "per_page": "20"})["workflow_runs"]
    return sorted((run for run in runs if run["head_sha"] == tip), key=lambda run: run["id"], reverse=True)


def run_of(settings: Settings, branch: str, tip: str) -> dict | None:
    return next(iter(runs_of(settings, branch, tip)), None)


def run_jobs(run_id: int, page: int = 1) -> dict:
    return api(f"actions/runs/{run_id}/jobs", fields={"filter": "latest", "per_page": "100", "page": str(page)})


def all_jobs(run_id: int, first_page: dict) -> Iterable[dict]:
    yield from first_page["jobs"]
    for page in range(2, (first_page["total_count"] + 99) // 100 + 1):
        yield from run_jobs(run_id, page)["jobs"]


def no_runner(settings: Settings, jobs: list[dict]) -> bool:
    """Whether the run failed only in jobs no runner picked up: the machines failed, and
    the run says nothing about the tree."""
    failed = [job for job in jobs if job["name"] != settings.check
              and job["conclusion"] not in ("success", "skipped", "neutral")]
    return bool(failed) and not any(job["runner_name"] for job in failed)


def dispatch(settings: Settings, branch: str, tip: str | None = None, *,
             pulls: Iterable[dict] | None = None, inputs: dict[str, str] | None = None,
             after_id: int = 0) -> dict | None:
    """Start the workflow on branch. With tip, wait for a run at that tip newer than
    after_id, so the next call can find it."""
    fields = {"ref": branch, **{f"inputs[{name}]": value for name, value in (inputs or {}).items()}}
    if settings.hosted_authors and settings.hosted_input:
        if pulls is None and tip is not None:
            pulls = (get_pull(member.number) for member in members(branch, tip))
        if pulls is not None:
            hosted = any(pull["user"]["login"] in settings.hosted_authors for pull in pulls)
            fields[f"inputs[{settings.hosted_input}]"] = "true" if hosted else "false"
    api(f"actions/workflows/{quote(settings.workflow, safe='')}/dispatches", "POST", fields)
    for _ in range(RUN_POLLS if tip else 0):
        run = run_of(settings, branch, tip)
        if run and run["id"] > after_id:
            return run
        time.sleep(RUN_POLL_SECONDS)
    return None


def members(branch: str, tip: str) -> list[Member]:
    """The train's members in merge order, read from its first-parent chain down to the
    commit it started from, which the branch name carries."""
    base = branch[len(PREFIX):]
    chain, sha = [], tip
    while sha != base:
        commit = get_commit(sha)
        number = MEMBER.match(commit["commit"]["message"])
        if len(commit["parents"]) != 2 or not number:
            raise GateError(f"{branch} is not {base} plus the train's merges: {sha} is not one of them; "
                            "delete the branch and the next call assembles a new train")
        parent = int(number[2]) if number[2] else None
        chain.append((int(number[1]), commit["parents"][1]["sha"], commit["commit"]["tree"]["sha"], parent))
        sha = commit["parents"][0]["sha"]
    aboard, before = [], tree(base)
    for number, head, merged_tree, parent in reversed(chain):
        aboard.append(Member(number, head, merged_tree, before, parent))
        before = merged_tree
    return aboard


def merge_into_train(branch: str, head: str, number: int, parent: int | None) -> dict | None:
    message = MERGE_MESSAGE.format(number=number)
    if parent is not None:
        message += f"\n\nStacked on #{parent}"
    return merge_into_branch(branch, head, message)


def merge_into_branch(branch: str, head: str, message: str) -> dict | None:
    return api("merges", "POST", {"base": branch, "head": head, "commit_message": message})


def merge_pull(member: Member, pull: dict) -> None:
    fields = {"merge_method": "merge", "sha": member.head}
    closes = dict.fromkeys(CLOSING.findall(pull.get("body") or ""))
    if closes:
        fields["commit_message"] = "\n".join(f"Closes #{number}" for number in closes)
    for attempt in range(1, MERGE_TRIES + 1):
        try:
            api(f"pulls/{member.number}/merge", "PUT", fields)
            return
        except ApiError as exc:
            if exc.status != 405 or attempt == MERGE_TRIES:
                raise
            time.sleep(RUN_POLL_SECONDS)


def set_landed_status(sha: str, run_url: str, members: list[Member]) -> None:
    api(f"statuses/{sha}", "POST", {
        "state": "success", "context": STATUS, "target_url": run_url,
        "description": f"The merge train's run passed on this tree ({numbers(members)}).",
    })
