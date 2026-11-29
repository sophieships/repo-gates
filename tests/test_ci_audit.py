"""repo-gates ci-audit on four recorded vocal-analyzer pull-request runs.

The fixture holds the `changes` and `Rust core` jobs of runs 44017263785, 44016981744,
44012346174 and 44011951619. Worked out from its timestamps:

- changes: wait 2, 2, 2, 17 s; setup (Set up job, checkout, Post, Complete job) 3, 3, 2,
  3 s; run 5, 5, 4, 4 s; work (started to completed) 8, 8, 6, 7 s, median 7.5.
- Rust core ran once (skipped in the other three runs): wait 1 s, setup 7 s (Set up job
  2, checkout 2, setup-uv 1, setup-node 1, Post setup-node 1), work 147 s, run 140 s.
- Run 44012346174 is a second attempt: it lists both jobs twice, the copies with the
  same started_at and runner_name, so each counts once.
- Wall time of the three first-attempt runs: 11, 10 and 25 s.
"""

import json
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from tests.helpers import FakeGitHub, RepoCase

with open(os.path.join(os.path.dirname(__file__), "fixtures", "ci_audit_runs.json")) as f:
    FIXTURE = json.load(f)
RUNS = FIXTURE["runs"]
RUN_ENV = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "sophieships/app", "GITHUB_RUN_ID": "99"}

HEADER = "job        n  wait p50  wait p95  setup p50  setup p95  run p50  run p95  work p50  budget  status"


def rust_row(budget: str, status: str) -> str:
    return ("Rust core  1" + " " * 9 + "1" + " " * 9 + "1" + " " * 10 + "7" + " " * 10 + "7" + " " * 6 + "140"
            + " " * 6 + "140" + " " * 7 + "147" + " " * (8 - len(budget)) + budget + "  " + status)


def changes_row(budget: str, status: str) -> str:
    return ("changes    4" + " " * 9 + "2" + " " * 8 + "17" + " " * 10 + "3" + " " * 10 + "3" + " " * 6 + "4.5"
            + " " * 8 + "5" + " " * 7 + "7.5" + " " * (8 - len(budget)) + budget + "  " + status)


class FakeActions(FakeGitHub):
    """Serves the recorded runs page by page, their jobs, and the issue commands."""

    def __init__(self, pages=None, open_issues=()):
        super().__init__()
        self.pages = pages if pages is not None else [RUNS]
        self.open_issues = list(open_issues)

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "api":
            url = urlsplit(args[1])
            if url.path.endswith("/runs"):
                page = int(parse_qs(url.query)["page"][0])
                return json.dumps({"workflow_runs": self.pages[page - 1] if page <= len(self.pages) else []})
            return json.dumps({"jobs": FIXTURE["jobs"][url.path.split("/")[-2]]})
        if args[:2] == ("issue", "list"):
            return json.dumps(self.open_issues)
        if args[:2] == ("issue", "create"):
            return "https://github.com/sophieships/app/issues/31\n"
        return ""

    def job_calls(self):
        return [c for c in self.calls if c[0] == "api" and "/jobs?" in c[1]]

    def issue_calls(self):
        return [c for c in self.calls if c[0] == "issue"]


