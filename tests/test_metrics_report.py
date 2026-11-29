import re
import subprocess
import tempfile
from contextlib import chdir
from datetime import date
from functools import partial
from pathlib import Path
from unittest import mock

from repo_gates import github, metrics_report
from tests.helpers import RepoCase, git


DUE_LIST = '''\
[metrics]
baseline = "baseline.json"

[metrics.ignore_list.old_imports]
kind = "lines"
file = "old-imports.txt"
due = 2026-01-11
'''
PACED_LIST = DUE_LIST + 'pace_start = { date = 2026-01-01, value = 10 }\n'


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
pace_start = { date = 2026-01-01, value = 10 }

[metrics.metric.replacements]
tool = "pattern"
paths = ["README"]
pattern = "NEW"
direction = "higher"
target = 8
due = 2026-01-11
pace_start = { date = 2026-01-01, value = 2 }

[metrics.metric.coverage]
tool = "recorded"
direction = "higher"
target = 0.9
due = 2026-01-05

[metrics.metric.undated]
tool = "madge"
root = "src"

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
        self.write("baseline.json", '{"metrics": {"shims": 10, "replacements": 2, "coverage": 0.91},'
                                    ' "ignore_lists": {"retired": 7, "spare": 8}}\n')

        with mock.patch.object(github, "report_issue") as issue:
            result = self.report(date(2026, 1, 6), "--report-issue", "Metrics behind schedule")

        self.assertEqual(result.code, 1, result.err)
        lines = result.out.splitlines()
        self.assertEqual(lines[:2], ["Metrics report as of 2026-01-06 UTC", ""])
        self.assertEqual([re.split(r" {2,}", line) for line in lines[2:7]], [
            ["name", "current", "baseline", "target", "due", "days left", "pace", "per week", "status"],
            ["coverage", "0.91", "0.91", "0.9", "2026-01-05", "-1", "0.9", "-", "done"],
            ["ignore list retired", "2", "7", "0", "2026-01-05", "-1", "0", "-", "overdue"],
            ["replacements", "5", "2", "8", "2026-01-11", "5", "5", "-", "on pace"],
            ["shims", "6", "10", "0", "2026-01-11", "5", "5", "-", "behind"],
        ])
        self.assertEqual(lines[7:], ["", "No due date:", "  spare", "  undated", "", "Behind:",
                                    "  shims", "", "Overdue:", "  ignore list retired"])
        issue.assert_called_once()
        title, body = issue.call_args.args
        self.assertEqual(title, "Metrics behind schedule")
        self.assertIn("Behind:\n  shims\n\nOverdue:\n  ignore list retired", body)

    def test_an_open_row_gives_the_weekly_reduction_without_reporting_an_issue(self):
        self.write(".repo-gates.toml", DUE_LIST)
        self.write("old-imports.txt", "one\ntwo\nthree\n")

        with mock.patch.object(github, "report_issue") as issue:
            result = self.report(date(2026, 1, 5), "--report-issue", "Metrics behind schedule")
            due = self.report(date(2026, 1, 11), "--report-issue", "Metrics behind schedule")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(re.split(r" {2,}", result.out.splitlines()[-1]),
                         ["ignore list old_imports", "3", "-", "0", "2026-01-11", "6", "-", "3.5", "open"])
        self.assertEqual(due.code, 0, due.err)
        self.assertEqual(re.split(r" {2,}", due.out.splitlines()[-1]),
                         ["ignore list old_imports", "3", "-", "0", "2026-01-11", "0", "0", "-", "open"])
        issue.assert_not_called()

    def test_tightening_the_baseline_keeps_the_pace_for_unchanged_and_lower_counts(self):
        self.write(".repo-gates.toml", PACED_LIST)
        self.write("old-imports.txt", "entry\n" * 10)
        self.write("baseline.json", '{"ignore_lists": {"old_imports": 10}}\n')
        today = date(2026, 1, 6)

        self.assertEqual(self.cli("metrics", "tighten").code, 0)
        unchanged = self.report(today)
        self.assertEqual(unchanged.code, 1, unchanged.err)
        self.assertEqual(re.split(r" {2,}", unchanged.out.splitlines()[3]),
                         ["ignore list old_imports", "10", "10", "0", "2026-01-11", "5", "5", "-", "behind"])

        self.write("old-imports.txt", "entry\n" * 6)
        self.assertEqual(self.cli("metrics", "tighten").code, 0)
        improved = self.report(today)
        self.assertEqual(improved.code, 1, improved.err)
        self.assertEqual(re.split(r" {2,}", improved.out.splitlines()[3]),
                         ["ignore list old_imports", "6", "6", "0", "2026-01-11", "5", "5", "-", "behind"])

    def test_recording_a_higher_value_keeps_the_original_pace(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "baseline.json"\n'
                                      '[metrics.metric.coverage]\ntool = "recorded"\ndirection = "higher"\n'
                                      'target = 1\ndue = 2026-01-11\n'
                                      'pace_start = { date = 2026-01-01, value = 0.5 }\n')
        self.write("baseline.json", '{"metrics": {"coverage": 0.5}}\n')

        self.assertEqual(self.cli("metrics", "record", "coverage=0.9").code, 0)
        result = self.report(date(2026, 1, 6))

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(re.split(r" {2,}", result.out.splitlines()[3]),
                         ["coverage", "0.9", "0.9", "1", "2026-01-11", "5", "0.75", "-", "on pace"])

    def test_a_fresh_clone_keeps_the_pace_when_the_baseline_commit_was_squashed(self):
        self.write(".repo-gates.toml", PACED_LIST)
        self.write("old-imports.txt", "entry\n" * 6)
        self.commit("set due date")
        measured_commit = git(self.repo, "rev-parse", "HEAD").strip()
        self.assertEqual(self.cli("metrics", "measure", "--out", "baseline.json").code, 0)
        self.commit("record baseline")
        git(self.repo, "checkout", "main")
        git(self.repo, "merge", "--squash", "change")
        self.commit("adopt due dates")

        with tempfile.TemporaryDirectory() as tmp:
            git(tmp, "clone", "--no-local", "--single-branch", "--branch", "main", self.repo, "clone")
            clone = str(Path(tmp) / "clone")
            with self.assertRaises(subprocess.CalledProcessError):
                git(clone, "cat-file", "-e", measured_commit)
            with chdir(clone):
                result = self.report(date(2026, 1, 6))

        self.assertEqual(result.code, 1, result.err)
        self.assertEqual(re.split(r" {2,}", result.out.splitlines()[3]),
                         ["ignore list old_imports", "6", "6", "0", "2026-01-11", "5", "5", "-", "behind"])

    def test_the_report_shows_the_difference_from_pace_and_the_exact_target_at_the_deadline(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "baseline.json"\n'
                                      '[metrics.metric.coverage]\ntool = "recorded"\ndirection = "higher"\n'
                                      'target = 0.7000001\ndue = 2026-01-11\n'
                                      'pace_start = { date = 2026-01-01, value = 0.7 }\n')
        self.write("baseline.json", '{"metrics": {"coverage": 0.7}}\n')

        for today, expected in (
            (date(2026, 1, 6), ["5", "14000001/20000000", "-", "behind"]),
            (date(2026, 1, 11), ["0", "0.7000001", "-", "behind"]),
            (date(2026, 1, 12), ["-1", "0.7000001", "-", "overdue"]),
        ):
            with self.subTest(today=today):
                result = self.report(today)
                self.assertEqual(result.code, 1, result.err)
                self.assertEqual(re.split(r" {2,}", result.out.splitlines()[3])[-4:], expected)

    def test_a_malformed_toml_date_reports_its_source_position(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                                      'metric.legacy = { tool = "over_cap", target = 0, due = 2026-02-30 }\n')

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("Invalid date or datetime (at line 3, column 56)", result.err)

    def test_a_bad_due_date_names_the_table(self):
        for table, options, due in (
            ('metrics.metric."legacy.hooks"', 'tool = "over_cap"\ntarget = 0', '"2026-01-01"'),
            ('metrics.metric."legacy.hooks"', 'tool = "over_cap"\ntarget = 0', '20260101'),
            ('metrics.ignore_list."exceptions"', 'kind = "lines"\nfile = "exceptions.txt"', '2026-01-01T00:00:00Z'),
        ):
            with self.subTest(table=table, due=due):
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

    def test_a_pace_start_requires_a_due_date_on_the_same_table(self):
        self.write(".repo-gates.toml", DUE_LIST + '\n[metrics.metric.coverage]\n'
                                      'tool = "recorded"\ntarget = 1\n'
                                      'pace_start = { date = 2026-01-01, value = 0.5 }\n')

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn('[metrics.metric."coverage"]: pace_start requires due on the same table', result.err)

    def test_a_pace_start_date_must_be_earlier_than_the_due_date(self):
        for start in ("2026-01-11", "2026-01-20"):
            with self.subTest(start=start):
                self.write(".repo-gates.toml", DUE_LIST + f'pace_start = {{ date = {start}, value = 3 }}\n')

                result = self.cli("metrics", "measure")

                self.assertEqual(result.code, 2)
                self.assertIn('[metrics.ignore_list."old_imports"]: pace_start.date must be earlier than due',
                              result.err)
