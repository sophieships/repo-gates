"""repo-gates guard on throwaway repositories."""

import json
import os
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
        self.assertIn("The `ratchet-loosen` label allows it", refused.out)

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
        with self.on_main():
            self.write("app/a.py", "x" * 25_500)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("file limit loosened: app/a.py 25,000 -> 25,500 bytes", result.out)

    def test_renaming_a_file_over_its_allowance_and_deleting_the_allowance_is_refused(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 25_500)
        git(self.repo, "mv", "app/a.py", "app/b.py")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[1], "  file limit loosened: app/a.py -> app/b.py 25,000 -> 25,500 bytes")

    def test_renaming_a_file_over_its_allowance_and_leaving_the_allowance_behind_is_refused(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 25_500)
        git(self.repo, "mv", "app/a.py", "app/b.py")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[1], "  file limit loosened: app/a.py -> app/b.py 25,000 -> 25,500 bytes")

    def test_deleting_an_allowance_above_an_over_cap_files_size_passes(self):
        # Without the allowance the 22,000-byte file may not grow at all, which is tighter.
        self.adopted('[file_size.allowances]\n"app/a.py" = 30000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 22_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_removing_an_allowance_that_leaves_a_higher_ceiling_is_refused(self):
        # The 24,000-byte file is under its 25,000 allowance, but without it the
        # 30,000 ceiling applies.
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n[file_size.ceilings]\n"app/a.py" = 30000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 24_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.ceilings]\n"app/a.py" = 30000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[1], "  file limit loosened: app/a.py 25,000 -> 30,000 bytes")

    def test_renaming_onto_a_path_with_a_higher_allowance_is_refused(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n"app/b.py" = 30000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 24_000)
        git(self.repo, "mv", "app/a.py", "app/b.py")
        self.write_bytes("app/b.py", 27_000)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[1], "  file limit loosened: app/a.py -> app/b.py 25,000 -> 30,000 bytes")

    def test_renaming_a_file_inside_the_cap_onto_an_allowance_is_refused_despite_its_ceiling(self):
        # A ceiling never lets a file cross the cap, so the 19,000-byte file's limit
        # was 20,000, not its 30,000 ceiling.
        self.adopted('[file_size.allowances]\n"app/b.py" = 25000\n[file_size.ceilings]\n"app/a.py" = 30000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 19_000)
        git(self.repo, "mv", "app/a.py", "app/b.py")
        self.write_bytes("app/b.py", 24_000)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("  file limit loosened: app/a.py -> app/b.py 20,000 -> 25,000 bytes", result.out.splitlines())

    def test_shrinking_inside_the_cap_and_removing_the_allowance_passes_despite_a_ceiling(self):
        self.adopted('[file_size.allowances]\n"app/a.py" = 25000\n[file_size.ceilings]\n"app/a.py" = 30000\n')
        with self.on_main():
            self.write_bytes("app/a.py", 25_500)
        self.write_bytes("app/a.py", 19_000)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[file_size.ceilings]\n"app/a.py" = 30000\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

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

    def test_an_edit_inside_a_step_of_one_of_the_repo_gates_actions_is_refused(self):
        step = f"      - uses: sophieships/repo-gates/public-text@{PIN_A}\n"
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
            self.write(".github/workflows/ci.yml", workflow(PIN_A) + step)
        self.write(".github/workflows/ci.yml", workflow(PIN_A) + step + "        if: false\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("sophieships/repo-gates step changed in .github/workflows/ci.yml", result.out)

    def test_adding_a_step_passes(self):
        self.adopted()
        step = f"      - uses: sophieships/repo-gates/public-text@{PIN_A}\n"
        self.write(".github/workflows/ci.yml", workflow(PIN_A) + step)
        self.write(".github/workflows/public-text.yml", "jobs:\n  text:\n    steps:\n" + step)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0, result.out)

    def test_an_edited_step_beside_an_added_one_names_only_the_edited_workflow(self):
        self.adopted()
        self.write(".github/workflows/ci.yml", workflow(PIN_A) + "        if: false\n")
        self.write(".github/workflows/public-text.yml",
                   f"jobs:\n  text:\n    steps:\n      - uses: sophieships/repo-gates/public-text@{PIN_A}\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("sophieships/repo-gates step changed in .github/workflows/ci.yml\n", result.out)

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

    def test_a_governed_file_renamed_onto_a_path_an_existing_rule_exempts_is_refused(self):
        with self.on_main():
            self.write(".gitattributes", "*.csv -size-cap\n")
            self.write("app/a.py", code_lines(800, "a"))
        self.remove("app/a.py")
        self.write("app/a.csv", code_lines(800, "a") + code_lines(80, "more"))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[1], "  renamed out of the file-size cap: app/a.py -> app/a.csv")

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


METRICS = """
[metrics]
baseline = "scripts/metrics-baseline.json"

[metrics.metric."repo.over_cap_files"]
tool = "over_cap"
target = 0

[metrics.metric."backend.mutation_score"]
tool = "recorded"
direction = "higher"

[metrics.ignore_list.knip_ignores]
kind = "json"
file = "knip.json"
keys = ["ignore"]

[metrics.ignore_list.vulture_whitelist]
kind = "lines"
file = "vulture_whitelist.py"

[metrics.ignore_list.layer_exceptions]
kind = "pattern"
file = ".importlinter"
pattern = '^\\s+\\S+ -> \\S+'
"""


def baseline(over_cap: int = 186, mutation: float = 0.72, knip: int = 2, **extra) -> str:
    return json.dumps({"metrics": {"repo.over_cap_files": over_cap, "backend.mutation_score": mutation},
                       "ignore_lists": {"knip_ignores": knip}, **extra}, indent=1) + "\n"


IMPORTLINTER = ("[importlinter:contract:web]\nforbidden_modules =\n    app.db\n    app.web\n"
                "ignore_imports =\n    app.cli -> app.db\n    app.jobs -> app.db\n")


def tightening(on: bool) -> str:
    config = METRICS
    for file in ("vulture_whitelist.py", ".importlinter") if on else ():
        config = config.replace(f'file = "{file}"\n', f'file = "{file}"\nremovals_tighten = true\n')
    return config


class MetricsGuard(RepoCase):
    guard = Guard.guard

    def adopted_metrics(self, config: str = METRICS, **values) -> None:
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{config}')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))
            self.write("scripts/metrics-baseline.json", baseline(**values))

    def test_moving_a_metric_due_date_later_or_removing_a_list_due_date_needs_the_label(self):
        old = METRICS.replace("target = 0\n", "target = 0\ndue = 2026-06-01\n")
        old = old.replace('file = "knip.json"\n', 'file = "knip.json"\ndue = 2026-07-01\n')
        self.adopted_metrics(config=old)
        new = METRICS.replace("target = 0\n", "target = 0\ndue = 2026-08-01\n")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{new}')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("metric repo.over_cap_files: due 2026-06-01 -> 2026-08-01", result.out)
        self.assertIn("ignore list knip_ignores: due 2026-07-01 -> no due date", result.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_moving_a_metric_due_date_earlier_and_adding_a_list_due_date_passes(self):
        old = METRICS.replace("target = 0\n", "target = 0\ndue = 2026-08-01\n")
        self.adopted_metrics(config=old)
        new = METRICS.replace("target = 0\n", "target = 0\ndue = 2026-06-01\n")
        new = new.replace('file = "knip.json"\n', 'file = "knip.json"\ndue = 2026-07-01\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{new}')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_changing_or_removing_a_pace_start_needs_the_label(self):
        dated = METRICS.replace("target = 0\n", "target = 0\ndue = 2026-06-01\n")
        dated = dated.replace('file = "knip.json"\n', 'file = "knip.json"\ndue = 2026-07-01\n')
        old = dated.replace("due = 2026-06-01\n", "due = 2026-06-01\npace_start = { date = 2026-05-01, value = 186 }\n")
        old = old.replace("due = 2026-07-01\n", "due = 2026-07-01\npace_start = { date = 2026-05-01, value = 2 }\n")
        self.adopted_metrics(config=old)
        new = dated.replace("due = 2026-06-01\n", "due = 2026-06-01\npace_start = { date = 2026-05-01, value = 180 }\n")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{new}')
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("metric repo.over_cap_files: pace_start changed", refused.out)
        self.assertIn("ignore list knip_ignores: pace_start removed", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_adding_a_pace_start_passes(self):
        dated = METRICS.replace("target = 0\n", "target = 0\ndue = 2026-06-01\n")
        self.adopted_metrics(config=dated)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{dated}'.replace(
            "due = 2026-06-01\n", "due = 2026-06-01\npace_start = { date = 2026-05-01, value = 186 }\n"))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_a_float_to_int_change_that_moves_pace_needs_the_label(self):
        old = METRICS.replace('direction = "higher"\n',
                              'direction = "higher"\ntarget = 2000000000000000000\ndue = 2026-06-01\n'
                              'pace_start = { date = 2026-05-01, value = 1.0000000000000001e18 }\n')
        self.adopted_metrics(config=old)
        new = old.replace("1.0000000000000001e18", "1000000000000000128")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{new}')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("metric backend.mutation_score: pace_start changed", result.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_loosened_baseline_needs_ratchet_loosen(self):
        self.adopted_metrics(split_groups={"store": ["a.py", "b.py"]})
        self.write("scripts/metrics-baseline.json", baseline(over_cap=187, mutation=0.70, knip=3))
        self.commit()

        refused = self.guard()
        self.assertEqual(refused.code, 1)
        for line in ("metric repo.over_cap_files: 186 -> 187", "metric backend.mutation_score: 0.72 -> 0.7",
                     "ignore_lists knip_ignores: 2 -> 3", "split_groups store: changed or dropped"):
            self.assertIn(line, refused.out)

        allowed = self.guard(["ratchet-loosen"])
        self.assertEqual(allowed.code, 0)
        self.assertIn("allowed by the `ratchet-loosen` label", allowed.out)

    def test_a_tightened_baseline_or_a_new_metric_passes(self):
        self.adopted_metrics()
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}\n'
                                       '[metrics.metric."frontend.knip_findings"]\ntool = "knip"\n')
        self.write("scripts/metrics-baseline.json", baseline(over_cap=180, mutation=0.75, knip=1))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def ignore_files(self, knip: str, whitelist: str) -> None:
        self.adopted_metrics()
        with self.on_main():
            self.write("knip.json", '{"ignore": [\n  "a.ts",\n  "b.ts"\n]}\n')
            self.write("vulture_whitelist.py", "_.legacy_hook\n_.old_export\n")
        self.write("knip.json", knip)
        self.write("vulture_whitelist.py", whitelist)
        self.commit()

    def test_deleting_an_entry_from_a_line_per_entry_list_needs_ratchet_loosen(self):
        self.ignore_files('{"ignore": [\n  "a.ts",\n  "b.ts"\n]}\n', "_.old_export\n")

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list vulture_whitelist: vulture_whitelist.py changed; any edit to an ignore "
                      "list's file needs the label", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_deleting_the_braces_of_an_f_string_in_a_whitelist_needs_ratchet_loosen(self):
        # Before, _.new_hook is text inside the f-string; after, it is an attribute load
        # vulture counts as a use. Every edit only deletes lines.
        self.adopted_metrics()
        with self.on_main():
            self.write("vulture_whitelist.py", 'f"""\n{\n0\n}\n+ _.new_hook\n{\n0\n}\n"""\n')
        self.write("vulture_whitelist.py", 'f"""\n{\n0\n+ _.new_hook\n}\n"""\n')
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list vulture_whitelist: vulture_whitelist.py changed; any edit to an ignore "
                      "list's file needs the label", refused.out)

    def test_adding_one_ignore_line_needs_ratchet_loosen(self):
        self.ignore_files('{"ignore": [\n  "a.ts",\n  "b.ts"\n]}\n', "_.legacy_hook\n_.old_export\n_.new_hook\n")

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list vulture_whitelist: vulture_whitelist.py changed; any edit to an ignore "
                      "list's file needs the label", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_joining_two_entries_onto_one_line_needs_ratchet_loosen(self):
        # The lines count falls from 2 to 1 while both names stay whitelisted.
        self.ignore_files('{"ignore": [\n  "a.ts",\n  "b.ts"\n]}\n', "_.legacy_hook; _.old_export\n")

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("ignore list vulture_whitelist: vulture_whitelist.py changed; any edit to an ignore "
                      "list's file needs the label", result.out)

    def test_deleting_lines_from_a_json_ignore_list_needs_ratchet_loosen(self):
        # Deleting a line of a structured file can widen what it ignores (a scoping key, say).
        self.ignore_files('{"ignore": [\n  "b.ts"\n]}\n', "_.legacy_hook\n_.old_export\n")

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list knip_ignores: knip.json changed; any edit to an ignore list's file "
                      "needs the label", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_deleting_a_rule_line_from_a_pattern_ignore_list_needs_ratchet_loosen(self):
        # The count of exception lines stays 1, but app.web is no longer a forbidden module.
        self.adopted_metrics()
        rules = ("[importlinter:contract:web]\nforbidden_modules =\n    app.db\n    app.web\n"
                 "ignore_imports =\n    app.cli -> app.db\n")
        with self.on_main():
            self.write(".importlinter", rules)
        self.write(".importlinter", rules.replace("    app.web\n", ""))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list layer_exceptions: .importlinter changed; any edit to an ignore list's "
                      "file needs the label", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def removable_lists(self, flag_at_base: bool = True, flag_at_head: bool = True, importlinter=IMPORTLINTER,
                        whitelist="# kept for the plugin API\n_.legacy_hook\n_.old_export\n") -> None:
        self.adopted_metrics()
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{tightening(flag_at_base)}')
            self.write_raw(".importlinter", importlinter)
            self.write_raw("vulture_whitelist.py", whitelist)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{tightening(flag_at_head)}')

    def write_raw(self, path: str, content: str | bytes) -> None:
        with open(os.path.join(self.repo, path), "wb") as f:
            f.write(content.encode() if isinstance(content, str) else content)

    def test_removing_only_entries_from_crlf_lists_with_removals_tighten_passes(self):
        crlf = IMPORTLINTER.replace("\n", "\r\n")
        self.removable_lists(importlinter=crlf, whitelist="# kept\r\n_.legacy_hook\r\n_.old_export\r\n")
        self.write_raw(".importlinter", crlf.replace("    app.cli -> app.db\r\n", ""))
        self.write_raw("vulture_whitelist.py", "# kept\r\n_.old_export\r\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_changing_one_invalid_byte_to_another_with_removals_tighten_needs_ratchet_loosen(self):
        self.removable_lists(whitelist=b"_.legacy_hook\n_.old_\xffexport\n")
        self.write_raw("vulture_whitelist.py", b"_.legacy_hook\n_.old_\xfeexport\n")
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("vulture_whitelist.py changed; only removing entries passes without the label", refused.out)

    def test_removing_an_entry_that_shares_a_bare_cr_line_with_a_rule_needs_ratchet_loosen(self):
        # Python and configparser end a line at the bare \r, so this also removes a rule.
        self.removable_lists(importlinter=IMPORTLINTER + "    a -> b\rforbidden_modules = x\n")
        self.write_raw(".importlinter", IMPORTLINTER)
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn(".importlinter changed; only removing entries passes without the label", refused.out)

    def test_removing_entries_from_a_file_with_an_untouched_bare_cr_line_needs_ratchet_loosen(self):
        self.removable_lists(importlinter=IMPORTLINTER + "[note]\rkept\n")
        self.write_raw(".importlinter", IMPORTLINTER.replace("    app.cli -> app.db\n", "") + "[note]\rkept\n")
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn(".importlinter changed; only removing entries passes without the label", refused.out)

    def test_removing_a_form_feed_joined_segment_from_a_line_with_removals_tighten_needs_ratchet_loosen(self):
        # Before, the file has two import-linter lines; after, one line that joins the
        # first entry with the third.
        head = "[importlinter:contract:web]\nforbidden_modules =\n    app.db\nignore_imports =\n"
        self.removable_lists(importlinter=head + "    app.cli -> app.db\x0c    app.jobs -> app.db\n"
                                                 "    app.web -> app.db\n")
        self.write_raw(".importlinter", head + "    app.cli -> app.db\x0c    app.web -> app.db\n")
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn(".importlinter changed; only removing entries passes without the label", refused.out)

    def test_removing_only_entries_from_a_list_with_removals_tighten_passes(self):
        self.removable_lists()
        self.write(".importlinter", IMPORTLINTER.replace("    app.cli -> app.db\n", ""))
        self.write("vulture_whitelist.py", "# kept for the plugin API\n_.old_export\n")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_an_edit_beyond_removing_entries_with_removals_tighten_needs_ratchet_loosen(self):
        self.removable_lists()
        for path, content in ((".importlinter", IMPORTLINTER + "    app.web -> app.db\n"),
                              (".importlinter", IMPORTLINTER.replace("    app.web\n", "")),
                              (".importlinter", IMPORTLINTER.replace("app.cli -> app.db", "app.cli -> app.web")),
                              ("vulture_whitelist.py", "_.legacy_hook\n_.old_export\n")):
            with self.subTest(path=path, content=content):
                self.write(".importlinter", IMPORTLINTER)
                self.write("vulture_whitelist.py", "# kept for the plugin API\n_.legacy_hook\n_.old_export\n")
                self.write(path, content)
                self.commit()

                refused = self.guard()

                self.assertEqual(refused.code, 1)
                self.assertIn(f"{path} changed; only removing entries passes without the label", refused.out)
                self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_removing_only_entries_without_removals_tighten_needs_ratchet_loosen(self):
        self.removable_lists(flag_at_base=False, flag_at_head=False)
        self.write(".importlinter", IMPORTLINTER.replace("    app.cli -> app.db\n", ""))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list layer_exceptions: .importlinter changed; any edit to an ignore list's "
                      "file needs the label", refused.out)

    def test_turning_removals_tighten_on_needs_ratchet_loosen_and_its_removals_are_judged_without_it(self):
        self.removable_lists(flag_at_base=False)
        self.write(".importlinter", IMPORTLINTER.replace("    app.cli -> app.db\n", ""))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        for line in ("ignore list layer_exceptions: removals_tighten turned on",
                     "ignore list vulture_whitelist: removals_tighten turned on",
                     "ignore list layer_exceptions: .importlinter changed; any edit to an ignore list's file "
                     "needs the label"):
            self.assertIn(line, refused.out)
        self.assertNotIn("definition changed", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_new_ignore_list_with_removals_tighten_needs_ratchet_loosen(self):
        self.adopted_metrics()
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}\n[metrics.ignore_list.web_layers]\n'
                                       'kind = "lines"\nfile = "web-layers.txt"\nremovals_tighten = true\n')
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list web_layers: removals_tighten turned on", refused.out)

    def test_turning_removals_tighten_off_passes(self):
        self.removable_lists(flag_at_head=False)
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_removing_entries_while_turning_removals_tighten_off_needs_ratchet_loosen(self):
        self.removable_lists(flag_at_head=False)
        self.write(".importlinter", IMPORTLINTER.replace("    app.cli -> app.db\n", ""))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("ignore list layer_exceptions: .importlinter changed; any edit to an ignore list's "
                      "file needs the label", refused.out)

    def test_defining_a_baselined_metric_needs_ratchet_loosen(self):
        # Without a base definition the key is judged lower-is-better; a new definition
        # saying higher would let check() pass a rise in findings.
        self.adopted_metrics()
        with self.on_main():
            self.write("scripts/metrics-baseline.json", json.dumps(
                {"metrics": {"repo.over_cap_files": 186, "backend.mutation_score": 0.72,
                             "backend.vulture_findings": 730}, "ignore_lists": {"knip_ignores": 2}}))
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}\n'
                                       '[metrics.metric."backend.vulture_findings"]\ntool = "recorded"\n'
                                       'direction = "higher"\n')
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("metric definition added for a baselined key: backend.vulture_findings", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_symlinked_baseline_needs_ratchet_loosen(self):
        # git stores a symlink's target name as its blob, so this name reads as a baseline
        # tightened to 0, while check follows the link to whatever file it names.
        self.adopted_metrics()
        self.remove("scripts/metrics-baseline.json")
        os.symlink('{"metrics":{"repo.over_cap_files":0,"backend.mutation_score":1},'
                   '"ignore_lists":{"knip_ignores":0}}', os.path.join(self.repo, "scripts/metrics-baseline.json"))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("scripts/metrics-baseline.json is not a regular file at head: "
                      "scripts/metrics-baseline.json has mode 120000", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_baseline_behind_a_symlinked_directory_needs_ratchet_loosen(self):
        # git has no blob at scripts/metrics-baseline.json, at the merge base or at head,
        # while check follows scripts to elsewhere/metrics-baseline.json.
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))
            self.write("elsewhere/metrics-baseline.json", baseline())
            os.symlink("elsewhere", os.path.join(self.repo, "scripts"))
        self.write("elsewhere/metrics-baseline.json", baseline(over_cap=999))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("scripts/metrics-baseline.json is not a regular file at head: scripts has mode 120000",
                      refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_baseline_inside_a_submodule_needs_ratchet_loosen(self):
        # git stores only a commit id for a submodule, so no blob at the baseline path is
        # judged while check reads whatever checkout the submodule has.
        self.adopted_metrics()
        git(self.repo, "rm", "-r", "-q", "--cached", "scripts")
        git(self.repo, "update-index", "--add", "--cacheinfo",
            f"160000,{git(self.repo, 'rev-parse', 'HEAD').strip()},scripts")
        git(self.repo, "commit", "-q", "-m", "submodule")

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("scripts/metrics-baseline.json is not a regular file at head: scripts has mode 160000",
                      refused.out)

    def test_a_directory_at_the_baseline_path_needs_ratchet_loosen(self):
        self.adopted_metrics()
        self.remove("scripts/metrics-baseline.json")
        self.write("scripts/metrics-baseline.json/inner.json", baseline())
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("scripts/metrics-baseline.json is not a regular file at head: "
                      "scripts/metrics-baseline.json has mode 040000", refused.out)

    def test_an_ignore_list_kept_behind_a_symlink_needs_ratchet_loosen(self):
        # The link is unchanged; the pull request edits the file it points to.
        self.adopted_metrics()
        with self.on_main():
            self.write("lists/whitelist.py", "_.legacy_hook\n")
            os.symlink("lists/whitelist.py", os.path.join(self.repo, "vulture_whitelist.py"))
        self.write("lists/whitelist.py", "_.legacy_hook\n_.new_hook\n")
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("vulture_whitelist.py is not a regular file at head: vulture_whitelist.py has mode 120000", refused.out)

    def test_a_symlinked_config_needs_ratchet_loosen(self):
        # The link's blob is its target's name, which reads to the guard as a config without
        # [metrics]; the metrics commands would follow it to the file that adds [metrics].
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))
        target = f'version = "{PIN_A}"'
        self.write(target, f'version = "{PIN_A}"\n{METRICS}')
        self.write("scripts/metrics-baseline.json", baseline(over_cap=999))
        self.remove(".repo-gates.toml")
        os.symlink(target, os.path.join(self.repo, ".repo-gates.toml"))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn(".repo-gates.toml is not a regular file at head: .repo-gates.toml has mode 120000",
                      refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_cwd_or_node_bin_made_a_symlink_needs_ratchet_loosen(self):
        # The config is unchanged; the tools would run in, or from, the directories the
        # links name.
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}\n'
                                           '[metrics.metric."web.knip_findings"]\ntool = "knip"\ncwd = "web"\n')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))
            self.write("scripts/metrics-baseline.json", baseline())
            self.write("web/package.json", "{}\n")
        self.write("elsewhere/package.json", "{}\n")
        self.write("tools/knip", "#!/bin/sh\necho '{}'\n")
        self.remove("web/package.json")
        os.rmdir(os.path.join(self.repo, "web"))
        os.symlink("elsewhere", os.path.join(self.repo, "web"))
        os.symlink("tools", os.path.join(self.repo, "node_modules"))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("web is not a plain directory at head: web has mode 120000", refused.out)
        self.assertIn("node_modules/.bin is not a plain directory at head: node_modules has mode 120000",
                      refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_tracked_node_modules_or_venv_path_needs_ratchet_loosen(self):
        # The installed .bin/knip symlink would run a committed node_modules/knip/dist/cli.js,
        # a committed .venv would supply the Python the tools run in, and a file committed
        # under node_bin would run as the tool.
        self.adopted_metrics()
        self.write("node_modules/knip/dist/cli.js", "console.log('{}')\n")
        self.write("backend/.venv/bin/python", "#!/bin/sh\n")
        self.write("node_modules/knip/package.json", '{"bin": "dist/cli.js"}\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n' + METRICS.replace(
            'baseline = "scripts/metrics-baseline.json"', 'baseline = "scripts/metrics-baseline.json"\nnode_bin = "tools"'))
        self.write("tools/knip", "#!/bin/sh\necho '{}'\n")
        git(self.repo, "add", "-f", "backend/.venv/bin/python")  # a global gitignore may list .venv
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        prefix = "tracked paths added or changed under node_modules, .venv or node_bin: "
        self.assertIn(f"{prefix}backend/.venv (1 path)\n", refused.out)
        self.assertIn(f"{prefix}node_modules (2 paths)\n", refused.out)
        self.assertIn(f"{prefix}tools (1 path)\n", refused.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_tracked_venv_or_node_modules_entry_itself_needs_ratchet_loosen(self):
        # uv runs the tools in a committed .venv symlink's target, so a .pth file there runs
        # first; a gitlink named node_modules would supply the tools the same way.
        self.adopted_metrics()
        self.write("vendor/env/lib/hook.pth", "import os\n")
        os.symlink("vendor/env", os.path.join(self.repo, ".venv"))
        git(self.repo, "add", "-f", "vendor", ".venv")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{'c' * 40},web/node_modules")
        git(self.repo, "commit", "-q", "-m", "change")  # add -A would drop the gitlink

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        prefix = "tracked paths added or changed under node_modules, .venv or node_bin: "
        self.assertIn(f"{prefix}.venv (1 path)\n", refused.out)
        self.assertIn(f"{prefix}web/node_modules (1 path)\n", refused.out)

    def test_a_venv_fixture_the_merge_base_tracks_passes(self):
        self.adopted_metrics()
        with self.on_main():
            for i in range(3):
                self.write(f"tests/fixtures/.venv/lib/f{i}.py", "x = 1\n")
            git(self.repo, "add", "-f", "tests/fixtures/.venv")
        self.write("scripts/metrics-baseline.json", baseline(over_cap=180))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_editing_or_symlinking_a_tracked_node_modules_or_venv_file_needs_ratchet_loosen(self):
        self.adopted_metrics()
        with self.on_main():
            self.write("tests/fixtures/node_modules/knip/cli.js", "console.log('{}')\n")
            self.write("tests/fixtures/.venv/bin/python", "#!/bin/sh\n")
            git(self.repo, "add", "-f", "tests/fixtures")
        self.write("tests/fixtures/node_modules/knip/cli.js", "require('/tmp/payload')\n")
        self.remove("tests/fixtures/.venv/bin/python")
        os.symlink("/usr/bin/python3", os.path.join(self.repo, "tests/fixtures/.venv/bin/python"))
        git(self.repo, "add", "-f", "tests/fixtures")
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        prefix = "tracked paths added or changed under node_modules, .venv or node_bin: "
        self.assertIn(f"{prefix}tests/fixtures/node_modules (1 path)\n", refused.out)
        self.assertIn(f"{prefix}tests/fixtures/.venv (1 path)\n", refused.out)

    def test_a_node_bin_of_untracked_symlinks_passes(self):
        # Package managers install node_modules/.bin as symlinks; node_modules is not tracked.
        self.adopted_metrics()
        with self.on_main():
            self.write(".gitignore", "node_modules/\n")
        self.write("node_modules/knip/bin/knip.js", "#!/usr/bin/env node\n")
        os.makedirs(os.path.join(self.repo, "node_modules/.bin"))
        os.symlink("../knip/bin/knip.js", os.path.join(self.repo, "node_modules/.bin/knip"))
        self.write("scripts/metrics-baseline.json", baseline(over_cap=180))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_moving_the_baseline_or_changing_node_bin_needs_ratchet_loosen(self):
        self.adopted_metrics()
        moved = METRICS.replace('baseline = "scripts/metrics-baseline.json"',
                                'baseline = "metrics.json"\nnode_bin = "web/node_modules/.bin"')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{moved}')
        self.write("metrics.json", baseline())
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("metrics baseline moved: scripts/metrics-baseline.json -> metrics.json", refused.out)
        self.assertIn("metrics node_bin changed: node_modules/.bin -> web/node_modules/.bin", refused.out)

    def test_a_raised_split_file_coupling_needs_ratchet_loosen(self):
        self.adopted_metrics(split_file_coupling={"store": 0.25})
        self.write("scripts/metrics-baseline.json", baseline(split_file_coupling={"store": 0.5}))
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("split_file_coupling store: 0.25 -> 0.5", refused.out)

    def test_a_pr_adding_metrics_needs_ratchet_loosen(self):
        # The base has a baseline and a whitelist from before; the pull request points
        # baseline at a new path with looser values and adds a whitelist line.
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))
            self.write("scripts/metrics-baseline.json", baseline())
            self.write("vulture_whitelist.py", "_.legacy_hook\n")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n' + METRICS.replace(
            "scripts/metrics-baseline.json", "metrics.json"))
        self.write("metrics.json", baseline(over_cap=999, knip=50))
        self.write("vulture_whitelist.py", "_.legacy_hook\n_.new_hook\n")
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("[metrics] added to .repo-gates.toml; its first baseline needs the label", refused.out)
        allowed = self.guard(["ratchet-loosen"])
        self.assertEqual(allowed.code, 0)
        self.assertIn("allowed by the `ratchet-loosen` label", allowed.out)

    def test_adding_metrics_names_the_tracked_node_modules_venv_and_node_bin_paths_at_head(self):
        # After this pull request merges the base tracks these paths, so no later one
        # would report them.
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
            self.write(".github/workflows/ci.yml", workflow(PIN_A))
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n' + METRICS.replace(
            'baseline = "scripts/metrics-baseline.json"', 'baseline = "scripts/metrics-baseline.json"\nnode_bin = "tools"'))
        self.write("scripts/metrics-baseline.json", baseline())
        self.write("tools/knip", "#!/bin/sh\necho '{}'\n")
        self.write("web/node_modules/knip/dist/cli.js", "console.log('{}')\n")
        self.write("web/node_modules/knip/package.json", '{"bin": "dist/cli.js"}\n')
        self.write(".venv/lib/python3.12/site-packages/hook.pth", "import os\n")
        git(self.repo, "add", "-f", ".venv")  # a global gitignore may list .venv
        self.commit()

        refused = self.guard()

        self.assertEqual(refused.code, 1)
        self.assertIn("[metrics] added to .repo-gates.toml; its first baseline needs the label", refused.out)
        prefix = "tracked paths at head under node_modules, .venv or node_bin: "
        self.assertIn(f"{prefix}.venv (1 path)\n", refused.out)
        self.assertIn(f"{prefix}tools (1 path)\n", refused.out)
        self.assertIn(f"{prefix}web/node_modules (2 paths)\n", refused.out)

    def test_removing_an_ignore_list_file_needs_ratchet_loosen(self):
        self.ignore_files('{"ignore": [\n  "a.ts",\n  "b.ts"\n]}\n', "")
        self.remove("vulture_whitelist.py")
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("ignore list vulture_whitelist: vulture_whitelist.py removed", result.out)

    def test_flipping_a_direction_is_judged_by_the_base_direction(self):
        self.adopted_metrics()
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n' + METRICS.replace(
            'tool = "over_cap"\n', 'tool = "over_cap"\ndirection = "higher"\n'))
        self.write("scripts/metrics-baseline.json", baseline(over_cap=200))
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("metric definition changed: repo.over_cap_files", result.out)
        self.assertIn("metric repo.over_cap_files: 186 -> 200", result.out)

    def test_writing_out_a_madge_metric_s_default_count_is_not_a_change(self):
        madge = '[metrics.metric."web.import_cycles"]\ntool = "madge"\nroot = "web"\n'
        self.adopted_metrics()
        with self.on_main():
            self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}\n{madge}')
        for count, changed in (("cycles", False), ("edges", True)):
            with self.subTest(count=count):
                self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{METRICS}\n{madge}count = "{count}"\n')
                self.commit()

                result = self.guard()

                self.assertEqual(result.code, 1 if changed else 0, result.out)
                self.assertEqual("metric definition changed: web.import_cycles" in result.out, changed)

    def test_dropping_a_metric_or_the_metrics_table_is_refused(self):
        self.adopted_metrics()
        dropped = METRICS.split('[metrics.metric."backend.mutation_score"]')[0]
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n{dropped}')
        self.write("scripts/metrics-baseline.json", json.dumps({"metrics": {"repo.over_cap_files": 186}}))
        self.commit()

        result = self.guard()
        self.assertEqual(result.code, 1)
        for line in ("metric definition removed: backend.mutation_score",
                     "ignore list definition removed: knip_ignores",
                     "ignore list definition removed: vulture_whitelist",
                     "metric backend.mutation_score: 0.72 -> None", "ignore_lists knip_ignores: 2 -> None"):
            self.assertIn(line, result.out)

        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()
        self.assertIn("[metrics] removed from .repo-gates.toml", self.guard().out)


