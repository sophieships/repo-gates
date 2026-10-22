"""repo-gates file-size --ceilings, rewriting .repo-gates.toml in a throwaway repository."""

import os
import unittest

from tests.helpers import RepoCase

PIN = "a" * 40


class Ceilings(RepoCase):
    def tighten(self, *extra: str):
        return self.cli("file-size", "--ceilings", *extra)

    def config_text(self) -> str:
        with open(os.path.join(self.repo, ".repo-gates.toml"), newline="") as f:
            return f.read()

    def test_ceilings_are_lowered_and_dropped_and_the_rest_of_the_file_is_kept(self):
        self.write(".gitattributes", "*.csv -size-cap\n")
        self.write_bytes("app/big.py", 50_000)
        self.write_bytes("app/tight.py", 30_000)
        self.write_bytes("app/small.py", 19_000)
        self.write_bytes("app/other.py", 25_000)
        self.write_bytes("data/rows.csv", 40_000)
        self.write(".repo-gates.toml", f'# repo-gates config\nversion = "{PIN}"\n\n'
                                       "[size]\nnotice_only = false  # first week only\n\n"
                                       "[file_size.ceilings]  # written by repo-gates file-size --ceilings\n"
                                       "# Files over the cap before adoption.\n"
                                       '"app/tight.py" = 33000\n"app/small.py" = 30000\n# gone soon\n'
                                       '"app/gone.py" = 30000\n"data/rows.csv" = 44000\n"app/big.py" = 60000\n\n'
                                       "# Files judged to be one unit.\n"
                                       '[file_size.allowances]\n"app/unit.py" = 30000\n')
        self.commit()

        first = self.tighten()

        self.assertEqual(first.code, 0)
        self.assertEqual(first.out, ".repo-gates.toml: 2 ceilings; 1 lowered, 3 dropped, 0 added.\n")
        expected = (f'# repo-gates config\nversion = "{PIN}"\n\n'
                    "[size]\nnotice_only = false  # first week only\n\n"
                    "[file_size.ceilings]  # written by repo-gates file-size --ceilings\n"
                    "# Files over the cap before adoption.\n"
                    '"app/big.py" = 54000\n"app/tight.py" = 33000\n\n'
                    "# Files judged to be one unit.\n"
                    '[file_size.allowances]\n"app/unit.py" = 30000\n')
        self.assertEqual(self.config_text(), expected)

        second = self.tighten()

        self.assertEqual(second.out, ".repo-gates.toml: 2 ceilings; 0 lowered, 0 dropped, 0 added.\n")
        self.assertEqual(self.config_text(), expected)

    def test_init_adds_a_ceiling_for_each_governed_over_cap_file_without_a_limit(self):
        self.write(".gitattributes", "gen/** linguist-generated\n")
        self.write_bytes("app/a.py", 25_000)
        self.write_bytes("app/b c.py", 21_000)
        self.write_bytes("app/unit.py", 30_000)
        self.write_bytes("app/small.py", 19_000)
        self.write_bytes("gen/client.ts", 30_000)
        self.write(".repo-gates.toml", f'version = "{PIN}"\n\n[file_size.allowances]\n"app/unit.py" = 30000\n')
        self.commit()

        first = self.tighten("--init")

        self.assertEqual(first.code, 0)
        self.assertIn(".repo-gates.toml: 2 ceilings; 0 lowered, 0 dropped, 2 added.\n", first.out)
        self.assertIn("needs the `ratchet-loosen` label", first.out)
        expected = (f'version = "{PIN}"\n\n[file_size.allowances]\n"app/unit.py" = 30000\n\n'
                    '[file_size.ceilings]\n"app/a.py" = 29000\n"app/b c.py" = 25000\n')
        self.assertEqual(self.config_text(), expected)

        second = self.tighten("--init")

        self.assertEqual(second.out, ".repo-gates.toml: 2 ceilings; 0 lowered, 0 dropped, 0 added.\n")
        self.assertEqual(self.config_text(), expected)

    def test_without_init_no_ceiling_is_added(self):
        self.write_bytes("app/a.py", 25_000)
        self.write(".repo-gates.toml", f'version = "{PIN}"\n')
        self.commit()

        result = self.tighten()

        self.assertEqual(result.out, ".repo-gates.toml: 0 ceilings; 0 lowered, 0 dropped, 0 added.\n")
        self.assertEqual(self.config_text(), f'version = "{PIN}"\n')

    def test_a_ceilings_table_written_inline_is_left_alone_with_an_error(self):
        self.write_bytes("app/a.py", 30_000)
        source = f'version = "{PIN}"\n[file_size]\nceilings = {{ "app/a.py" = 40000 }}\n'
        self.write(".repo-gates.toml", source)
        self.commit()

        result = self.tighten()

        self.assertEqual(result.code, 2)
        self.assertIn("cannot find where [file_size.ceilings] starts and ends", result.err)
        self.assertEqual(self.config_text(), source)


if __name__ == "__main__":
    unittest.main()
