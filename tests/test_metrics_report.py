import os
import re
from datetime import date
from functools import partial
from unittest import mock

from repo_gates import github, metrics_report
from tests.helpers import RepoCase, git


class MetricsReport(RepoCase):
    def report(self, today: date, *args: str):
        with mock.patch.object(metrics_report, "run", partial(metrics_report.run, today=today)):
            return self.cli("metrics", "report", *args)

    def test_the_report_measures_dated_metrics_and_lists_and_reports_failures(self):
        self.write(".repo-gates.toml", """\
[metrics]
baseline = "baseline.json"

[metrics.metric.shims]
tool = "pattern"
paths = ["README"]
pattern = "OLD"
target = 0
due = 2026-01-11

[metrics.metric.replacements]
tool = "pattern"
paths = ["README"]
pattern = "NEW"
direction = "higher"
target = 8
due = 2026-01-11

[metrics.metric.coverage]
tool = "recorded"
direction = "higher"
target = 0.9
due = 2026-01-05

[metrics.metric.undated]
tool = "recorded"

[metrics.ignore_list.retired]
kind = "lines"
file = "retired.txt"
due = 2026-01-05

[metrics.ignore_list.spare]
kind = "lines"
file = "spare.txt"
""")
        self.write("README", "OLD\n" * 6 + "NEW\n" * 5)
        self.write("retired.txt", "# Entries\none\n\ntwo\n")
        self.write("baseline.json", '{"date": "2026-01-01", "commit": "unused",'
                                    ' "metrics": {"shims": 10, "replacements": 2, "coverage": 0.91},'
                                    ' "ignore_lists": {"retired": 7}}\n')

        with mock.patch.object(github, "report_issue") as issue:
            result = self.report(date(2026, 1, 6), "--report-issue", "Metrics behind schedule")

        self.assertEqual(result.code, 1, result.err)
        lines = result.out.splitlines()
        self.assertEqual(lines[:3], ["Metrics report as of 2026-01-06 UTC", "Pace from 2026-01-01 (baseline date)", ""])
        self.assertEqual([re.split(r" {2,}", line) for line in lines[3:8]], [
            ["name", "current", "baseline", "target", "due", "days left", "pace", "status"],
            ["coverage", "0.91", "0.91", "0.9", "2026-01-05", "-1", "0.9", "done"],
            ["ignore list retired", "2", "7", "0", "2026-01-05", "-1", "0", "overdue"],
            ["replacements", "5", "2", "8", "2026-01-11", "5", "5", "on pace"],
            ["shims", "6", "10", "0", "2026-01-11", "5", "5", "behind"],
        ])
        self.assertEqual(lines[8:], ["", "No due date:", "  spare", "  undated", "", "Behind:",
                                    "  shims", "", "Overdue:", "  ignore list retired"])
        issue.assert_called_once()
        title, body = issue.call_args.args
        self.assertEqual(title, "Metrics behind schedule")
        self.assertIn("Behind:\n  shims\n\nOverdue:\n  ignore list retired", body)

    def test_a_passing_report_uses_the_baselines_recorded_commit_and_leaves_issues_alone(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "baseline.json"\n'
                                      '[metrics.ignore_list.old_imports]\nkind = "lines"\n'
                                      'file = "old-imports.txt"\ndue = 2026-01-09\n')
        self.write("old-imports.txt", "one\n")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2026-01-01T23:30:00-08:00"}):
            self.commit("add ignore list")
        commit = git(self.repo, "rev-parse", "HEAD").strip()
        self.write("baseline.json", f'{{"commit": "{commit}", "ignore_lists": {{"old_imports": 3}}}}\n')

        with mock.patch.object(github, "report_issue") as issue:
            result = self.report(date(2026, 1, 5), "--report-issue", "Metrics behind schedule")

        self.assertEqual(result.code, 0, result.err)
        self.assertIn("Pace from 2026-01-02 (baseline's recorded commit)", result.out)
        self.assertEqual(re.split(r" {2,}", result.out.splitlines()[-1]),
                         ["ignore list old_imports", "1", "3", "0", "2026-01-09", "4", "1.71429", "on pace"])
        issue.assert_not_called()

    def test_an_undated_baseline_uses_its_file_history_and_requires_the_target_on_the_due_date(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "baseline.json"\n'
                                      '[metrics.ignore_list.old_imports]\nkind = "lines"\n'
                                      'file = "old-imports.txt"\ndue = 2026-01-09\n')
        self.write("old-imports.txt", "one\n")
        self.write("baseline.json", '{"ignore_lists": {"old_imports": 3}}\n')
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2026-01-02T00:00:00Z"}):
            self.commit("add baseline")

        result = self.report(date(2026, 1, 9))

        self.assertEqual(result.code, 1, result.err)
        self.assertIn("Pace from 2026-01-02 (last commit that changed the baseline file)", result.out)
        self.assertEqual(re.split(r" {2,}", result.out.splitlines()[4]),
                         ["ignore list old_imports", "1", "3", "0", "2026-01-09", "0", "0", "behind"])

    def test_a_bad_due_date_names_the_table(self):
        for table, options, due in (
            ('metrics.metric."legacy.hooks"', 'tool = "over_cap"\ntarget = 0', '2026-02-29'),
            ('metrics.ignore_list."exceptions"', 'kind = "lines"\nfile = "exceptions.txt"', '2026-01-01T00:00:00Z'),
        ):
            with self.subTest(table=table):
                self.write(".repo-gates.toml", f'[metrics]\nbaseline = "b.json"\n[{table}]\n{options}\ndue = {due}')

                result = self.cli("metrics", "measure")

                self.assertEqual(result.code, 2)
                self.assertIn(f"[{table}]: due must be", result.err)
                self.assertIn("YYYY-MM-DD", result.err)

    def test_a_dated_metric_requires_a_target(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                                      '[metrics.metric.coverage]\ntool = "recorded"\ndue = 2026-01-01\n')

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn('[metrics.metric."coverage"]: due requires a finite numeric target', result.err)
