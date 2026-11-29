"""`repo-gates ci-audit`: hold median job work time and workflow p95 slot wait to budgets.

Reads the last N completed runs of one workflow with their jobs and steps. The job budget
applies to median setup + run time for jobs that concluded success or failure on the
runner host. Slot wait is budgeted across those jobs together.

A job record repeated across attempts or pages is counted once, keyed on
(name, started_at, runner_name).
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote

from . import config, github, guard, tomltable
from .gitio import GateError

# Matched case-insensitively at the start of a step name; the config may add more.
SETUP_PATTERNS = (
    "Set up job", "Checkout", "Check out", "Toolchain", "Set up", "Install", "Initialize containers",
    "Run actions/checkout", "Run actions/setup", "Run astral-sh/setup-uv", "Restore", "Run npm ci",
    "Run uv sync", "Isolate", "Post ", "Complete job", "Stop containers", "Wait for Postgres",
    "Relax durability", "Export integration",
)
HEADROOM = 1.25
THREADS = 6
HOST_SLOT_WAIT = re.compile(r"Waited ([0-9]+) s for host slot '.+'\.")
COLUMNS = ("n", "wait p50", "wait p95", "slot wait p50", "setup p50", "setup p95", "run p50", "run p95",
           "work p50", "budget")


@dataclass
class Samples:
    wait: list[float] = field(default_factory=list)
    slot_wait: list[float] = field(default_factory=list)
    setup: list[float] = field(default_factory=list)
    run: list[float] = field(default_factory=list)
    steps: dict[str, list[float]] = field(default_factory=dict)

    def work(self) -> float:
        return statistics.median(s + r for s, r in zip(self.setup, self.run))


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _seconds(start: str, end: str) -> float:
    return (_ts(end) - _ts(start)).total_seconds()


def p95(values: list[float]) -> float:
    """Nearest rank: the smallest value at or above 95 % of the values."""
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:,g}"


def fetch(workflow: str, count: int, event: str | None,
          pool: ThreadPoolExecutor) -> tuple[list[tuple[dict, list[dict]]], set[int]]:
    base = f"actions/workflows/{quote(workflow, safe='')}/runs"
    runs, seen, page = [], set(), 1
    while len(runs) < count:
        query = {"status": "completed", "per_page": str(min(count, 100)), "page": str(page)}
        if event:
            query["event"] = event
        batch = github.api(base, fields=query).get("workflow_runs") or []
        if not batch:
            break
        # A run that completes while paging shifts the pages, so one may come twice.
        runs += [r for r in batch if r["id"] not in seen and not seen.add(r["id"])]
        page += 1
    runs = runs[:count]

    def details(run: dict) -> tuple[list[dict], set[int]]:
        fields = {"filter": "all", "per_page": "100"}
        jobs = github.api(f"actions/runs/{run['id']}/jobs", fields=fields)["jobs"]
        checks = github.api(f"check-suites/{run['check_suite_id']}/check-runs", fields=fields)["check_runs"]
        return jobs, {c["id"] for c in checks if c["output"]["annotations_count"] > 0}

    runs_with_jobs, annotated = [], set()
    for run, (jobs, check_ids) in zip(runs, pool.map(details, runs)):
        runs_with_jobs.append((run, jobs))
        annotated.update(check_ids)
    return runs_with_jobs, annotated


def select_jobs(runs: list[tuple[dict, list[dict]]]) -> tuple[list[dict], int]:
    counted, hosted = [], 0
    seen = set()
    for _, run_jobs in runs:
        for job in run_jobs:
            key = (job["name"], job.get("started_at"), job.get("runner_name"))
            if job["conclusion"] not in ("success", "failure") or not job.get("started_at") \
                    or not job.get("completed_at") or key in seen:
                continue
            seen.add(key)
            if job.get("runner_group_name") == "GitHub Actions":
                hosted += 1
            else:
                counted.append(job)
    return counted, hosted


def host_slot_wait(job_id: int) -> int:
    annotations = github.api(f"check-runs/{job_id}/annotations", fields={"per_page": "100"})
    seconds = 0
    for annotation in annotations:
        if annotation["title"] == "Host slot wait" and (match := HOST_SLOT_WAIT.fullmatch(annotation["message"])):
            seconds += int(match[1])
    return seconds


def measure(counted: list[dict], slot_waits: dict[int, int], patterns: tuple[str, ...]) -> dict[str, Samples]:
    setup = re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)
    jobs: dict[str, Samples] = {}
    for job in counted:
        s = jobs.setdefault(job["name"], Samples())
        in_setup = 0.0
        for step in job.get("steps") or []:
            if step.get("conclusion") == "skipped" or not step.get("started_at") or not step.get("completed_at"):
                continue
            seconds = _seconds(step["started_at"], step["completed_at"])
            s.steps.setdefault(step["name"], []).append(seconds)
            if setup.match(step["name"]):
                in_setup += seconds
        slot_wait = slot_waits.get(job["id"], 0)
        s.wait.append(max(0.0, _seconds(job["created_at"], job["started_at"])))
        s.slot_wait.append(slot_wait)
        s.setup.append(in_setup)
        s.run.append(max(0.0, _seconds(job["started_at"], job["completed_at"]) - in_setup - slot_wait))
    return jobs


def walls(runs: list[tuple[dict, list[dict]]], counted: set[str]) -> dict[str, list[float]]:
    """Whole-run wall seconds per event, for first-attempt runs that ran a counted job. A
    re-run lists the jobs it reused, which finished before the re-run started."""
    by_event: dict[str, list[float]] = {}
    for run, run_jobs in runs:
        live = [j for j in run_jobs if j["conclusion"] in ("success", "failure") and j.get("completed_at")]
        if run.get("run_attempt") == 1 and run.get("conclusion") in ("success", "failure") \
                and any(j["name"] in counted for j in live):
            end = max(live, key=lambda j: _ts(j["completed_at"]))["completed_at"]
            by_event.setdefault(run["event"], []).append(_seconds(run["run_started_at"], end))
    return by_event


def _tightened_budget(measured: float, current: int | None, *, minimum: int) -> int:
    proposed = max(minimum, math.ceil(measured * HEADROOM))
    return proposed if current is None else min(current, proposed)


def updated(jobs: dict[str, Samples], budgets: dict[str, int], min_runs: int) -> dict[str, int]:
    """Set budgets with headroom and a one-second minimum for jobs with enough runs.
    Keep any lower current budget and drop budgets for jobs that no longer run."""
    new = {name: n for name, n in budgets.items() if name in jobs}
    for name, s in jobs.items():
        if len(s.run) >= min_runs:
            new[name] = _tightened_budget(s.work(), budgets.get(name), minimum=1)
    return dict(sorted(new.items()))


def judge(jobs: dict[str, Samples], budgets: dict[str, int], min_runs: int,
          update_command: str) -> tuple[dict[str, str], list[str]]:
    """Return each job's status and the failure messages."""
    status, failures = {}, []
    for name, s in sorted(jobs.items()):
        budget, work = budgets.get(name), s.work()
        if len(s.run) < min_runs:
            status[name] = "not enough runs"
        elif budget is None:
            status[name] = "no budget"
            failures.append(f"{name}: no budget ({len(s.run)} runs, median {_num(work)} s)")
        elif work > budget:
            status[name] = "over budget"
            slowest = sorted(((statistics.median(v), step) for step, v in s.steps.items()),
                             key=lambda pair: (-pair[0], pair[1]))[:3]
            steps = "; ".join(f"{step} {_num(m)} s" for m, step in slowest)
            failures.append(f"{name}: median {_num(work)} s, budget {budget:,} s. Slowest steps by median: {steps}")
        else:
            status[name] = "ok"
    for name in sorted(budgets.keys() - jobs.keys()):
        status[name] = "no longer runs"
    if "no budget" in status.values():
        failures.append(f"Every job needs a budget: run `{update_command}` and commit {config.PATH}.")
    return status, failures


