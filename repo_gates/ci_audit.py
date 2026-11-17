"""`repo-gates ci-audit`: hold each CI job's median work time to a committed budget.

Reads the last N completed runs of one workflow with their jobs and steps, and splits
every job that concluded success or failure into wait (created to started: the queue),
setup (steps whose name matches SETUP_PATTERNS or [ci_budget] setup_patterns) and run
(the rest). The budget applies to setup + run, the job's own duration, at the median:
the runners share one host, so a single run's time varies 2-3x with load.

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
from urllib.parse import quote, urlencode

from . import config, github, guard, tomltable
from .gitio import GateError

# Matched case-insensitively at the start of a step name; the config may add more.
SETUP_PATTERNS = (
    "Set up job", "Checkout", "Check out", "Toolchain", "Set up", "Install", "Initialize containers",
    "Run actions/checkout", "Run actions/setup", "Run astral-sh/setup-uv", "Restore", "Run npm ci",
    "Run uv sync", "Isolate", "Post ", "Complete job", "Stop containers", "Wait for Postgres",
    "Relax durability", "Export integration",
)
HEADROOM = 1.25  # --update sets a budget to ceil(median work x HEADROOM)
THREADS = 6
COLUMNS = ("n", "wait p50", "wait p95", "setup p50", "setup p95", "run p50", "run p95", "work p50", "budget")


@dataclass
class Samples:
    wait: list[float] = field(default_factory=list)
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


def fetch(workflow: str, count: int, event: str | None) -> list[tuple[dict, list[dict]]]:
    """The last count completed runs of workflow, each with its jobs (every attempt).
    One call per run plus the paged run list: the API's hourly limit is shared."""
    base = f"repos/{{owner}}/{{repo}}/actions/workflows/{quote(workflow, safe='')}/runs"
    runs, seen, page = [], set(), 1
    while len(runs) < count:
        query = {"status": "completed", "per_page": min(count, 100), "page": page}
        if event:
            query["event"] = event
        batch = json.loads(github.gh("api", f"{base}?{urlencode(query)}")).get("workflow_runs") or []
        if not batch:
            break
        # A run that completes while paging shifts the pages, so one may come twice.
        runs += [r for r in batch if r["id"] not in seen and not seen.add(r["id"])]
        page += 1
    runs = runs[:count]

    def jobs(run: dict) -> list[dict]:
        out = github.gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run['id']}/jobs?filter=all&per_page=100")
        return json.loads(out)["jobs"]

    with ThreadPoolExecutor(THREADS) as pool:
        return list(zip(runs, pool.map(jobs, runs)))


def measure(runs: list[tuple[dict, list[dict]]], patterns: tuple[str, ...]) -> dict[str, Samples]:
    setup = re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)
    jobs: dict[str, Samples] = {}
    seen = set()
    for _, run_jobs in runs:
        for job in run_jobs:
            key = (job["name"], job.get("started_at"), job.get("runner_name"))
            if job["conclusion"] not in ("success", "failure") or not job.get("started_at") \
                    or not job.get("completed_at") or key in seen:
                continue
            seen.add(key)
            s = jobs.setdefault(job["name"], Samples())
            in_setup = 0.0
            for step in job.get("steps") or []:
                if step.get("conclusion") == "skipped" or not step.get("started_at") or not step.get("completed_at"):
                    continue
                seconds = _seconds(step["started_at"], step["completed_at"])
                s.steps.setdefault(step["name"], []).append(seconds)
                if setup.match(step["name"]):
                    in_setup += seconds
            s.wait.append(max(0.0, _seconds(job["created_at"], job["started_at"])))
            s.setup.append(in_setup)
            s.run.append(_seconds(job["started_at"], job["completed_at"]) - in_setup)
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


def updated(jobs: dict[str, Samples], budgets: dict[str, int], min_runs: int) -> dict[str, int]:
    """New budgets: ceil(median x HEADROOM) for a job with enough runs, never above its
    current budget; a budget whose job no longer runs is dropped."""
    new = {name: n for name, n in budgets.items() if name in jobs}
    for name, s in jobs.items():
        if len(s.run) >= min_runs:
            proposed = math.ceil(s.work() * HEADROOM)
            new[name] = min(new.get(name, proposed), proposed)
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
           status: dict[str, str], failures: list[str], event: str | None) -> str:
    rows = []
    for name in sorted(status):
        s = jobs.get(name)
        cells = [len(s.run), statistics.median(s.wait), p95(s.wait), statistics.median(s.setup), p95(s.setup),
                 statistics.median(s.run), p95(s.run), s.work()] if s else [None] * 8
        rows.append([name, *(_num(c) for c in cells), _num(budgets.get(name)), status[name]])
    header = ["job", *COLUMNS, "status"]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    lines = [f"ci-audit {workflow}: {len(runs)} completed runs ({event or 'every event'}), seconds", ""]
    for r in [header, *rows]:
        cells = [r[0].ljust(widths[0]), *(c.rjust(w) for c, w in zip(r[1:-1], widths[1:-1])), r[-1]]
        lines.append("  ".join(cells).rstrip())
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
    runs = fetch(workflow, count, event)
    if not runs:
        raise GateError(f"no completed runs of {workflow}" + (f" on {event}" if event else ""))
    jobs = measure(runs, SETUP_PATTERNS + cfg.setup_patterns)
    budgets = cfg.jobs.get(workflow, {})
    if update:
        new = updated(jobs, budgets, cfg.min_runs)
        tomltable.write(path, source, ("ci_budget", "jobs", workflow), new)
        lowered = sum(1 for j, n in new.items() if j in budgets and n < budgets[j])
        removed = len(budgets.keys() - new.keys())
        print(f"{config.PATH}: {len(new):,} budgets for {workflow}; {lowered:,} lowered, {removed:,} removed, "
              f"{len(new.keys() - budgets.keys()):,} added.")
        if removed:
            print(f"The guard counts each removed budget as loosening: the pull request needs the "
                  f"`{guard.LABEL}` label; the repository's AGENTS.md says who applies it.")
        print()
        budgets = new
    command = f"repo-gates ci-audit --workflow {workflow} --runs {count}" + (f" --event {event}" if event else "")
    status, failures = judge(jobs, budgets, cfg.min_runs, command + " --update")
    text = report(workflow, runs, jobs, budgets, status, failures, event)
    print(text)
    if failures and issue_title:
        report_issue(issue_title, text)
    return 1 if failures else 0
