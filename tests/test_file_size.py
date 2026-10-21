"""repo-gates file-size, ported from fermplot's check_file_size.py tests (main and PR #1332)."""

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
            self.write(".repo-gates.toml", '[file_size.ceilings]\n"web/legacy.py" = 26000\n')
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

    def test_an_over_cap_file_grows_up_to_its_ceiling_and_no_further(self):
        with self.on_main():
            self.write_bytes("app/legacy.py", 25_000)
            self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/legacy.py" = 29000\n')

        self.write_bytes("app/legacy.py", 29_000)
        self.commit()
        self.assertEqual(self.cap().code, 0)

        self.write_bytes("app/legacy.py", 29_001)
        self.commit()
        result = self.cap()
        self.assertEqual(result.code, 1)
        self.assertIn("app/legacy.py: 29,001 bytes, 1 lines (ceiling 29,000 bytes)", result.out)

    def test_an_allowance_overrides_a_ceiling_but_never_passes_the_allowance_maximum(self):
        self.write(".gitattributes", "*.csv -size-cap\n")
        self.write_bytes("data/rows.csv", 60_000)
        self.write_bytes("app/unit.py", 30_000)
        self.write_bytes("app/huge.py", 38_000)
        self.write(".repo-gates.toml", '[file_size.ceilings]\n"app/unit.py" = 22000\n\n'
                                       '[file_size.allowances]\n"app/unit.py" = 30000\n"app/huge.py" = 50000\n')
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("app/huge.py: 38,000 bytes, 1 lines (allowance 37,000 bytes)", result.out)
        self.assertNotIn("app/unit.py", result.out)
        self.assertNotIn("rows.csv", result.out)

    def test_the_cap_and_maximum_come_from_the_config(self):
        self.write(".repo-gates.toml", '[file_size]\ncap = 1000\nallowance_max = 1500\n\n'
                                       '[file_size.allowances]\n"app/unit.py" = 4000\n')
        self.write_bytes("app/unit.py", 1_501)
        self.write_bytes("app/fits.py", 1_000)
        self.commit()

        result = self.cap()

        self.assertEqual(result.code, 1)
        self.assertIn("File size cap: 1,000 bytes", result.out)
        self.assertIn("app/unit.py: 1,501 bytes, 1 lines (allowance 1,500 bytes)", result.out)
        self.assertNotIn("app/fits.py", result.out)
        self.assertIn("at most 1,500 bytes", result.out)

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