class CiAudit(RepoCase):
    def setUp(self):
        super().setUp()
        # On GitHub Actions these are set for real and would add a run link to every issue body;
        # the tests that want one patch RUN_ENV in.
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for name in RUN_ENV:
            os.environ.pop(name, None)

    def audit(self, config: str, *extra: str, github: FakeActions | None = None):
        self.write(".repo-gates.toml", config)
        return self.cli("ci-audit", "--workflow", "ci.yml", *extra, github=github or FakeActions())

    def config_text(self) -> str:
        with open(os.path.join(self.repo, ".repo-gates.toml")) as f:
            return f.read()

    def test_the_report_gives_each_jobs_medians_and_fails_a_job_without_a_budget(self):
        result = self.audit("[ci_budget]\nmin_runs = 2\n", "--runs", "60", "--event", "pull_request")

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines(), [
            "ci-audit ci.yml: 4 completed runs (pull_request), seconds",
            "",
            HEADER,
            rust_row("-", "not enough runs"),
            changes_row("-", "no budget"),
            "",
            "Whole-run wall time, first-attempt runs with a measured job:",
            "  pull_request: n 3, p50 11 s, p95 25 s",
            "",
            "Failed:",
            "  changes: no budget (4 runs, median 7.5 s)",
            "  Every job needs a budget: run `repo-gates ci-audit --workflow ci.yml --runs 60 --event pull_request "
            "--update` and commit .repo-gates.toml.",
        ])

    def test_a_job_over_its_budget_fails_with_its_three_slowest_steps(self):
        config = '[ci_budget]\nmin_runs = 1\n\n[ci_budget.jobs."ci.yml"]\n"changes" = 10\n"Rust core" = 140\n'

        result = self.audit(config)

        self.assertEqual(result.code, 1)
        self.assertIn(rust_row("140", "over budget"), result.out.splitlines())
        self.assertIn(changes_row("10", "ok"), result.out.splitlines())
        self.assertIn("  Rust core: median 147 s, budget 140 s. Slowest steps by median: "
                      "Build the wheel and the WebAssembly module, then compare them with the Python reference 90 s; "
                      "Check formatting, run Clippy and the Rust tests 44 s; Run actions/checkout@v6 2 s\n", result.out)
        self.assertNotIn("changes:", result.out)

    def test_jobs_with_fewer_than_min_runs_pass_with_or_without_a_budget(self):
        for config in ("", '[ci_budget.jobs."ci.yml"]\n"changes" = 5\n"Rust core" = 100\n'):
            with self.subTest(config=config):
                result = self.audit(config)

                self.assertEqual(result.code, 0)
                self.assertEqual([line.rsplit("  ", 1)[-1] for line in result.out.splitlines()[3:5]],
                                 ["not enough runs", "not enough runs"])
                self.assertNotIn("Failed:", result.out)

    def test_a_budgeted_job_that_no_longer_runs_is_reported_and_passes(self):
        config = '[ci_budget]\nmin_runs = 2\n\n[ci_budget.jobs."ci.yml"]\n"changes" = 20\n"Old job" = 30\n'

        result = self.audit(config)

        self.assertEqual(result.code, 0)
        self.assertIn("Old job" + " " * 4 + "-" * 1 + " " * 9 + "-" + " " * 9 + "-" + " " * 10 + "-" + " " * 10 + "-"
                      + " " * 8 + "-" + " " * 8 + "-" + " " * 9 + "-" + " " * 6 + "30  no longer runs",
                      result.out.splitlines())
        self.assertIn(changes_row("20", "ok"), result.out.splitlines())
        self.assertIn("Whole-run wall time, first-attempt runs with a budgeted job:\n"
                      "  pull_request: n 3, p50 11 s, p95 25 s\n", result.out)

    def test_update_lowers_a_budget_never_raises_one_and_drops_a_job_that_no_longer_runs(self):
        config = ('version = "' + "a" * 40 + '"\n\n[ci_budget]\nmin_runs = 1\n\n[ci_budget.jobs."ci.yml"]\n'
                  '"changes" = 20  # detection job\n"Old job" = 30\n"Rust core" = 150\n\n[size]\nnotice_only = false\n')

        first = self.audit(config, "--update")

        # changes: ceil(7.5 x 1.25) = 10 < 20. Rust core: ceil(147 x 1.25) = 184 > 150, so it stays.
        expected = ('version = "' + "a" * 40 + '"\n\n[ci_budget]\nmin_runs = 1\n\n[ci_budget.jobs."ci.yml"]\n'
                    '"Rust core" = 150\n"changes" = 10  # detection job\n\n[size]\nnotice_only = false\n')
        self.assertEqual(first.code, 0)
        self.assertEqual(self.config_text(), expected)
        self.assertTrue(first.out.startswith(".repo-gates.toml: 2 budgets for ci.yml; 1 lowered, 1 removed, 0 added.\n"
                                             "The guard counts each removed budget as loosening"))
        self.assertIn(rust_row("150", "ok"), first.out.splitlines())

        second = self.cli("ci-audit", "--workflow", "ci.yml", "--update", github=FakeActions())

        self.assertTrue(second.out.startswith(".repo-gates.toml: 2 budgets for ci.yml; 0 lowered, 0 removed, 0 added.\n\n"))
        self.assertEqual(self.config_text(), expected)

    def test_update_gives_every_job_with_enough_runs_a_budget(self):
        result = self.audit("[ci_budget]\nmin_runs = 1\n", "--update")

        self.assertEqual(result.code, 0)
        self.assertEqual(self.config_text(), '[ci_budget]\nmin_runs = 1\n\n'
                                             '[ci_budget.jobs."ci.yml"]\n"Rust core" = 184\n"changes" = 10\n')
        self.assertIn("2 budgets for ci.yml; 0 lowered, 0 removed, 2 added.", result.out)

    def test_a_job_record_repeated_across_attempts_or_pages_counts_once(self):
        # The second page repeats the third run, as when a run completes while paging.
        github = FakeActions(pages=[RUNS[:3], RUNS[2:]])

        result = self.audit("[ci_budget]\nmin_runs = 2\n", github=github)

        self.assertIn(rust_row("-", "not enough runs"), result.out.splitlines())
        self.assertIn(changes_row("-", "no budget"), result.out.splitlines())
        self.assertEqual(sorted(c[1].split("/")[-2] for c in github.job_calls()), sorted(str(r["id"]) for r in RUNS))

    def test_runs_limits_the_runs_read_and_event_filters_the_list(self):
        github = FakeActions()

        result = self.audit("", "--runs", "2", "--event", "pull_request", github=github)

        self.assertIn("ci-audit ci.yml: 2 completed runs (pull_request), seconds", result.out)
        self.assertEqual(len(github.job_calls()), 2)
        query = parse_qs(urlsplit(github.calls[0][1]).query)
        self.assertEqual((query["event"], query["status"]), (["pull_request"], ["completed"]))
        self.assertTrue(github.calls[0][1].startswith("repos/{owner}/{repo}/actions/workflows/ci.yml/runs?"))

    def test_a_failed_audit_opens_an_issue_when_none_with_the_title_is_open(self):
        github = FakeActions(open_issues=[{"number": 7, "title": "CI over budget (October)"}])

        with mock.patch.dict(os.environ, RUN_ENV):
            result = self.audit("[ci_budget]\nmin_runs = 2\n", "--report-issue", "CI over budget", github=github)

        self.assertEqual(result.code, 1)
        (listing, create) = github.issue_calls()
        self.assertEqual(create[:5], ("issue", "create", "--title", "CI over budget", "--body"))
        body = create[5]
        self.assertTrue(body.startswith("```\nci-audit ci.yml: 4 completed runs (every event), seconds\n"))
        self.assertIn(changes_row("-", "no budget"), body.splitlines())
        self.assertTrue(body.endswith("\n```\n\nRun: https://github.com/sophieships/app/actions/runs/99"))
        self.assertTrue(result.out.endswith("Opened https://github.com/sophieships/app/issues/31\n"))

    def test_a_failed_audit_comments_on_the_open_issue_with_the_title(self):
        github = FakeActions(open_issues=[{"number": 7, "title": "CI over budget (October)"},
                                          {"number": 12, "title": "CI over budget"}])

        with mock.patch.dict(os.environ, RUN_ENV):
            result = self.audit("[ci_budget]\nmin_runs = 2\n", "--report-issue", "CI over budget", github=github)

        self.assertEqual(result.code, 1)
        (listing, comment) = github.issue_calls()
        self.assertEqual(comment[:4], ("issue", "comment", "12", "--body"))
        self.assertIn("Run: https://github.com/sophieships/app/actions/runs/99", comment[4])
        self.assertTrue(result.out.endswith("Commented on issue #12.\n"))

    def test_backticks_in_a_job_name_stay_inside_the_issues_code_block(self):
        github = FakeActions()
        for jobs in list(FIXTURE["jobs"].values()):
            for job in jobs:
                if job["name"] == "changes":
                    self.addCleanup(job.__setitem__, "name", "changes")
                    job["name"] = "changes ``` @someone"

        self.audit("[ci_budget]\nmin_runs = 2\n", "--report-issue", "CI over budget", github=github)

        (_, create) = github.issue_calls()
        body = create[5]
        self.assertTrue(body.startswith("````\nci-audit ci.yml"))
        self.assertIn("changes ``` @someone", body)
        self.assertTrue(body.endswith("\n````"))

    def test_a_passing_audit_or_a_usage_error_files_nothing(self):
        github = FakeActions()
        passed = self.audit("", "--report-issue", "CI over budget", github=github)
        broken = self.audit("[ci_budget]\nmin_runs = 0\n", "--report-issue", "CI over budget", github=github)

        self.assertEqual(passed.code, 0)
        self.assertEqual(broken.code, 2)
        self.assertIn("min_runs must be a positive integer", broken.err)
        self.assertEqual(github.issue_calls(), [])

    def test_a_workflow_without_completed_runs_is_an_error(self):
        result = self.audit("", github=FakeActions(pages=[]))

        self.assertEqual(result.code, 2)
        self.assertIn("no completed runs of ci.yml", result.err)


if __name__ == "__main__":
    unittest.main()
