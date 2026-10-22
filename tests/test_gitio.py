"""Git calls shared by the gates, on throwaway repositories."""

import json
import os
import subprocess
import sys
import unittest

from tests.helpers import RepoCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Runs in a child process, so a deadlock ends in a timeout instead of hanging the suite.
# The deadlock is a race: on the old code, 3 of 5 single calls hung in one run on
# 2026-10-22 and 0 of 8 in a later one. The child calls attributes() ten times per
# revision to raise the chance a regression fails here; each call takes about 0.1 s.
ATTRIBUTES = """\
import json, sys
from repo_gates import gitio
paths = sys.stdin.read().split("\\n")
result = {}
for rev in ("HEAD", None):
    for _ in range(10):
        attrs = gitio.attributes(paths, rev)
        result[str(rev)] = [len(attrs), sorted({a["linguist-generated"] for a in attrs.values()})]
print(json.dumps(result))
"""


class Attributes(RepoCase):
    def test_every_path_of_a_list_larger_than_a_pipe_gets_its_attributes(self):
        # About 180 KB of paths go to git and more comes back: more than a 64 KB pipe
        # holds in either direction.
        paths = [f"app/generated/module_with_a_long_descriptive_name_{i:04d}.py" for i in range(3000)]
        self.write(".gitattributes", "app/generated/** linguist-generated\n")
        for path in paths:
            self.write(path, "x = 1\n")
        self.commit()

        try:
            proc = subprocess.run([sys.executable, "-P", "-c", ATTRIBUTES], input="\n".join(paths),
                                  capture_output=True, text=True, timeout=60,
                                  env={**os.environ, "PYTHONPATH": ROOT})
        except subprocess.TimeoutExpired:
            self.fail("gitio.attributes did not finish within 60 s")

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"HEAD": [3000, ["set"]], "None": [3000, ["set"]]})


if __name__ == "__main__":
    unittest.main()
