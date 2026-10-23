"""repo-gates guard on throwaway repositories."""

import unittest

from tests.helpers import FakeGitHub, RepoCase, code_lines, git

PIN_A = "a" * 40
PIN_B = "b" * 40


def workflow(pin: str) -> str:
    return (
        "jobs:\n  gates:\n    steps:\n"
        "      - uses: actions/checkout@v6\n        with:\n          fetch-depth: 0\n"
        f"      - uses: sophieships/repo-gates@{pin}\n"
    )


class Guard(RepoCase):
    def guard(self, labels=()):
        github = FakeGitHub(prs={5: {"labels": list(labels)}})
        return self.cli("guard", "--base", "main", "--pr", "5", github=github)

    def adopted(self, config: str = "") -> None:
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{config}')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))

    def test_an_unchanged_or_tightened_config_passes(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 29000\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/a.py" = 26000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_a_raised_allowance_needs_ratchet_loosen(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 26000\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/a.py" = 30000\n')
        self.commit()

        refused = self.guard()
        self.assertEqual(refused.code, 1)
        self.assertIn("file limit raised: app/a.py 26,000 -> 30,000 bytes", refused.out)
        self.assertIn("Only Sophie applies the `ratchet-loosen` label", refused.out)

        allowed = self.guard(["ratchet-loosen"])
        self.assertEqual(allowed.code, 0)
        self.assertIn("allowed by the `ratchet-loosen` label", allowed.out)

    def test_size_ok_does_not_stand_in_for_ratchet_loosen(self):
        self.adopted()
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/a.py" = 30000\n')
        self.commit()

        self.assertEqual(self.guard(["size-ok"]).code, 1)

    def test_new_allowances_and_notice_only_are_guarded(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 29000\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[size]\nnotice_only = true\n\n'
                                       '[file_size.allowances]\n"app/a.py" = 29000\n"app/new.py" = 24000\n'
                                       '"app/huge.py" = 50000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        for line in ("size.notice_only turned on", "file limit raised: app/new.py 20,000 -> 24,000 bytes",
                     "file limit raised: app/huge.py 20,000 -> 37,000 bytes"):
            self.assertIn(line, result.out)
        self.assertNotIn("app/a.py", result.out)

    def test_deleting_the_allowance_of_a_file_over_the_cap_is_refused(self):
        # Without its allowance an over-cap file is held only to its old size, which is looser.
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n')
        self.write("app/a.py", "x" * 25_500)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit removed: app/a.py is 25,500 bytes, over the cap", result.out)

    def test_deleting_the_allowance_of_a_file_under_the_cap_passes(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n')
        self.write("app/a.py", "x" * 19_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_an_added_or_raised_ceiling_needs_ratchet_loosen(self):
        self.adopted('[file_size.ceilings]\n"app/a.py" = 30000\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.ceilings]\n'
                                       '"app/a.py" = 34000\n"app/b.py" = 52691\n')
        self.commit()

        refused = self.guard()
        self.assertEqual(refused.code, 1)
        self.assertIn("file limit raised: app/a.py 30,000 -> 34,000 bytes (ceiling)", refused.out)
        self.assertIn("file limit raised: app/b.py 20,000 -> 52,691 bytes (ceiling)", refused.out)

        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_lowered_or_removed_ceiling_passes(self):
        self.adopted('[file_size.ceilings]\n"app/a.py" = 30000\n"app/b.py" = 40000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 28_000)
            self.write_bytes("app/b.py", 38_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.ceilings]\n"app/a.py" = 29000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_a_ceiling_moved_to_a_renamed_path_needs_ratchet_loosen(self):
        self.adopted('[file_size.ceilings]\n"app/old.py" = 34000\n')
        with self.on_main():
            self.write_bytes("app/old.py", 30_000)
        self.remove("app/old.py")
        self.write_bytes("app/new.py", 30_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.ceilings]\n"app/new.py" = 34000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit raised: app/new.py 20,000 -> 34,000 bytes (ceiling)", result.out)
        self.assertIn("renamed onto a ceiling: app/old.py -> app/new.py", result.out)

    def test_a_file_renamed_onto_a_ceiling_left_on_a_deleted_path_needs_ratchet_loosen(self):
        self.adopted('[file_size.ceilings]\n"app/b.py" = 52000\n')
        with self.on_main():
            self.write("app/a.py", code_lines(400, "a"))
        self.remove("app/a.py")
        self.write("app/b.py", code_lines(400, "a") + code_lines(100, "more"))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[1], "  renamed onto a ceiling: app/a.py -> app/b.py")

    def test_a_case_only_rename_onto_a_ceiling_needs_ratchet_loosen(self):
        self.adopted('[file_size.ceilings]\n"app/legacy.py" = 34000\n')
        with self.on_main():
            self.write_bytes("app/Legacy.py", 30_000)
        git(self.repo, "mv", "app/Legacy.py", "app/legacy.py")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("renamed onto a ceiling: app/Legacy.py -> app/legacy.py", result.out)

    def test_a_ceiling_swapped_for_a_smaller_allowance_needs_ratchet_loosen(self):
        # The allowance lets the file cross the cap, which the ceiling never did.
        self.adopted('[file_size.ceilings]\n"app/a.py" = 52000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 15_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/a.py" = 37000\n')
        self.write_bytes("app/a.py", 37_000)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit raised: app/a.py 20,000 -> 37,000 bytes (allowance)", result.out)

    def test_a_ceiling_on_a_deleted_path_turned_into_an_allowance_needs_ratchet_loosen(self):
        self.adopted('[file_size.ceilings]\n"app/gone.py" = 52000\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/gone.py" = 37000\n')
        self.write_bytes("app/gone.py", 37_000)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit raised: app/gone.py 20,000 -> 37,000 bytes (allowance)", result.out)

    def test_an_allowance_added_beside_a_larger_ceiling_needs_ratchet_loosen(self):
        self.adopted('[file_size.ceilings]\n"app/a.py" = 40000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 19_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/a.py" = 30000\n\n'
                                       '[file_size.ceilings]\n"app/a.py" = 40000\n')
        self.write_bytes("app/a.py", 25_000)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit raised: app/a.py 20,000 -> 30,000 bytes (allowance)", result.out)

    def test_a_ceiling_raised_beside_an_allowance_needs_ratchet_loosen(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 30000\n\n[file_size.ceilings]\n"app/a.py" = 10000\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.allowances]\n"app/a.py" = 30000\n\n'
                                       '[file_size.ceilings]\n"app/a.py" = 19000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit raised: app/a.py 10,000 -> 19,000 bytes (ceiling)", result.out)

    def test_a_new_ceiling_is_measured_from_the_files_size_at_the_merge_base(self):
        self.adopted()
        with self.on_main():
            self.write_bytes("app/big.py", 48_000)
            self.write_bytes("app/split.py", 48_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.ceilings]\n'
                                       '"app/big.py" = 52000\n"app/split.py" = 30000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[:3], [
            "This change loosens the gates:",
            "  file limit raised: app/big.py 48,000 -> 52,000 bytes (ceiling)",
            "",
        ])

    def test_a_base_config_this_version_cannot_read_is_an_error_even_with_the_label(self):
        self.adopted("[size]\nblock = 1200\n")
        self.write(".repo-gates.toml", f'version = "{PIN_B}"\n')
        self.write(".github/workflows/ci.yml", workflow(PIN_B))
        self.commit()

        result = self.guard(["ratchet-loosen"])

        self.assertEqual(result.code, 2)
        self.assertIn("[size]: unknown key block;", result.err)
        self.assertIn("under the pin main has now, then move the pin.", result.err)

    def test_a_base_config_that_does_not_parse_is_an_error_without_upgrade_advice(self):
        self.adopted("[size\n")
        self.write("app/x.py", "x = 1\n")
        self.commit()

        result = self.guard(["ratchet-loosen"])

        self.assertEqual(result.code, 2)
        self.assertIn("Expected ']' at the end of a table declaration", result.err)
        self.assertNotIn("move the pin", result.err)

    def test_a_failed_label_lookup_is_an_error(self):
        self.adopted()
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[size]\nnotice_only = true\n')
        self.commit()
        github = FakeGitHub(api_error="HTTP 403: Resource not accessible by integration")

        result = self.cli("guard", "--base", "main", "--pr", "5", github=github)

        self.assertEqual(result.code, 2)
        self.assertIn("gh api graphql failed: HTTP 403: Resource not accessible by integration", result.err)

    def test_a_mismatched_pin_is_refused_even_with_the_label(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", workflow(PIN_B))
        self.commit()

        result = self.guard(["ratchet-loosen"])

        self.assertEqual(result.code, 1)
        self.assertIn(f".github/workflows/ci.yml pins sophieships/repo-gates@{PIN_B} but "
                      f".repo-gates.toml has version = '{PIN_A}'", result.out)

    def test_moving_the_pin_in_both_places_needs_ratchet_loosen(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", workflow(PIN_B))
        self.write(".repo-gates.toml", f'version = "{PIN_B}"\n')
        self.commit()

        refused = self.guard()
        self.assertEqual(refused.code, 1)
        self.assertIn(f"repo-gates version changed: {PIN_A} -> {PIN_B}", refused.out)
        self.assertIn(f"workflow pin changed: {PIN_A} -> {PIN_B}", refused.out)

        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_an_edit_inside_the_step_is_refused(self):
        for extra in ("        if: false\n", "        continue-on-error: true\n",
                      "        with:\n          token: ${{ secrets.OTHER }}\n"):
            with self.subTest(extra=extra):
                self.adopted()
                self.write(".github/workflows/ci.yml", workflow(PIN_A) + extra)
                self.commit()

                result = self.guard()

                self.assertEqual(result.code, 1)
                self.assertIn("sophieships/repo-gates step changed in .github/workflows/ci.yml", result.out)

    def test_an_outdented_comment_does_not_end_the_step(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", workflow(PIN_A) + "\n  # outdented note\n"
                                                                 "        continue-on-error: true\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("sophieships/repo-gates step changed in .github/workflows/ci.yml", result.out)

    def test_an_edit_outside_the_step_passes(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", workflow(PIN_A) + "      - run: make test\n")
        self.commit()

        self.assertEqual(self.guard().code, 0)

    def test_a_step_whose_uses_line_is_not_first_is_found_whole(self):
        step = ("jobs:\n  gates:\n    steps:\n      - name: Gates\n"
                f"        uses: sophieships/repo-gates@{PIN_A}\n")
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
            self.write(".github/workflows/ci.yml", step)
        self.write(".github/workflows/ci.yml", step.replace("      - name: Gates\n",
                                                            "      - name: Gates\n        if: false\n"))
        self.commit()

        self.assertIn("step changed in .github/workflows/ci.yml", self.guard().out)

    def test_a_tag_or_branch_pin_is_refused(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", workflow("main"))
        self.commit()

        self.assertIn("pin a full 40-character commit SHA", self.guard().out)

    def test_removing_the_step_is_refused(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", "jobs:\n  gates:\n    steps:\n      - run: true\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("sophieships/repo-gates steps in .github/workflows: 1 -> 0", result.out)

    def test_attribute_rules_that_skip_or_reclassify_paths_are_refused(self):
        with self.on_main():
            self.write(".gitattributes", "*.png binary\n# linguist-generated outputs\n")
        self.write(".gitattributes", "*.png binary\n# linguist-generated outputs\n"
                                     "*.csv -size-cap\nseeds/** size-class=fixture\n"
                                     "[attr]gen linguist-generated\nout/** gen\n")
        self.write("app/.gitattributes", "*.py -diff\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        for rule in (".gitattributes: *.csv -size-cap", ".gitattributes: seeds/** size-class=fixture",
                     ".gitattributes: [attr]gen linguist-generated", ".gitattributes: out/** gen",
                     "app/.gitattributes: *.py -diff"):
            self.assertIn(f".gitattributes rule added: {rule}", result.out)
        self.assertNotIn("*.png", result.out)

    def test_deleting_a_rule_that_puts_a_path_back_in_production_is_refused(self):
        with self.on_main():
            self.write(".gitattributes", "*.png binary\ndocs/site/** size-class=production\n")
            self.write("docs/site/build.py", "print('build')\n")
        self.write(".gitattributes", "*.png binary\n")
        self.write("docs/site/build.py", "print('build')\n" * 1300)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("path class changed: docs/site/build.py production -> docs", result.out)

    def test_a_duplicated_rule_that_overrides_a_later_one_is_refused(self):
        with self.on_main():
            self.write(".gitattributes", "*.py linguist-generated\napp/** linguist-generated=false\n")
            self.write("app/a.py", "a = 1\n")
        self.write(".gitattributes", "*.py linguist-generated\napp/** linguist-generated=false\n"
                                     "*.py linguist-generated\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("path class changed: app/a.py production -> generated", result.out)
        self.assertIn("left the file-size cap: app/a.py", result.out)

    def test_putting_a_path_back_in_production_passes(self):
        with self.on_main():
            self.write("docs/site/build.py", "print('build')\n")
        self.write(".gitattributes", "docs/site/** size-class=production\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_attribute_rules_that_do_not_skip_pass(self):
        with self.on_main():
            self.write(".gitattributes", "*.png binary\n")
        self.write(".gitattributes", "*.sh text eol=lf\n# *.py linguist-generated\n*.ts linguist-generated=false\n")
        self.commit()

        self.assertEqual(self.guard().code, 0)


if __name__ == "__main__":
    unittest.main()
