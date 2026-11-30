"""Read failed merge train jobs and report matching tests on open issues."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import islice

from .github import ApiError, api
from .train_common import Member, all_jobs, comment, has_comment_marker, numbers

MAX_FAILED_JOBS = 10
MAX_TEST_IDS = 20
MAX_TEST_FILES = 20
MAX_ISSUE_SEARCHES = 20
LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\s+")
LOG_COLOR = re.compile(r"\x1b\[[0-9;]*m")
PYTEST_FAILURE = re.compile(r"FAILED\s+([^\s\[]+(?:\[.*?\])?)(?:\s+-\s+.*)?$")
VITEST_FAILURE = re.compile(r"FAIL\s+(?:\S+\s+)??(\S+)\s+>\s+")  # skips a project label: FAIL  dom  src/a.test.ts > ...
PLAYWRIGHT_FAILURE = re.compile(r"✘\s+(?:\d+\s+)?(?:\[[^\]]+\]\s+›\s+)?(.+?):\d+(?=[:\s]|$)")


def failed_test_ids(log: str) -> Iterator[str]:
    for line in log.splitlines():
        line = LOG_TIMESTAMP.sub("", LOG_COLOR.sub("", line).strip()).strip()
        for pattern in (PYTEST_FAILURE, VITEST_FAILURE, PLAYWRIGHT_FAILURE):
            if match := pattern.match(line):
                yield match[1]
                break


def failure_issues(repo: str, test_ids: Iterable[str]) -> dict[int, list[str]]:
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


def outage(exc: ApiError) -> bool:
    """Whether GitHub failed on its side, so the same read may succeed on the next call."""
    return exc.status is not None and exc.status >= 500


def job_test_ids(job: dict, *, raise_outage: bool = False) -> tuple[str, ...] | None:
    try:
        log = api(f"actions/jobs/{job['id']}/logs", raw=True)
    except ApiError as exc:
        if raise_outage and outage(exc):
            raise
        print(f"Could not read logs for job {job['id']}: {str(exc).splitlines()[0]}")
        return None
    return tuple(failed_test_ids(log))


def test_file(test_id: str) -> str:
    return test_id.partition("::")[0]


@dataclass(frozen=True)
class Failures:
    ids: tuple[str, ...]
    files: tuple[str, ...] | None


def read_failures(run_id: int, listing: dict, check: str | None = None) -> Failures:
    ids: dict[str, None] = {}
    complete = True
    failed = (job for job in all_jobs(run_id, listing) if job["conclusion"] == "failure")
    try:
        for index, job in enumerate(islice(failed, MAX_FAILED_JOBS + (check is not None))):
            if index == MAX_FAILED_JOBS:
                complete = False
                break
            tests = job_test_ids(job, raise_outage=check is not None)
            if tests is None or (not tests and job["name"] != check):
                complete = False
            ids.update(dict.fromkeys(tests or ()))
    except ApiError as exc:
        # A search must not give up on a batch because GitHub failed once; the next call reads again.
        if check is not None and outage(exc):
            raise
        print(f"Could not list jobs for run {run_id}: {str(exc).splitlines()[0]}")
        complete = False
    files = tuple(sorted({test_file(test_id) for test_id in ids})) if check is not None else ()
    return Failures(tuple(ids), files if complete and 0 < len(files) <= MAX_TEST_FILES else None)


def report_failed_tests(repo: str, members: list[Member], run: dict, test_ids: Iterable[str]) -> None:
    marker = f"<!-- repo-gates: train run {run['id']} -->"
    for number, matched_ids in failure_issues(repo, islice(test_ids, MAX_TEST_IDS)).items():
        ids = "\n".join(f"    {test_id}" for test_id in matched_ids)
        try:
            if not has_comment_marker(number, run["created_at"], marker):
                comment(number, f"The merge train's run with {numbers(members)} failed: {run['html_url']}\n\n"
                                 f"Failing tests named in this issue:\n\n{ids}\n\n{marker}")
        except ApiError as exc:
            print(f"Could not report the failure on issue #{number}: {str(exc).splitlines()[0]}")
