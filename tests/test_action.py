"""The composite action's command line, run the way action.yml runs it."""

import os
import subprocess
import unittest

from tests.helpers import RepoCase, code_lines, git

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def action_script(path: str = "action.yml") -> str:
    """The `run: |` block of an action file, unindented."""
    with open(os.path.join(ROOT, path)) as f:
        text = f.read()
    block = text.split("      run: |\n", 1)[1]
    return "\n".join(line[8:] for line in block.splitlines())


class Action(RepoCase):
    def run_action(self, head_sha: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONPATH": ROOT, "EVENT_NAME": "pull_request",
               "HEAD_SHA": head_sha, "PR_NUMBER": "5"}
        return subprocess.run(["bash", "-c", action_script()], cwd=self.repo, env=env,
                              capture_output=True, text=True)

    def check_out_merge_commit(self) -> str:
        """Check out main merged with the change branch, as actions/checkout does for a
        pull request (refs/pull/N/merge); return the change branch's head SHA."""
        head_sha = git(self.repo, "rev-parse", "change").strip()
        git(self.repo, "checkout", "-q", "--detach", "main")
        git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "change")
        return head_sha

    def test_a_repo_gates_package_in_the_checkout_does_not_replace_the_gate(self):
        with self.on_main():
            self.write("repo_gates/__init__.py", "")
            self.write("repo_gates/__main__.py", "print('DECOY')\n")
        self.write("app/feature.py", code_lines(3, "f"))
        self.commit()

        proc = self.run_action(self.check_out_merge_commit())

        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("DECOY", proc.stdout)
        self.assertEqual(proc.stdout.splitlines(), [
            "== repo-gates guard",
            "The gates did not loosen.",
            "",
            "== repo-gates file-size",
            "No changed file is over its limit (cap 20,000 bytes).",
            "",
            "== repo-gates size",
            "new 3 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 0 (checkpoint 600, block 1,200)",
            "       3 new      0 moved  app/feature.py",
        ])

    def test_an_allowance_lowered_on_main_after_the_branch_point_applies(self):
        git(self.repo, "checkout", "-q", "main")
        self.write_bytes("app.py", 26_000)
        self.write(".repo-gates.toml", '[file_size.allowances]\n"app.py" = 29000\n')
        self.commit("base")
        git(self.repo, "branch", "-q", "-f", "change")
        self.write(".repo-gates.toml", '[file_size.allowances]\n"app.py" = 25000\n')
        self.commit("lower the allowance")
        git(self.repo, "checkout", "-q", "change")
        self.write_bytes("app.py", 28_000)
        self.commit("grow")

        proc = self.run_action(self.check_out_merge_commit())

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("  app.py: 28,000 bytes, 1 lines (allowance 25,000 bytes)", proc.stdout)

    def test_a_checkout_of_the_branch_instead_of_the_merge_commit_is_refused(self):
        self.write("app/feature.py", code_lines(3, "f"))
        self.commit()

        proc = self.run_action(git(self.repo, "rev-parse", "HEAD").strip())

        self.assertEqual(proc.returncode, 2)
        self.assertIn("check out with fetch-depth: 0 and without ref:", proc.stdout)


class MetricsAction(RepoCase):
    def run_action(self) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", action_script("metrics/action.yml")], cwd=self.repo,
                              env={**os.environ, "PYTHONPATH": ROOT}, capture_output=True, text=True)

    def test_the_action_runs_its_own_ratchet_and_fails_a_regression(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                   '[metrics.metric."repo.over_cap_files"]\ntool = "over_cap"\ntarget = 0\n')
        self.write("repo_gates/__init__.py", "")
        self.write("repo_gates/__main__.py", "print('DECOY')\n")
        self.write_bytes("app/big.py", 20_001)
        self.commit()
        self.assertEqual(self.cli("metrics", "measure", "--out", "b.json").code, 0)
        self.commit("baseline")

        passed = self.run_action()
        self.write_bytes("app/second.py", 20_001)
        self.commit()
        failed = self.run_action()

        self.assertEqual((passed.returncode, passed.stdout.splitlines()),
                         (0, ["repo.over_cap_files: 1 (baseline 1, target 0)", "No metric regressed."]),
                         passed.stderr)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("repo.over_cap_files: 2 is worse than the baseline 1 (target 0)", failed.stdout)


class IssueReportingActions(unittest.TestCase):
    def test_an_option_shaped_issue_title_reaches_the_cli_parser(self):
        parse_only = '''\
python3() {
    command python3 -P -c 'import sys
from repo_gates.cli import parser
args = parser().parse_args(sys.argv[1:])
sys.exit(0 if args.report_issue and args.report_issue.startswith("--") else 1)' "${@:4}"
}
'''
        env = {**os.environ, "PYTHONPATH": ROOT, "ISSUE_TITLE": "--release",
               "WORKFLOW": "ci.yml", "RUNS": "1", "EVENT": "pull_request"}
        for path in ("metrics-report/action.yml", "ci-audit/action.yml"):
            with self.subTest(action=path):
                proc = subprocess.run(["bash", "-c", parse_only + action_script(path)], env=env,
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
