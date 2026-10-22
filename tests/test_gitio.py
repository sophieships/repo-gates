"""Git calls shared by the gates, on throwaway repositories."""

import os
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from repo_gates import gitio
from tests.helpers import RepoCase


class Attributes(RepoCase):
    def test_every_path_of_a_list_far_larger_than_a_pipe_gets_its_attributes(self):
        # 3,000 paths are about 90 KB on git's stdin and twice that on its stdout; a pipe
        # can shrink to 512 bytes when the host runs short of pipe memory.
        paths = [f"app/generated/module_with_a_long_descriptive_name_{i:04d}.py" for i in range(3000)]
        self.write(".gitattributes", "app/generated/** linguist-generated\n")
        for path in paths:
            self.write(path, "x = 1\n")
        self.commit()

        for rev in ("HEAD", None):
            with self.subTest(rev=rev):
                attrs = gitio.attributes(paths, rev)

                self.assertEqual(len(attrs), 3000)
                self.assertEqual({a["linguist-generated"] for a in attrs.values()}, {"set"})
                self.assertEqual({a["size-cap"] for a in attrs.values()}, {"unspecified"})

    def test_git_never_reads_its_input_from_a_pipe(self):
        # A git that refuses a pipe on stdin: a pipe can shrink to 512 bytes, and a writer
        # blocked on it never drains git's stdout.
        self.write("app/a.py", "a = 1\n")
        self.commit()
        real = shutil.which("git")
        with tempfile.TemporaryDirectory() as bin_dir:
            shim = os.path.join(bin_dir, "git")
            with open(shim, "w") as f:
                f.write(f'#!/bin/sh\nif [ -p /dev/stdin ]; then echo "stdin is a pipe" >&2; exit 1; fi\nexec "{real}" "$@"\n')
            os.chmod(shim, stat.S_IRWXU)
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
                for rev in ("HEAD", None):
                    with self.subTest(rev=rev):
                        self.assertEqual(gitio.attributes(["app/a.py"], rev)["app/a.py"]["size-cap"], "unspecified")


if __name__ == "__main__":
    unittest.main()