def report(workflow: str, runs: list, jobs: dict[str, Samples], budgets: dict[str, int],
           status: dict[str, str], failures: list[str], event: str | None, hosted: int,
           slot_summary: str) -> str:
    rows = []
    for name in sorted(status):
        s = jobs.get(name)
        cells = [len(s.run), statistics.median(s.wait), p95(s.wait), statistics.median(s.slot_wait),
                 statistics.median(s.setup), p95(s.setup), statistics.median(s.run), p95(s.run),
                 s.work()] if s else [None] * 9
        rows.append([name, *(_num(c) for c in cells), _num(budgets.get(name)), status[name]])
    header = ["job", *COLUMNS, "status"]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    lines = [f"ci-audit {workflow}: {len(runs)} completed runs ({event or 'every event'}), seconds", ""]
    for r in [header, *rows]:
        cells = [r[0].ljust(widths[0]), *(c.rjust(w) for c, w in zip(r[1:-1], widths[1:-1])), r[-1]]
        lines.append("  ".join(cells).rstrip())
    lines += ["", slot_summary, f"GitHub-hosted jobs excluded from budgets: {hosted:,}"]
    counted = set(budgets) or set(jobs)
    by_event = walls(runs, counted)
    lines += ["", "Whole-run wall time, first-attempt runs with a " + ("budgeted" if budgets else "measured") + " job:"]
    lines += [f"  {e}: n {len(v)}, p50 {_num(statistics.median(v))} s, p95 {_num(p95(v))} s"
              for e, v in sorted(by_event.items())] or ["  none"]
    if failures:
        lines += ["", "Failed:"] + [f"  {f}" for f in failures]
    return "\n".join(lines)


