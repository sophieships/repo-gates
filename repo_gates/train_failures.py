"""Read failed merge train jobs and report matching tests on open issues."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from itertools import islice

from .github import ApiError, api
from .train_common import Member, comment, has_comment_marker, numbers, run_jobs

MAX_FAILED_JOBS = 10
MAX_TEST_IDS = 20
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


def failed_jobs(run_id: int, listing: dict) -> Iterator[dict]:
    for page in range(1, (listing["total_count"] + 99) // 100 + 1):
        if page > 1:
            try:
                listing = run_jobs(run_id, page)
            except ApiError as exc:
                print(f"Could not list jobs for run {run_id}: {str(exc).splitlines()[0]}")
                return
        yield from (job for job in listing["jobs"] if job["conclusion"] == "failure")


def report_failed_tests(repo: str, members: list[Member], run: dict, jobs: dict) -> None:
    test_ids: dict[str, None] = {}
    for job in islice(failed_jobs(run["id"], jobs), MAX_FAILED_JOBS):
        try:
            log = api(f"actions/jobs/{job['id']}/logs", raw=True)
        except ApiError as exc:
            print(f"Could not read logs for job {job['id']}: {str(exc).splitlines()[0]}")
            continue
        for test_id in failed_test_ids(log):
            test_ids[test_id] = None

    marker = f"<!-- repo-gates: train run {run['id']} -->"
    for number, matched_ids in failure_issues(repo, islice(test_ids, MAX_TEST_IDS)).items():
        ids = "\n".join(f"    {test_id}" for test_id in matched_ids)
        try:
            if not has_comment_marker(number, run["created_at"], marker):
                comment(number, f"The merge train's run with {numbers(members)} failed: {run['html_url']}\n\n"
                                 f"Failing tests named in this issue:\n\n{ids}\n\n{marker}")
        except ApiError as exc:
            print(f"Could not report the failure on issue #{number}: {str(exc).splitlines()[0]}")
