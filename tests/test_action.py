"""The composite action's command line, run the way action.yml runs it."""

import os
import subprocess
import unittest

from tests.helpers import RepoCase, code_lines

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def action_script() -> str:
    """The `run: |` block of action.yml, unindented."""
    with open(os.path.join(ROOT, "action.yml")) as f:
        text = f.read()
    block = text.split("      run: |\n", 1)[1]
    return "\n".join(line[8:] for line in block.splitlines())


class Action(RepoCase):
    def test_a_repo_gates_package_in_the_checkout_does_not_replace_the_gate(self):
        with self.on_main():
            self.write("repo_gates/__init__.py", "")
            self.write("repo_gates/__main__.py", "print('DECOY')\n")
        self.write("app/feature.py", code_lines(3, "f"))
        self.commit()
        env = {**os.environ, "PYTHONPATH": ROOT, "EVENT_NAME": "pull_request",
               "BASE_SHA": "main", "HEAD_SHA": "HEAD", "PR_NUMBER": "5"}

        proc = subprocess.run(["bash", "-c", action_script()], cwd=self.repo, env=env,
                              capture_output=True, text=True)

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


if __name__ == "__main__":
    unittest.main()
