"""Behavior tests for repo-gates file-size."""

import os
import unittest

from tests.helpers import RepoCase, git


class FileSize(RepoCase):
    def cap(self, *args: str):
        return self.cli("file-size", *(args or ("--range", "main", "HEAD")))

    def test_a_new_or_crossing_file_fails_with_the_split_advice(self):
        with self.on_main():
            self.write_bytes("app/grows.py", 19_000)
            self.write_bytes("app/small.py", 19_000)
        self.write_bytes("app/big.py", 20_001)
        self.write_bytes("app/grows.py", 21_000)
        self.write_bytes("app/small.py", 20_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/big.py: 20,001 bytes, 1 lines (new file)", result.out)
        self.assertIn("app/grows.py: 21,000 bytes, 1 lines (was 19,000 bytes)", result.out)
        self.assertNotIn("app/small.py", result.out)
        self.assertIn("Find the seam", result.out)
        self.assertIn("Do not shrink to fit", result.out)
        self.assertIn("Report the size instead.", result.out)

    def test_an_over_cap_file_without_a_limit_may_shrink_or_stay_but_not_grow(self):
        with self.on_main():
            self.write_bytes("app/legacy.py", 25_000)
            self.write_bytes("app/other.py", 25_000)
        self.write_bytes("app/legacy.py", 24_000)
        self.write("app/other.py", "y" * 24_999 + "\n")
        self.commit()
        self.assertEqual(self.cap().code, 0)

        self.write_bytes("app/legacy.py", 25_001)
        self.commit()
        result = self.cap()
        self.assertEqual(result.code, 1)
        self.assertIn("app/legacy.py: 25,001 bytes, 1 lines (was 25,000 bytes)", result.out)

    def test_a_renamed_file_is_held_to_the_size_it_had_under_its_old_name(self):
        with self.on_main():
            self.write("app/big.py", "x" * 34_889 + "\n" + "kept line\n" * 10)
            self.write("app/legacy.py", "y" * 24_999 + "\n" + "kept line\n" * 10)
            self.write(".repo-gates.toml", '[file_size.allowances]\n"web/legacy.py" = 26000\n')
        self.remove("app/big.py")
        self.remove("app/legacy.py")
        self.write("web/moved_big.py", "x" * 34_889 + "\n" + "kept line\n" * 10 + "z" * 2_999 + "\n")
        self.write("web/legacy.py", "y" * 24_999 + "\n" + "kept line\n" * 10 + "w" * 899 + "\n")
        self.commit()

        for args in (("--range", "main", "HEAD"), ("--staged",)):
            with self.subTest(args=args):
                if args == ("--staged",):
                    git(self.repo, "reset", "-q", "--soft", "main")
                result = self.cap(*args)

                self.assertEqual(result.code, 1)
                self.assertIn("web/moved_big.py: 37,990 bytes, 12 lines (was 34,990 bytes)", result.out)
                self.assertNotIn("web/legacy.py", result.out)

    def test_a_file_renamed_from_an_exempt_path_is_a_new_file(self):
        with self.on_main():
            self.write(".gitattributes", "*.csv -size-cap\n")
            self.write_bytes("data/rows.csv", 60_000)
        self.remove("data/rows.csv")
        self.write_bytes("src/rows.py", 60_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("src/rows.py: 60,000 bytes, 1 lines (new file)", result.out)

    def test_a_file_replacing_a_directory_is_a_new_file(self):
        # 100 names of 230 characters make the directory's own tree object larger than the file.
        names = [f"app/{n:0230}.py" for n in range(100)]
        with self.on_main():
            for name in names:
                self.write_bytes(name, 1)
        for name in names:
            self.remove(name)
        os.rmdir("app")
        self.write_bytes("app", 21_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app: 21,000 bytes, 1 lines (new file)", result.out)

    def test_a_symlink_replaced_by_a_file_over_the_cap_is_held_to_the_symlinks_size(self):
        with self.on_main():
            os.makedirs(os.path.join(self.repo, "app"))
            os.symlink("real.py", os.path.join(self.repo, "app/big.py"))
        self.remove("app/big.py")
        self.write_bytes("app/big.py", 30_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/big.py: 30,000 bytes, 1 lines (was 7 bytes)", result.out)

    def test_an_over_cap_file_grows_up_to_its_allowance_and_no_further(self):
        with self.on_main():
            self.write_bytes("app/legacy.py", 25_000)
            self.write(".repo-gates.toml", '[file_size.allowances]\n"app/legacy.py" = 29000\n')

        self.write_bytes("app/legacy.py", 29_000)
        self.commit()
        self.assertEqual(self.cap().code, 0)

        self.write_bytes("app/legacy.py", 29_001)
        self.commit()
        result = self.cap()
        self.assertEqual(result.code, 1)
        self.assertIn("app/legacy.py: 29,001 bytes, 1 lines (allowance 29,000 bytes)", result.out)

    def test_an_allowance_never_passes_the_allowance_maximum(self):
        self.write(".gitattributes", "*.csv -size-cap\n")
        self.write_bytes("data/rows.csv", 60_000)
        self.write_bytes("app/unit.py", 30_000)
        self.write_bytes("app/huge.py", 38_000)
        self.write(".repo-gates.toml", '[file_size.allowances]\n"app/unit.py" = 30000\n"app/huge.py" = 50000\n')
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/huge.py: 38,000 bytes, 1 lines (allowance 37,000 bytes)", result.out)
        self.assertNotIn("app/unit.py", result.out)
        self.assertNotIn("rows.csv", result.out)

    def test_an_over_cap_file_grows_up_to_its_ceiling_and_no_further(self):
        with self.on_main():
            self.write_bytes("app/legacy.py", 50_000)
            self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/legacy.py" = 52691\n')

        self.write_bytes("app/legacy.py", 52_691)
        self.commit()
        self.assertEqual(self.cap().code, 0)

        self.write_bytes("app/legacy.py", 52_692)
        self.commit()
        result = self.cap()
        self.assertEqual(result.code, 1)
        self.assertIn("app/legacy.py: 52,692 bytes, 1 lines (ceiling 52,691 bytes)", result.out)

    def test_a_file_over_a_ceiling_set_too_low_may_shrink_or_stay_but_not_grow(self):
        with self.on_main():
            self.write_bytes("app/legacy.py", 30_000)
            self.write_bytes("app/same.py", 30_000)
            self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/legacy.py" = 10000\n"app/same.py" = 25000\n')
        self.write_bytes("app/legacy.py", 29_000)
        self.write("app/same.py", "y" * 29_999 + "\n")
        self.commit()
        self.assertEqual(self.cap().code, 0)

        self.write_bytes("app/legacy.py", 30_001)
        self.commit()
        result = self.cap()
        self.assertEqual(result.code, 1)
        self.assertIn("app/legacy.py: 30,001 bytes, 1 lines (ceiling 10,000 bytes)", result.out)
        self.assertNotIn("app/same.py", result.out)

    def test_a_file_that_shrank_far_below_its_ceiling_fails_in_ci_until_the_ceiling_is_lowered(self):
        with self.on_main():
            self.write_bytes("app/split.py", 48_000)
            self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/split.py" = 52000\n')
        self.write_bytes("app/split.py", 30_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/split.py: 30,000 bytes, ceiling 52,000; set it to 34,000", result.out)
        self.assertIn("`repo-gates file-size --ceilings` writes these values", result.out)
        self.assertNotIn("Find the seam", result.out)

        git(self.repo, "reset", "-q", "--soft", "main")
        self.assertEqual(self.cap("--staged").code, 0)

        self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/split.py" = 34000\n')
        self.commit()
        self.assertEqual(self.cap().code, 0)

    def test_the_hook_holds_a_staged_file_to_its_ceiling(self):
        with self.on_main():
            self.write_bytes("app/legacy.py", 30_000)
            self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/legacy.py" = 34000\n')
        self.write_bytes("app/legacy.py", 34_000)
        git(self.repo, "add", "app/legacy.py")
        self.assertEqual(self.cap("--staged").code, 0)

        self.write_bytes("app/legacy.py", 34_001)
        git(self.repo, "add", "app/legacy.py")
        result = self.cap("--staged")
        self.assertEqual(result.code, 1)
        self.assertIn("app/legacy.py: 34,001 bytes, 1 lines (ceiling 34,000 bytes)", result.out)

    def test_a_ceiling_does_not_pass_a_new_file_or_one_crossing_the_cap(self):
        with self.on_main():
            self.write_bytes("app/crossing.py", 19_000)
        self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/new.py" = 30000\n"app/crossing.py" = 30000\n')
        self.write_bytes("app/new.py", 21_000)
        self.write_bytes("app/crossing.py", 21_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/new.py: 21,000 bytes, 1 lines (new file)", result.out)
        self.assertIn("app/crossing.py: 21,000 bytes, 1 lines (was 19,000 bytes)", result.out)

    def test_an_allowance_wins_over_a_ceiling(self):
        with self.on_main():
            self.write_bytes("app/unit.py", 25_000)
            self.write(".repo-gates.toml", '[file_size.allowances]\n"app/unit.py" = 26000\n\n'
                                           '[file_size.ceilings]\n"app/unit.py" = 40000\n')
        self.write_bytes("app/unit.py", 27_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/unit.py: 27,000 bytes, 1 lines (allowance 26,000 bytes)", result.out)

    def test_a_repo_cannot_set_its_own_limits(self):
        for config, key in (("[size]\ncheckpoint = 900\n", "checkpoint"), ("[size]\nblock = 5000\n", "block"),
                            ("[file_size]\ncap = 90000\n", "cap"),
                            ("[file_size]\nallowance_max = 50000\n", "allowance_max")):
            with self.subTest(key=key):
                self.write(".repo-gates.toml", config)
                self.commit()

                for result in (self.cap(), self.size()):
                    self.assertEqual(result.code, 2)
                    self.assertIn(f"unknown key {key};", result.err)

    def test_generated_vendored_and_binary_files_are_skipped(self):
        self.write(".gitattributes", "gen/** linguist-generated\nvendor/** linguist-vendored\n*.dat binary\n")
        self.write_bytes("gen/client.ts", 30_000)
        self.write_bytes("vendor/lib.js", 30_000)
        self.write_bytes("blob.dat", 30_000)
        self.commit()

        self.assertEqual(self.cap().code, 0)

    def test_the_hook_reads_the_staged_file_and_the_staged_allowance(self):
        self.write_bytes("app/unit.py", 25_000)
        git(self.repo, "add", "app/unit.py")
        result = self.cap("--staged")
        self.assertEqual(result.code, 1)
        self.assertIn("app/unit.py: 25,000 bytes, 1 lines (new file)", result.out)

        self.write(".repo-gates.toml", '[file_size.allowances]\n"app/unit.py" = 26000\n')
        git(self.repo, "add", ".repo-gates.toml")
        self.assertEqual(self.cap("--staged").code, 0)

    def test_the_hook_works_before_the_first_commit(self):
        git(self.repo, "checkout", "-q", "--orphan", "fresh")
        git(self.repo, "rm", "-rq", "--cached", ".")
        self.write_bytes("app/big.py", 20_001)
        git(self.repo, "add", "app/big.py")

        result = self.cap("--staged")

        self.assertEqual(result.code, 1)
        self.assertIn("app/big.py: 20,001 bytes, 1 lines (new file)", result.out)

    def test_a_bad_config_is_an_error(self):
        self.write(".repo-gates.toml", "[file_size]\ncaps = 1000\n")
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 2)
        self.assertIn("unknown key caps", result.err)


if __name__ == "__main__":
    unittest.main()