def report_issue(title: str, text: str) -> None:
    """Comment on the open issue titled title, or open one, with text in a code block."""
    # Job and step names come from workflow files; a fence longer than any run of
    # backticks in them keeps the whole report inside the block.
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    body = f"{fence}\n{text}\n{fence}"
    if all(os.environ.get(v) for v in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")):
        body += (f"\n\nRun: {os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
                 f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    found = json.loads(github.gh("issue", "list", "--state", "open", "--search", f'"{title}" in:title',
                                 "--json", "number,title", "--limit", "100"))
    numbers = sorted(i["number"] for i in found if i["title"] == title)
    if numbers:
        github.gh("issue", "comment", str(numbers[0]), "--body", body)
        print(f"Commented on issue #{numbers[0]}.")
    else:
        print(f"Opened {github.gh('issue', 'create', '--title', title, '--body', body).strip()}")


def run(workflow: str, count: int, event: str | None, update: bool, issue_title: str | None) -> int:
    if count < 1:
        raise GateError("--runs must be at least 1")
    path = config.worktree_path()
    source = tomltable.read(path)
    cfg = config.parse(source, config.PATH).ci_budget or config.CiBudget()
    with ThreadPoolExecutor(THREADS) as pool:
        runs, annotated = fetch(workflow, count, event, pool)
        if not runs:
            raise GateError(f"no completed runs of {workflow}" + (f" on {event}" if event else ""))
        counted, hosted = select_jobs(runs)
        wait_ids = sorted(annotated.intersection(job["id"] for job in counted))
        slot_waits = dict(zip(wait_ids, pool.map(host_slot_wait, wait_ids)))
    jobs = measure(counted, slot_waits, SETUP_PATTERNS + cfg.setup_patterns)
    slot_samples = [wait for s in jobs.values() for wait in s.slot_wait]
    slot_p95 = p95(slot_samples) if slot_samples else None
    slot_budget = cfg.slot_wait_p95.get(workflow)
    budgets = cfg.jobs.get(workflow, {})
    if update:
        new = updated(jobs, budgets, cfg.min_runs)
        tables = {("ci_budget", "jobs", workflow): new}
        if slot_p95 is not None:
            new_slot_budget = _tightened_budget(slot_p95, slot_budget, minimum=0)
            if new_slot_budget != slot_budget:
                slot_budget = new_slot_budget
                tables[("ci_budget", "slot_wait_p95")] = cfg.slot_wait_p95 | {workflow: slot_budget}
        tomltable.write(path, source, tables)
        lowered = sum(1 for j, n in new.items() if j in budgets and n < budgets[j])
        removed = len(budgets.keys() - new.keys())
        print(f"{config.PATH}: {len(new):,} job budgets for {workflow}; {lowered:,} lowered, {removed:,} removed, "
              f"{len(new.keys() - budgets.keys()):,} added.")
        if removed:
            print(f"The guard counts each removed budget as loosening: the pull request needs the "
                  f"`{guard.LABEL}` label; the repository's AGENTS.md says who applies it.")
        print()
        budgets = new
    command = f"repo-gates ci-audit --workflow {workflow} --runs {count}" + (f" --event {event}" if event else "")
    status, failures = judge(jobs, budgets, cfg.min_runs, command + " --update")
    waited = sum(wait > 0 for wait in slot_samples)
    slot_summary = f"Host slot wait: {waited:,} {'job' if waited == 1 else 'jobs'} waited"
    if slot_p95 is None:
        slot_summary += ", p50 -, p95 -"
    else:
        slot_summary += f", p50 {_num(statistics.median(slot_samples))} s, p95 {_num(slot_p95)} s"
    if slot_budget is not None:
        slot_summary += f" (budget {slot_budget:,} s)"
        if slot_p95 is not None and slot_p95 > slot_budget:
            failures.append(f"Host slot wait: p95 {_num(slot_p95)} s, budget {slot_budget:,} s")
    text = report(workflow, runs, jobs, budgets, status, failures, event, hosted, slot_summary)
    print(text)
    if failures and issue_title:
        report_issue(issue_title, text)
    return 1 if failures else 0
