"""Git calls shared by the gates, on throwaway repositories."""

import json
import os
import subprocess
import sys
import unittest

from tests.helpers import RepoCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Runs in a child process, so a deadlock ends in a timeout instead of hanging the suite.
# Piped input deadlocked only while the host's pipe memory was used up (see gitio.git),
# so on the old code this fails only on a machine in that state.
ATTRIBUTES = """\
import json, sys
from repo_gates import gitio
paths = sys.stdin.read().split("\\n")
result = {}
for rev in ("HEAD", None):
    for _ in range(10):
        attrs = gitio.attributes(paths, rev)
        result.setdefault(str(rev), []).append(
            [len(attrs), sorted({a["linguist-generated"] for a in attrs.values()}),
             sorted({a["size-cap"] for a in attrs.values()})])
print(json.dumps(result))
"""


class Attributes(RepoCase):
    def test_every_path_of_a_list_larger_than_a_pipe_gets_its_attributes(self):
        # About 180 KB of paths go to git and more comes back, far more than a pipe that
        # cannot grow holds.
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
        every_call = [[3000, ["set"], ["unspecified"]]] * 10
        self.assertEqual(json.loads(proc.stdout), {"HEAD": every_call, "None": every_call})


if __name__ == "__main__":
    unittest.main()
