"""`repo-gates train`: land queued pull requests in batches behind one full CI run.

A pull request's own check runs a selection of the tests; the whole suite then runs
once for a batch, on the exact tree that lands, before the default branch moves. One
call advances the train as far as it can and exits. A workflow calls it when a pull
request gets either queue label and when a CI run completes, so no runner waits for a run.
GitHub starts no workflow for the completion of a run the workflow's token dispatched,
so the train's run calls the train itself as its last job, and that call uses --wait
to see the run complete.

Everything it needs is read from GitHub on each call, so a call that crashed at any
step is finished by the next one:

- No branch `train/<sha>`: assemble. Take the open, non-draft pull requests from the
  repository's own branches into the default branch that carry either queue label and
  whose check passed on their head. Ready suspects ride alone. Otherwise priority pull
  requests come first, with both groups in number order, up to --max-batch. Create
  `train/<default branch sha>` and merge each head into it with the Merges API.
  Dispatch the workflow on the branch (workflow_dispatch) and exit.
- The branch exists and its run is queued or in progress: exit.
- The run succeeded: merge each member pull request, in the train's order. Before each
  merge the default branch's tree must equal the train's tree before that member, and
  after it the train's tree with that member, so what lands is what the run tested.
  Remove both queue labels from each landed pull request. The default branch's new
  head gets a `merge train` commit status that links the run.
- The run did not succeed but its check passed on the train's tip (a job after the
  check failed, such as the one that calls the train again): land as above.
- The run failed: a train of one loses its queue labels and gets a comment. A larger train
  gets `queue-suspect` on every member, and suspects then ride one per train, so the
  pull request that fails alone is the one removed. The train also comments on open
  issues that name the failing tests.
- The run was cancelled or failed only in jobs no runner picked up, the default branch
  moved, or a member changed: delete the branch and assemble again.

Merges made with the workflow's token start no push run, so the default branch gets no
second run of a tree that already passed. A merge that leaves it on a tree no run
tested (a later member was refused) dispatches the workflow on the default branch.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import islice
from urllib.parse import quote

from .github import ApiError, api
from .gitio import GateError

PREFIX = "train/"
SUSPECT = "queue-suspect"
DEFAULT_PRIORITY_LABEL = "queue-priority"
STATUS = "merge train"  # commit status on the default branch's head after a landing
MERGE_MESSAGE = "Merge pull request #{number} into the merge train"
MEMBER = re.compile(r"^Merge pull request #(\d+) into the merge train")
RUN_POLLS = 12  # a dispatched run is listed within seconds; wait up to a minute for it
RUN_POLL_SECONDS = 5
MERGE_TRIES = 6  # GitHub answers 405 while it recomputes mergeability after the merge before
MAX_FAILED_JOBS = 10
MAX_TEST_IDS = 20
MAX_ISSUE_SEARCHES = 20
LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\s+")
LOG_COLOR = re.compile(r"\x1b\[[0-9;]*m")
PYTEST_FAILURE = re.compile(r"FAILED\s+([^\s\[]+(?:\[.*?\])?)(?:\s+-\s+.*)?$")
VITEST_FAILURE = re.compile(r"FAIL\s+(?:\S+\s+)??(\S+)\s+>\s+")  # skips a project label: FAIL  dom  src/a.test.ts > ...
PLAYWRIGHT_FAILURE = re.compile(r"✘\s+(?:\d+\s+)?(?:\[[^\]]+\]\s+›\s+)?(.+?):\d+(?=[:\s]|$)")


@dataclass(frozen=True)
class Settings:
    workflow: str
    check: str
    label: str
    priority_label: str = field(default=DEFAULT_PRIORITY_LABEL, kw_only=True)
    max_batch: int
    wait: int = 0  # seconds to wait for a train's run that is still in progress
    hosted_authors: tuple[str, ...] = ()
    hosted_input: str = ""

    @property
    def queue_labels(self) -> tuple[str, str]:
        return self.label, self.priority_label


@dataclass(frozen=True)
class Member:
    number: int
    head: str  # the pull request head the train merged
    tree: str  # the train's tree with this member
    tree_before: str  # the train's tree before this member


def _commit(ref: str) -> dict:
    return api(f"commits/{quote(ref, safe='')}")


def _tree(ref: str) -> str:
    return _commit(ref)["commit"]["tree"]["sha"]


def _labels(pull: dict) -> set[str]:
    return {label["name"] for label in pull["labels"]}


def _numbers(members: list[Member]) -> str:
    return ", ".join(f"#{m.number}" for m in members)


def _comment(number: int, body: str) -> None:
    api(f"issues/{number}/comments", "POST", {"body": body})


def _unlabel(pull: dict, *names: str) -> None:
    labels = _labels(pull)
    for name in dict.fromkeys(names):
        if name in labels:
            api(f"issues/{pull['number']}/labels/{quote(name, safe='')}", "DELETE")


def _eject(pull: dict, settings: Settings, why: str) -> None:
    _unlabel(pull, *settings.queue_labels, SUSPECT)
    _comment(pull["number"], f"The merge train removed this pull request from the queue: {why}\n\n"
                             f"Add the `{settings.label}` label again when that is resolved.")
    print(f"#{pull['number']} removed from the queue: {why}")


def _passed(sha: str, check: str) -> bool:
    """Whether the newest check run named check on sha succeeded. A skipped run (a draft
    push) is not a pass, though a ruleset accepts it."""
    runs = api(f"commits/{sha}/check-runs", fields={"check_name": check, "per_page": "100"})["check_runs"]
    newest = max(runs, key=lambda run: run["id"], default=None)
    return newest is not None and newest["status"] == "completed" and newest["conclusion"] == "success"


def _queued(settings: Settings, default: str) -> list[tuple[dict, str]]:
    """Each open pull request with either queue label, lowest number first, and why it is not
    ready ('' when it is)."""
    numbers = set()
    for label in dict.fromkeys(settings.queue_labels):
        issues = api("issues", fields={"labels": label, "state": "open", "per_page": "100"})
        numbers.update(issue["number"] for issue in issues if "pull_request" in issue)
    found = []
    for number in sorted(numbers):
        pull = api(f"pulls/{number}")
        if pull["state"] != "open":
            continue  # the issue listing still shows a pull request for seconds after it merges
        if pull["draft"]:
            why = "draft"
        elif pull["base"]["ref"] != default:
            why = f"its base is {pull['base']['ref']}"
        elif (pull["head"]["repo"] or {}).get("full_name") != pull["base"]["repo"]["full_name"]:
            # The train's run gets the workflow's token and secrets; a fork's own run does not.
            why = "its branch is in another repository"
        elif not _passed(pull["head"]["sha"], settings.check):
            why = f"`{settings.check}` has not passed on its head"
        else:
            why = ""
        found.append((pull, why))
    return found


def _run_of(settings: Settings, branch: str, tip: str) -> dict | None:
    runs = api(f"actions/workflows/{quote(settings.workflow, safe='')}/runs",
               fields={"branch": branch, "event": "workflow_dispatch", "per_page": "20"})["workflow_runs"]
    return max((run for run in runs if run["head_sha"] == tip), key=lambda run: run["id"], default=None)


def _run_jobs(run_id: int, page: int = 1) -> dict:
    return api(f"actions/runs/{run_id}/jobs", fields={"filter": "latest", "per_page": "100", "page": str(page)})


def _no_runner(settings: Settings, jobs: list[dict]) -> bool:
    """Whether the run failed only in jobs no runner picked up: the machines failed, and
    the run says nothing about the tree."""
    failed = [job for job in jobs if job["name"] != settings.check
              and job["conclusion"] not in ("success", "skipped", "neutral")]
    return bool(failed) and not any(job["runner_name"] for job in failed)


def _dispatch(settings: Settings, branch: str, tip: str | None = None, *,
              pulls: Iterable[dict] | None = None) -> None:
    """Start the workflow on branch. With tip, wait until the run is listed, so the next
    call finds it and does not start a second one."""
    fields = {"ref": branch}
    if settings.hosted_authors and settings.hosted_input:
        if pulls is None and tip is not None:
            pulls = (api(f"pulls/{member.number}") for member in _members(branch, tip))
        if pulls is not None:
            hosted = any(pull["user"]["login"] in settings.hosted_authors for pull in pulls)
            fields[f"inputs[{settings.hosted_input}]"] = "true" if hosted else "false"
    api(f"actions/workflows/{quote(settings.workflow, safe='')}/dispatches", "POST", fields)
    for _ in range(RUN_POLLS if tip else 0):
        if _run_of(settings, branch, tip):
            return
        time.sleep(RUN_POLL_SECONDS)


def _members(branch: str, tip: str) -> list[Member]:
    """The train's members in merge order, read from its first-parent chain down to the
    commit it started from, which the branch name carries."""
    base = branch[len(PREFIX):]
    chain, sha = [], tip
    while sha != base:
        commit = _commit(sha)
        number = MEMBER.match(commit["commit"]["message"])
        if len(commit["parents"]) != 2 or not number:
            raise GateError(f"{branch} is not {base} plus the train's merges: {sha} is not one of them; "
                            "delete the branch and the next call assembles a new train")
        chain.append((int(number.group(1)), commit["parents"][1]["sha"], commit["commit"]["tree"]["sha"]))
        sha = commit["parents"][0]["sha"]
    members, before = [], _tree(base)
    for number, head, tree in reversed(chain):
        members.append(Member(number, head, tree, before))
        before = tree
    return members


def _merge(member: Member) -> None:
    for attempt in range(1, MERGE_TRIES + 1):
        try:
            api(f"pulls/{member.number}/merge", "PUT", {"merge_method": "merge", "sha": member.head})
            return
        except ApiError as exc:
            if exc.status != 405 or attempt == MERGE_TRIES:
                raise
            time.sleep(RUN_POLL_SECONDS)


def _assemble(settings: Settings, default: str) -> bool:
    """Build and dispatch the next train. Returns whether to look again: true when
    nothing was dispatched but the queue changed."""
    queued = _queued(settings, default)
    for pull, why in queued:
        if why:
            print(f"#{pull['number']} waits: {why}")
    ready = [pull for pull, why in queued if not why]
    suspects = [pull for pull in ready if SUSPECT in _labels(pull)]
    ready.sort(key=lambda pull: settings.priority_label not in _labels(pull))
    batch = suspects[:1] or ready[:settings.max_batch]
    if not batch:
        print("No queued pull request is ready; nothing to assemble.")
        return False
    base = api(f"git/ref/heads/{quote(default, safe='/')}")["object"]["sha"]
    branch = PREFIX + base
    api("git/refs", "POST", {"ref": f"refs/heads/{branch}", "sha": base})
    tip, aboard = base, []
    for pull in batch:
        number = pull["number"]
        try:
            merge = api("merges", "POST", {"base": branch, "head": pull["head"]["sha"],
                                           "commit_message": MERGE_MESSAGE.format(number=number)})
        except ApiError as exc:
            if exc.status == 409 and aboard:
                ahead = ", ".join(f"#{p['number']}" for p in aboard)
                print(f"#{number} conflicts with {ahead} ahead of it; it waits for the next train.")
            elif exc.status == 409:
                _eject(pull, settings, f"it conflicts with `{default}`.")
            else:
                _eject(pull, settings, f"GitHub refused to merge it into the train: {exc}")
            continue
        if merge is None:
            _eject(pull, settings, f"`{default}` already contains its head.")
            continue
        tip = merge["sha"]
        aboard.append(pull)
    if not aboard:
        api(f"git/refs/heads/{branch}", "DELETE")
        return True
    _dispatch(settings, branch, tip, pulls=aboard)
    numbers = ", ".join(f"#{p['number']}" for p in aboard)
    print(f"Train {branch}: {numbers}; dispatched {settings.workflow} on it.")
    return False


def _land(settings: Settings, default: str, members: list[Member], run: dict) -> None:
    pulls = [(m, api(f"pulls/{m.number}")) for m in members]
    landed = [(m, pull) for m, pull in pulls if pull["merged"]]
    waiting = [(m, pull) for m, pull in pulls if not pull["merged"]]

    for _, pull in landed:
        _unlabel(pull, *settings.queue_labels)

    def stop(why: str) -> None:
        print(f"{why} {_numbers([m for m, _ in waiting]) or 'No member'} stays queued for the next train.")
        if landed:
            _dispatch(settings, default, pulls=(pull for _, pull in landed))
            print(f"{_numbers([m for m, _ in landed])} landed without the rest of the train, a tree no run tested; "
                  f"dispatched {settings.workflow} on {default}.")

    for member, pull in waiting:
        if (pull["state"] != "open" or pull["head"]["sha"] != member.head
                or _labels(pull).isdisjoint(settings.queue_labels)):
            return stop(f"#{member.number} changed while the train ran.")
    while waiting:
        member, pull = waiting[0]
        if _tree(default) != member.tree_before:
            return stop(f"`{default}` moved while the train ran.")
        try:
            _merge(member)
        except ApiError as exc:
            waiting.pop(0)
            _eject(pull, settings, f"the train's run passed ({run['html_url']}) but GitHub refused the merge: {exc}")
            return stop(f"#{member.number} could not be merged.")
        landed.append(waiting.pop(0))
        _unlabel(pull, *settings.queue_labels)
        if _tree(default) != member.tree:
            return stop(f"Merging #{member.number} gave `{default}` a tree the train did not test.")
    head = _commit(default)
    if head["commit"]["tree"]["sha"] == members[-1].tree:
        api(f"statuses/{head['sha']}", "POST", {
            "state": "success", "context": STATUS, "target_url": run["html_url"],
            "description": f"The merge train's run passed on this tree ({_numbers(members)}).",
        })
    print(f"Landed {_numbers(members)} on {default}: the tree run {run['html_url']} tested.")


def _failed_test_ids(log: str) -> Iterator[str]:
    for line in log.splitlines():
        line = LOG_TIMESTAMP.sub("", LOG_COLOR.sub("", line).strip()).strip()
        for pattern in (PYTEST_FAILURE, VITEST_FAILURE, PLAYWRIGHT_FAILURE):
            if match := pattern.match(line):
                yield match[1]
                break


def _failure_issues(repo: str, test_ids: Iterable[str]) -> dict[int, list[str]]:
    matches: dict[int, list[str]] = {}
    searched: dict[str, set[int] | None] = {}
    remaining = MAX_ISSUE_SEARCHES
    for test_id in test_ids:
        file, sep, test = test_id.partition("::")
        terms = (file + sep + test.split("[", 1)[0], file) if sep else (file,)
        for term in terms:
            if term not in searched:
                if not remaining:
                    break
                issues: set[int] = set()
                searched[term] = issues
                quoted = term.replace("\\", "\\\\").replace('"', '\\"')
                query = f'repo:{repo} is:issue is:open in:title,body "{quoted}"'
                page = 1
                while remaining:
                    remaining -= 1
                    try:
                        result = api("search/issues", fields={"q": query, "per_page": "100", "page": str(page)},
                                     repository=False)
                    except ApiError as exc:
                        print(f"Could not search for {term}: {str(exc).splitlines()[0]}")
                        if not issues:
                            searched[term] = None
                        break
                    issues.update(issue["number"] for issue in result["items"])
                    if len(result["items"]) < 100 or page * 100 >= min(result["total_count"], 1000):
                        break
                    page += 1
            issues = searched[term]
            if issues is None:
                break
            if issues:
                for number in sorted(issues):
                    matches.setdefault(number, []).append(test_id)
                break
    return matches


def _already_reported(number: int, run: dict, marker: str) -> bool:
    page = 1
    while True:
        comments = api(f"issues/{number}/comments", fields={"since": run["created_at"], "per_page": "100",
                                                            "page": str(page)})
        if any(comment["body"].endswith(marker) for comment in comments):
            return True
        if len(comments) < 100:
            return False
        page += 1


def _failed_jobs(run_id: int, listing: dict) -> Iterator[dict]:
    for page in range(1, (listing["total_count"] + 99) // 100 + 1):
        if page > 1:
            try:
                listing = _run_jobs(run_id, page)
            except ApiError as exc:
                print(f"Could not list jobs for run {run_id}: {str(exc).splitlines()[0]}")
                return
        yield from (job for job in listing["jobs"] if job["conclusion"] == "failure")


def _report_failed_tests(repo: str, members: list[Member], run: dict, jobs: dict) -> None:
    test_ids: dict[str, None] = {}
    for job in islice(_failed_jobs(run["id"], jobs), MAX_FAILED_JOBS):
        try:
            log = api(f"actions/jobs/{job['id']}/logs", raw=True)
        except ApiError as exc:
            print(f"Could not read logs for job {job['id']}: {str(exc).splitlines()[0]}")
            continue
        for test_id in _failed_test_ids(log):
            test_ids[test_id] = None
            if len(test_ids) == MAX_TEST_IDS:
                break
        if len(test_ids) == MAX_TEST_IDS:
            break

    marker = f"<!-- repo-gates: train run {run['id']} -->"
    for number, matched_ids in _failure_issues(repo, test_ids).items():
        ids = "\n".join(f"    {test_id}" for test_id in matched_ids)
        try:
            if not _already_reported(number, run, marker):
                _comment(number, f"The merge train's run with {_numbers(members)} failed: {run['html_url']}\n\n"
                                 f"Failing tests named in this issue:\n\n{ids}\n\n{marker}")
        except ApiError as exc:
            print(f"Could not report the failure on issue #{number}: {str(exc).splitlines()[0]}")


def _red(settings: Settings, members: list[Member], run: dict, jobs: dict) -> None:
    pulls = [api(f"pulls/{m.number}") for m in members]
    if len(members) == 1:
        _eject(pulls[0], settings, f"the full run failed with this pull request alone on the train: {run['html_url']}")
    else:
        for pull in pulls:
            if SUSPECT not in _labels(pull):
                api(f"issues/{pull['number']}/labels", "POST", {"labels[]": SUSPECT})
            _comment(pull["number"], f"The merge train's run with {_numbers(members)} failed: {run['html_url']}\n\n"
                                     "Each of them now rides a train alone; the one that fails alone is removed "
                                     "from the queue.")
        print(f"Run {run['html_url']} failed with {_numbers(members)}; each is retested alone.")
    _report_failed_tests(pulls[0]["base"]["repo"]["full_name"], members, run, jobs)


def _settle(settings: Settings, default: str, branch: str, tip: str) -> bool:
    """Act on the train's run. Returns whether the train is finished and deleted."""
    if tip != branch[len(PREFIX):]:
        run = _run_of(settings, branch, tip)
        if run is None:
            _dispatch(settings, branch, tip)
            print(f"Train {branch} had no run; dispatched {settings.workflow} on it.")
            return False
        waited = 0
        while run["status"] != "completed" and waited < settings.wait:
            time.sleep(RUN_POLL_SECONDS)
            waited += RUN_POLL_SECONDS
            run = _run_of(settings, branch, tip) or run
        if run["status"] != "completed":
            print(f"Train {branch}: run {run['html_url']} is {run['status']}.")
            return False
        members = _members(branch, tip)
        if run["conclusion"] == "success":
            _land(settings, default, members, run)
        elif _passed(tip, settings.check):
            print(f"Run {run['html_url']} is {run['conclusion']}, but `{settings.check}` passed on the train's tip.")
            _land(settings, default, members, run)
        elif run["conclusion"] in ("cancelled", "skipped"):
            print(f"Run {run['html_url']} was {run['conclusion']}; {_numbers(members)} stays queued.")
        else:
            jobs = _run_jobs(run["id"])
            if _no_runner(settings, jobs["jobs"]):
                print(f"No runner picked up the failed jobs of {run['html_url']}; {_numbers(members)} stays queued.")
            else:
                _red(settings, members, run, jobs)
    api(f"git/refs/heads/{branch}", "DELETE")
    return True


def _describe(settings: Settings, default: str, trains: list[dict]) -> None:
    for ref in trains:
        branch, tip = ref["ref"][len("refs/heads/"):], ref["object"]["sha"]
        run = _run_of(settings, branch, tip)
        state = "no run" if run is None else f"run {run['html_url']} {run['conclusion'] or run['status']}"
        print(f"Train {branch}: {_numbers(_members(branch, tip)) or 'no member'}; {state}.")
    for pull, why in _queued(settings, default):
        print(f"#{pull['number']} queued: {why or 'ready'}")


def run(settings: Settings, dry_run: bool) -> int:
    default = api("")["default_branch"]
    while True:
        trains = [ref for ref in api(f"git/matching-refs/heads/{PREFIX}")
                  if ref["ref"].startswith(f"refs/heads/{PREFIX}")]
        if dry_run:
            _describe(settings, default, trains)
            return 0
        if trains:
            again = _settle(settings, default, trains[0]["ref"][len("refs/heads/"):], trains[0]["object"]["sha"])
        else:
            again = _assemble(settings, default)
        if not again:
            return 0