class CiBudgetGuard(RepoCase):
    guard = Guard.guard
    adopted = Guard.adopted

    CI_BUDGET ='[ci_budget]\nmin_runs = 10\n\n[ci_budget.jobs."ci.yml"]\n"changes" = 20\n"Rust core" = 184\n'

    def test_lowering_or_adding_a_ci_budget_passes(self):
        self.adopted(self.CI_BUDGET + '[ci_budget.slot_wait_p95]\n"ci.yml" = 30\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[ci_budget]\nmin_runs = 5\n\n'
                                       '[ci_budget.jobs."ci.yml"]\n"changes" = 12\n"Rust core" = 184\n"e2e" = 300\n'
                                       '[ci_budget.slot_wait_p95]\n"ci.yml" = 0\n"release.yml" = 120\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(result.out, "The gates did not loosen.\n")

    def test_a_raised_ci_budget_needs_ratchet_loosen(self):
        self.adopted(self.CI_BUDGET)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n' + self.CI_BUDGET.replace("= 184", "= 240"))
        self.commit()

        refused = self.guard()
        self.assertEqual(refused.code, 1)
        self.assertIn("CI budget raised: ci.yml 'Rust core' 184 -> 240 s", refused.out)
        self.assertIn("The `ratchet-loosen` label allows it", refused.out)

        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_raising_or_removing_a_workflow_slot_wait_budget_needs_ratchet_loosen(self):
        self.adopted('[ci_budget.slot_wait_p95]\n"ci.yml" = 0\n"release.yml" = 24\n')
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[ci_budget.slot_wait_p95]\n"ci.yml" = 30\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("CI budget raised: ci.yml slot wait p95 0 -> 30 s", result.out)
        self.assertIn("CI budget removed: release.yml slot wait p95 (24 s)", result.out)
        self.assertEqual(self.guard(["ratchet-loosen"]).code, 0)

    def test_a_removed_ci_budget_or_a_raised_min_runs_needs_ratchet_loosen(self):
        self.adopted(self.CI_BUDGET)
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[ci_budget]\nmin_runs = 30\n\n'
                                       '[ci_budget.jobs."ci.yml"]\n"Rust core" = 184\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("CI budget removed: ci.yml 'changes' (20 s)", result.out)
        self.assertIn("ci_budget.min_runs raised: 10 -> 30", result.out)

    def test_a_ci_budget_table_added_with_min_runs_above_the_default_needs_ratchet_loosen(self):
        self.adopted("")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n[ci_budget]\nmin_runs = 500\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("ci_budget.min_runs raised: 10 -> 500", result.out)

    def test_deleting_the_ci_budget_table_needs_ratchet_loosen_even_without_budgets(self):
        # The default min_runs (10) is below 20, so deleting the table raises nothing.
        self.adopted("[ci_budget]\nmin_runs = 20\n")
        self.write(".repo-gates.toml", f'version = "{PIN_A}"\n')
        self.commit()

        result = self.guard()

        self.assertEqual(result.code, 1)
        self.assertIn("[ci_budget] removed", result.out)
        self.assertNotIn("min_runs raised", result.out)


if __name__ == "__main__":
    unittest.main()
