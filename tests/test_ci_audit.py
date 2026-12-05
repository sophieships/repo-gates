"""repo-gates ci-audit on four pull-request runs from a downstream repository.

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
import tomllib
import unittest
from unittest import mock

from tests.helpers import FakeGitHub, RepoCase, git

with open(os.path.join(os.path.dirname(__file__), "fixtures", "ci_audit_runs.json")) as f:
    FIXTURE = json.load(f)
RUNS = FIXTURE["runs"]
HOSTED_CHANGES_JOBS = {
    run_id: [dict(job, runner_group_name="GitHub Actions") for job in jobs if job["name"] == "changes"]
    for run_id, jobs in FIXTURE["jobs"].items()
}
RUN_ENV = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": FakeGitHub.REPO, "GITHUB_RUN_ID": "99"}

HEADER = ("job        n  wait p50  wait p95  slot wait p50  setup p50  setup p95  run p50  run p95  work p50  "
          "budget  status")


def rust_row(budget: str, status: str) -> str:
    return ("Rust core  1" + " " * 9 + "1" + " " * 9 + "1" + " " * 14 + "0" + " " * 10 + "7" + " " * 10 + "7" + " " * 6 + "140"
            + " " * 6 + "140" + " " * 7 + "147" + " " * (8 - len(budget)) + budget + "  " + status)


def changes_row(budget: str, status: str) -> str:
    return ("changes    4" + " " * 9 + "2" + " " * 8 + "17" + " " * 14 + "0" + " " * 10 + "3" + " " * 10 + "3" + " " * 6 + "4.5"
            + " " * 8 + "5" + " " * 7 + "7.5" + " " * (8 - len(budget)) + budget + "  " + status)


class FakeActions(FakeGitHub):
    """Serves workflow runs, jobs, check runs, annotations, and the issue commands."""

    def __init__(self, pages=None, open_issues=(), jobs=None, check_counts=None, annotations=None):
        super().__init__()
        self.pages = pages if pages is not None else [RUNS]
        self.open_issues = list(open_issues)
        self.jobs = jobs if jobs is not None else FIXTURE["jobs"]
        self.check_counts = check_counts or {}
        self.annotations = annotations or {}

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "api":
            _, key, resource = args[3].rsplit("/", 2)
            if resource == "runs":
                fields = dict(field.split("=", 1) for field in args[5::2])
                page = int(fields["page"])
                return json.dumps({"workflow_runs": self.pages[page - 1] if page <= len(self.pages) else []})
            if resource == "jobs":
                return json.dumps({"jobs": self.jobs[key]})
            if resource == "check-runs":
                return json.dumps({"check_runs": [
                    {"id": job, "output": {"annotations_count": count}}
                    for job, count in self.check_counts.get(int(key), {}).items()
                ]})
            if resource == "annotations":
                return json.dumps(self.annotations[int(key)])
            raise AssertionError(f"Unexpected API call: {args}")
        if args[:2] == ("issue", "list"):
            return json.dumps(self.open_issues)
        if args[:2] == ("issue", "create"):
            return f"https://github.com/{self.REPO}/issues/31\n"
        return ""

    def api_ids(self, resource):
        return sorted(int(c[3].split("/")[-2]) for c in self.calls if c[0] == "api" and c[3].endswith(f"/{resource}"))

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
            "Host slot wait: 0 jobs waited, p50 0 s, p95 0 s",
            "GitHub-hosted jobs excluded from budgets: 0",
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
        self.assertIn("Old job    -         -         -              -          -          -        -        -"
                      "         -      30  no longer runs",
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
                    '"Rust core" = 150\n"changes" = 10  # detection job\n\n[size]\nnotice_only = false\n'
                    '\n[ci_budget.slot_wait_p95]\n"ci.yml" = 0\n')
        self.assertEqual(first.code, 0)
        self.assertEqual(self.config_text(), expected)
        self.assertTrue(first.out.startswith(".repo-gates.toml: 2 job budgets for ci.yml; 1 lowered, 1 removed, 0 added.\n"
                                             "The guard counts each removed budget as loosening"))
        self.assertIn(rust_row("150", "ok"), first.out.splitlines())

        second = self.cli("ci-audit", "--workflow", "ci.yml", "--update", github=FakeActions())

        self.assertTrue(second.out.startswith(".repo-gates.toml: 2 job budgets for ci.yml; 0 lowered, 0 removed, 0 added.\n\n"))
        self.assertEqual(self.config_text(), expected)

    def test_update_gives_every_job_with_enough_runs_a_budget(self):
        result = self.audit("[ci_budget]\nmin_runs = 1\n", "--update")

        self.assertEqual(result.code, 0)
        self.assertEqual(self.config_text(), '[ci_budget]\nmin_runs = 1\n\n'
                                             '[ci_budget.jobs."ci.yml"]\n"Rust core" = 184\n"changes" = 10\n\n'
                                             '[ci_budget.slot_wait_p95]\n"ci.yml" = 0\n')
        self.assertIn("2 job budgets for ci.yml; 0 lowered, 0 removed, 2 added.", result.out)

    def test_update_writes_valid_budgets_for_a_zero_duration_job(self):
        run = RUNS[0]
        run_id = str(run["id"])
        template = FIXTURE["jobs"][run_id][0]
        job = dict(template, name="worker", conclusion="failure", completed_at=template["started_at"], steps=[])
        github = FakeActions(pages=[[run]], jobs={run_id: [job]})

        updated = self.audit("[ci_budget]\nmin_runs = 1\n", "--update", github=github)

        self.assertEqual(updated.code, 0)
        self.assertIn('"worker" = 1\n', self.config_text())
        self.assertIn('"ci.yml" = 0\n', self.config_text())

        result = self.cli("ci-audit", "--workflow", "ci.yml", github=github)

        self.assertEqual(result.code, 0, result.err)
        self.assertIn("Host slot wait: 0 jobs waited, p50 0 s, p95 0 s (budget 0 s)", result.out.splitlines())

    def test_github_hosted_jobs_are_excluded_from_the_budget_and_annotation_reads(self):
        jobs = FIXTURE["jobs"].copy()
        jobs["44017263785"] = [dict(jobs["44017263785"][0], runner_group_name="GitHub Actions"),
                               jobs["44017263785"][1]]
        for setting in ("", "include_hosted = false\n"):
            with self.subTest(setting=setting):
                github = FakeActions(jobs=jobs, check_counts={101: {201: 1, 202: 1}})
                config = f'[ci_budget]\nmin_runs = 2\n{setting}[ci_budget.jobs."ci.yml"]\nchanges = 7\n'

                result = self.audit(config, github=github)

                self.assertEqual(result.code, 0, result.err)
                self.assertRegex(result.out, r"(?m)^changes +3 +2 +17 +0 +3 +3 +4 +5 +7 +7 +ok$")
                self.assertIn("GitHub-hosted jobs excluded from budgets: 1", result.out.splitlines())
                self.assertEqual(github.api_ids("annotations"), [])

    def test_a_github_hosted_job_over_its_budget_fails_when_hosted_jobs_are_included(self):
        config = '[ci_budget]\nmin_runs = 4\ninclude_hosted = true\n[ci_budget.jobs."ci.yml"]\nchanges = 7\n'

        result = self.audit(config, github=FakeActions(jobs=HOSTED_CHANGES_JOBS))

        self.assertEqual(result.code, 1, result.err)
        self.assertIn("GitHub-hosted jobs excluded from budgets: 0", result.out.splitlines())
        self.assertIn("Failed:\n  changes: median 7.5 s, budget 7 s.", result.out)

    def test_update_sets_a_budget_from_github_hosted_samples_when_included(self):
        for setting, expected in (("false", {}), ("true", {"ci.yml": {"changes": 10}})):
            with self.subTest(setting=setting):
                config = f"[ci_budget]\nmin_runs = 4\ninclude_hosted = {setting}\n"

                result = self.audit(config, "--update", github=FakeActions(jobs=HOSTED_CHANGES_JOBS))

                self.assertEqual(result.code, 0, result.err)
                self.assertEqual(tomllib.loads(self.config_text())["ci_budget"].get("jobs", {}), expected)

    def test_include_hosted_refuses_a_non_boolean_value(self):
        result = self.audit('[ci_budget]\ninclude_hosted = "true"\n')

        self.assertEqual(result.code, 2)
        self.assertIn("include_hosted must be true or false, got 'true'", result.err)

    def test_slot_waits_are_summed_and_reduce_run_time_and_updated_budgets(self):
        github = FakeActions(check_counts={101: {201: 1}, 103: {205: 0, 206: 2}}, annotations={
            201: [{"title": "Host slot wait", "message": "Waited 12 s for host slot 'build'."}],
            206: [{"title": "Host slot wait", "message": "Waited 10 s for host slot 'build'."},
                  {"title": "Host slot wait", "message": "Waited 17 s for host slot 'test'."}],
        })
        config = ('[ci_budget]\nmin_runs = 1\n[ci_budget.jobs."ci.yml"]\n"Rust core" = 170\nchanges = 20\n'
                  '\n[ci_budget.slot_wait_p95]\n"ci.yml" = 60\n"release.yml" = 80  # release budget\n')

        result = self.audit(config, "--update", github=github)

        self.assertEqual(result.code, 0)
        self.assertRegex(result.out, r"(?m)^Rust core +1 +1 +1 +27 +7 +7 +113 +113 +120 +150 +ok$")
        self.assertRegex(result.out, r"(?m)^changes +4 +2 +17 +0 +3 +3 +4 +5 +6\.5 +9 +ok$")
        self.assertIn("Host slot wait: 2 jobs waited, p50 0 s, p95 27 s (budget 34 s)", result.out.splitlines())
        self.assertIn('"Rust core" = 150\n"changes" = 9\n', self.config_text())
        self.assertIn('"ci.yml" = 34\n"release.yml" = 80  # release budget\n', self.config_text())
        self.assertEqual(github.api_ids("annotations"), [201, 206])

    def test_slot_wait_budget_applies_to_the_audited_workflow_regardless_of_min_runs(self):
        github = FakeActions(check_counts={101: {201: 1}}, annotations={
            201: [{"title": "Host slot wait", "message": "Waited 12 s for host slot 'build'."}],
        })
        for budget, options, failure in (
            (None, (), None),
            (12, (), None),
            (11, (), "  Host slot wait: p95 12 s, budget 11 s"),
            (0, ("--update",), "  Host slot wait: p95 12 s, budget 0 s"),
        ):
            with self.subTest(budget=budget):
                config = '[ci_budget.slot_wait_p95]\n"release.yml" = 1\n'
                if budget is not None:
                    config += f'"ci.yml" = {budget}\n'

                result = self.audit(config, *options, github=github)

                self.assertEqual(result.code, 0 if failure is None else 1)
                self.assertIn("Host slot wait: 1 job waited, p50 0 s, p95 12 s", result.out)
                if failure is not None:
                    self.assertIn(f"Failed:\n{failure}\n", result.out)

    def test_completed_runs_without_counted_jobs_have_no_slot_wait_percentiles(self):
        github = FakeActions(jobs={str(run["id"]): [] for run in RUNS})

        result = self.audit('[ci_budget.slot_wait_p95]\n"ci.yml" = 24\n', "--update", github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("Host slot wait: 0 jobs waited, p50 -, p95 - (budget 24 s)", result.out.splitlines())

    def test_slot_wait_p95_includes_jobs_without_waits(self):
        run = RUNS[2]
        run_id = str(run["id"])
        template = FIXTURE["jobs"][run_id][1]
        jobs = [dict(template, id=job_id, name=f"worker-{job_id}", steps=[]) for job_id in range(301, 321)]
        github = FakeActions(pages=[[run]], jobs={run_id: jobs}, check_counts={run["check_suite_id"]: {320: 1}},
                             annotations={320: [{"title": "Host slot wait",
                                                 "message": "Waited 30 s for host slot 'build'."}]})

        result = self.audit('[ci_budget.slot_wait_p95]\n"ci.yml" = 0\n', github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("Host slot wait: 1 job waited, p50 0 s, p95 0 s (budget 0 s)", result.out.splitlines())

    def test_update_keeps_job_budgets_when_the_slot_wait_table_cannot_be_rewritten(self):
        self.write(".repo-gates.toml", '[ci_budget]\nmin_runs = 1\nslot_wait_p95 = { "ci.yml" = 24 }\n'
                                       '[ci_budget.jobs."ci.yml"]\nchanges = 20\n')
        self.commit()

        result = self.cli("ci-audit", "--workflow", "ci.yml", "--update", github=FakeActions())

        self.assertEqual(result.code, 2)
        self.assertIn("cannot find where [ci_budget.slot_wait_p95] starts and ends", result.err)
        self.assertEqual(git(self.repo, "diff", "--name-only"), "")

    def test_annotations_with_other_titles_or_messages_do_not_reduce_work_time(self):
        github = FakeActions(check_counts={103: {206: 2}}, annotations={
            206: [{"title": "Other wait", "message": "Waited 17 s for host slot 'test'."},
                  {"title": "Host slot wait", "message": "Waited 17 s for host slot 'test'. Extra text."}],
        })
        config = '[ci_budget]\nmin_runs = 1\n[ci_budget.jobs."ci.yml"]\n"Rust core" = 140\nchanges = 10\n'

        result = self.audit(config, github=github)

        self.assertEqual(result.code, 1)
        self.assertIn(rust_row("140", "over budget"), result.out.splitlines())
        self.assertEqual(github.api_ids("annotations"), [206])

    def test_a_job_record_repeated_across_attempts_or_pages_counts_once(self):
        # The second page repeats the third run, as when a run completes while paging.
        github = FakeActions(pages=[RUNS[:3], RUNS[2:]])

        result = self.audit("[ci_budget]\nmin_runs = 2\n", github=github)

        self.assertIn(rust_row("-", "not enough runs"), result.out.splitlines())
        self.assertIn(changes_row("-", "no budget"), result.out.splitlines())
        self.assertEqual(github.api_ids("jobs"), [44011951619, 44012346174, 44016981744, 44017263785])
        self.assertEqual(github.api_ids("check-runs"), [101, 102, 103, 104])

    def test_runs_limits_the_runs_read_and_event_filters_the_list(self):
        github = FakeActions()

        result = self.audit("", "--runs", "2", "--event", "pull_request", github=github)

        self.assertIn("ci-audit ci.yml: 2 completed runs (pull_request), seconds", result.out)
        self.assertEqual(len(github.api_ids("jobs")), 2)
        self.assertEqual(github.api_ids("check-runs"), [101, 102])
        self.assertEqual(github.calls[0][3], "repos/{owner}/{repo}/actions/workflows/ci.yml/runs")
        self.assertIn("event=pull_request", github.calls[0])
        self.assertIn("status=completed", github.calls[0])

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
        self.assertTrue(body.endswith("\n```\n\nRun: https://github.com/example/app/actions/runs/99"))
        self.assertTrue(result.out.endswith("Opened https://github.com/example/app/issues/31\n"))

    def test_a_failed_audit_comments_on_the_open_issue_with_the_title(self):
        github = FakeActions(open_issues=[{"number": 7, "title": "CI over budget (October)"},
                                          {"number": 12, "title": "CI over budget"}])

        with mock.patch.dict(os.environ, RUN_ENV):
            result = self.audit("[ci_budget]\nmin_runs = 2\n", "--report-issue", "CI over budget", github=github)

        self.assertEqual(result.code, 1)
        (listing, comment) = github.issue_calls()
        self.assertEqual(comment[:4], ("issue", "comment", "12", "--body"))
        self.assertIn("Run: https://github.com/example/app/actions/runs/99", comment[4])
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
