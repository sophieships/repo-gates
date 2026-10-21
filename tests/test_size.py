"""repo-gates size on throwaway repositories. Expected counts are worked out by hand."""

import os
import unittest
from unittest import mock

from repo_gates import gitio
from tests.helpers import FakeGitHub, RepoCase, code_lines, git

DEFAULTS = "(checkpoint 600, block 1,200)"


class Counting(RepoCase):
    def test_a_move_counts_no_new_lines(self):
        with self.on_main():
            self.write("app/a.py", code_lines(40, "moving") + code_lines(5, "staying"))
        self.write("app/a.py", code_lines(5, "staying"))
        self.write("app/b.py", code_lines(40, "moving"))
        self.commit()

        result = self.size()

        self.assertEqual(result.code, 0)
        self.assertEqual(self.size_line(result),
                         f"new 0 · moved 40 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}")

    def test_a_move_into_a_class_with_new_indentation_is_still_a_move(self):
        with self.on_main():
            self.write("app/a.py", code_lines(30, "moving") + code_lines(5, "staying"))
        self.write("app/a.py", code_lines(5, "staying"))
        self.write("app/b.py", "class Holder:\n" + code_lines(30, "moving", indent="    "))
        self.commit()

        self.assertEqual(self.size_line(self.size()),
                         f"new 1 · moved 30 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}")

    def test_a_feature_counts_in_full_and_lists_its_files(self):
        self.write("app/feature.py", code_lines(30, "feature"))
        self.write("app/wiring.py", code_lines(4, "wiring"))
        self.commit()

        result = self.size()

        self.assertEqual(result.out.splitlines(), [
            f"new 34 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}",
            "      30 new      0 moved  app/feature.py",
            "       4 new      0 moved  app/wiring.py",
        ])

    def test_deletions_are_free(self):
        with self.on_main():
            self.write("app/old.py", code_lines(40, "old") + code_lines(2, "kept"))
            self.write(".repo-gates.toml", "[size]\ncheckpoint = 5\nblock = 10\n")
        self.write("app/old.py", code_lines(2, "kept"))
        self.commit()

        result = self.size()

        self.assertEqual(result.code, 0)
        self.assertEqual(result.out.splitlines(), [
            "new 0 · moved 0 · deleted 40 · tests 0 · docs 0 · generated 0 (checkpoint 5, block 10)",
        ])

    def test_a_copy_without_a_deletion_counts_as_new(self):
        with self.on_main():
            self.write("app/a.py", code_lines(40, "shared"))
        self.write("app/b.py", code_lines(40, "shared"))
        self.commit()

        self.assertEqual(self.size_line(self.size()),
                         f"new 40 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}")

    def test_tests_and_docs_are_shown_and_not_counted(self):
        self.write("tests/test_feature.py", code_lines(40, "case"))
        self.write("web/widget.test.ts", code_lines(3, "spec"))
        self.write("docs/guide.txt", code_lines(6, "guide"))
        self.write("NOTES.md", code_lines(2, "note"))
        self.write("backend/tests/fixtures/rows.json", code_lines(7, "row"))
        self.write("app/feature.py", code_lines(1, "feature"))
        self.commit()

        self.assertEqual(self.size_line(self.size()),
                         f"new 1 · moved 0 · deleted 0 · tests 43 · docs 15 · generated 0 {DEFAULTS}")

    def test_generated_vendored_and_lockfiles_are_skipped(self):
        with self.on_main():
            self.write(".gitattributes", "gen/** linguist-generated\nvendor/** linguist-vendored\n")
        self.write("gen/client.ts", code_lines(25, "gen"))
        self.write("vendor/lib.js", code_lines(10, "lib"))
        self.write("uv.lock", code_lines(4, "lock"))
        self.write("app/use.py", code_lines(2, "use"))
        self.commit()

        self.assertEqual(self.size_line(self.size()),
                         f"new 2 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 39 {DEFAULTS}")

    def test_a_size_class_rule_reclassifies_a_path(self):
        with self.on_main():
            self.write(".gitattributes", "seeds/** size-class=fixture\ndocs/site/** size-class=production\n"
                                         "qa/** size-class=test\n")
        self.write("seeds/plants.py", code_lines(12, "plant"))
        self.write("docs/site/build.py", code_lines(5, "build"))
        self.write("qa/check.py", code_lines(3, "check"))
        self.commit()

        self.assertEqual(self.size_line(self.size()),
                         f"new 5 · moved 0 · deleted 0 · tests 3 · docs 12 · generated 0 {DEFAULTS}")

    def test_attributes_are_read_at_the_head_commit(self):
        # The one new line is the .gitattributes rule itself.
        self.write(".gitattributes", "gen/** linguist-generated\n")
        self.write("gen/out.py", code_lines(9, "out"))
        self.commit()

        self.assertEqual(self.size_line(self.size()),
                         f"new 1 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 9 {DEFAULTS}")

    @unittest.skipIf(gitio.git_version() < (2, 41), "git --attr-source needs git 2.41")
    def test_an_uncommitted_gitattributes_does_not_hide_lines(self):
        self.write("app/feature.py", code_lines(3, "feature"))
        self.commit()
        self.write(".gitattributes", "* -diff\n")

        self.assertEqual(self.size_line(self.size("--head", "HEAD")),
                         f"new 3 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}")

    def test_a_core_attributes_file_does_not_change_the_classes(self):
        self.write("app/feature.py", code_lines(3, "feature"))
        self.commit()
        outside = os.path.join(self.repo, ".git", "outside-attributes")
        with open(outside, "w") as f:
            f.write("*.py linguist-generated\n")
        git(self.repo, "config", "core.attributesFile", outside)

        self.assertEqual(self.size_line(self.size()),
                         f"new 3 · moved 0 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}")

    def test_user_git_config_does_not_change_the_count(self):
        with self.on_main():
            self.write("app/a.py", code_lines(40, "moving") + code_lines(5, "staying"))
        self.write("app/a.py", code_lines(5, "staying"))
        self.write("app/b é.py", code_lines(40, "moving") + code_lines(3, "fresh"))
        self.commit()
        hostile = [("color.diff.new", "blue"), ("color.diff.newMoved", "green"),
                   ("diff.colorMoved", "zebra"), ("diff.colorMovedWS", "no"),
                   ("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"),
                   ("core.quotePath", "true"), ("diff.algorithm", "patience"), ("diff.relative", "true")]
        for key, value in hostile:
            git(self.repo, "config", key, value)
        global_config = os.path.join(self.repo, ".git", "user-global-config")
        with open(global_config, "w") as f:
            f.write("[diff]\n\texternal = false\n\tcolorMoved = no\n[color \"diff\"]\n\tnew = magenta\n")

        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": global_config}):
            result = self.size()

        self.assertEqual(result.out.splitlines(), [
            f"new 3 · moved 40 · deleted 0 · tests 0 · docs 0 · generated 0 {DEFAULTS}",
            "       3 new     40 moved  app/b é.py",
        ])

    def test_an_unknown_size_class_is_an_error(self):
        self.write(".gitattributes", "app/** size-class=prod\n")
        self.write("app/a.py", code_lines(1, "a"))
        self.commit()

        result = self.size()

        self.assertEqual(result.code, 2)
        self.assertIn("app/a.py: size-class=prod", result.err)


class Thresholds(RepoCase):
    def test_600_is_quiet_and_601_asks_the_checkpoint_question(self):
        self.write("app/feature.py", code_lines(600, "f"))
        self.commit()
        self.assertNotIn("checkpoint (600)", self.size().out)

        self.write("app/feature.py", code_lines(601, "f"))
        self.commit()
        result = self.size()
        self.assertEqual(result.code, 0)
        self.assertIn("Over the checkpoint (600). Does part of this stand on its own", result.out)

    def test_1200_passes_and_1201_fails_with_the_moves(self):
        self.write("app/feature.py", code_lines(1200, "f"))
        self.commit()
        self.assertEqual(self.size().code, 0)

        self.write("app/feature.py", code_lines(1201, "f"))
        self.commit()
        result = self.size()

        self.assertEqual(result.code, 1)
        self.assertIn("~/.claude/skills/ship/size-review.md", result.out)
        self.assertIn("Do not shrink to fit", result.out)
        self.assertIn("Report the size instead.", result.out)

    def test_notice_only_reports_the_block_and_passes(self):
        with self.on_main():
            self.write(".repo-gates.toml", "[size]\ncheckpoint = 5\nblock = 10\nnotice_only = true\n")
        self.write("app/feature.py", code_lines(11, "f"))
        self.commit()

        result = self.size()

        self.assertEqual(result.code, 0)
        self.assertIn("Over the block without approval", result.out)


class Approval(RepoCase):
    def lower_block(self) -> None:
        """1,000 lines is under the default block; a block of 200 lets the estimate decide."""
        with self.on_main():
            self.write(".repo-gates.toml", "[size]\ncheckpoint = 100\nblock = 200\n")

    def over_block(self, lines: int) -> None:
        self.write("app/feature.py", code_lines(lines, "f"))
        self.commit()

    def test_size_ok_on_the_pull_request_passes(self):
        self.over_block(1201)
        github = FakeGitHub(prs={7: {"labels": ["size-ok"]}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("Approved by the `size-ok` label on pull request #7.", result.out)

    def test_other_labels_do_not_approve(self):
        self.over_block(1201)
        result = self.size("--pr", "7", github=FakeGitHub(prs={7: {"labels": ["ratchet-loosen"]}}))
        self.assertEqual(result.code, 1)

    def test_an_estimate_of_500_on_the_closing_issue_covers_1000_lines(self):
        self.lower_block()
        self.over_block(1000)
        github = FakeGitHub(prs={7: {"closing": [3]}},
                            issues={3: {"labels": ["size-ok"], "body": "Plan.\n\nSize estimate: ~500\n"}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("size estimate 500 covers up to 1,000 new lines", result.out)

    def test_an_estimate_of_500_does_not_cover_1001_lines(self):
        self.lower_block()
        self.over_block(1001)
        github = FakeGitHub(prs={7: {"closing": [3]}},
                            issues={3: {"labels": ["size-ok"], "body": "Size estimate: 500"}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 1)
        self.assertIn("Issue #3 has `size-ok` with size estimate 500, which covers up to 1,000 new lines; "
                      "this change has 1,001.", result.out)

    def test_a_closing_issue_in_another_repository_does_not_approve(self):
        self.over_block(1201)
        github = FakeGitHub(prs={7: {"closing": [3]}},
                            issues={3: {"labels": ["size-ok"], "body": "Size estimate: 5,000",
                                        "repo": "sophieships/other-repo"}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 1)
        self.assertNotIn("Issue #3", result.out)

    def test_the_closing_issue_repository_matches_in_any_case(self):
        self.over_block(1201)
        github = FakeGitHub(prs={7: {"closing": [3]}},
                            issues={3: {"labels": ["size-ok"], "body": "Size estimate: 5,000",
                                        "repo": "SophieShips/App"}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("Approved by `size-ok` on issue #3", result.out)

    def test_an_issue_needs_both_the_label_and_the_estimate(self):
        self.over_block(1201)
        github = FakeGitHub(prs={7: {"closing": [3, 4]}},
                            issues={3: {"labels": [], "body": "Size estimate: 5,000"},
                                    4: {"labels": ["size-ok"], "body": "No estimate here."}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 1)
        self.assertIn("Issue #3 has no `size-ok` label.", result.out)
        self.assertIn("Issue #4 has `size-ok` but no `Size estimate: N` line.", result.out)

    def test_the_estimate_line_accepts_markdown_commas_and_any_case(self):
        self.over_block(1201)
        github = FakeGitHub(prs={7: {"closing": [9]}},
                            issues={9: {"labels": ["size-ok"], "body": "- **SIZE ESTIMATE:** ~1,400 lines"}})

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("size estimate 1,400 covers up to 2,800 new lines", result.out)

    def test_a_local_run_finds_the_branch_pull_request(self):
        self.over_block(1201)
        github = FakeGitHub(prs={12: {"labels": ["size-ok"]}}, branch_pr=12)

        self.assertEqual(self.size(github=github).code, 0)

    def test_a_local_run_without_a_pull_request_fails_and_says_how_to_check(self):
        self.over_block(1201)

        result = self.size()

        self.assertEqual(result.code, 1)
        self.assertIn("open the draft pull request, or pass --pr N", result.out)

    def test_a_failed_approval_lookup_passes_under_notice_only(self):
        with self.on_main():
            self.write(".repo-gates.toml", "[size]\ncheckpoint = 5\nblock = 10\nnotice_only = true\n")
        self.over_block(11)
        github = FakeGitHub(api_error="HTTP 403: Resource not accessible by integration")

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 0)
        self.assertIn("Could not look up approval: gh api graphql failed: HTTP 403: "
                      "Resource not accessible by integration", result.out)
        self.assertIn("Over the block without approval", result.out)
        self.assertIn("size.notice_only is true in .repo-gates.toml, so this run passes.", result.out)

    def test_a_failed_approval_lookup_is_an_error_outside_notice_only(self):
        with self.on_main():
            self.write(".repo-gates.toml", "[size]\ncheckpoint = 5\nblock = 10\n")
        self.over_block(11)
        github = FakeGitHub(api_error="HTTP 403: Resource not accessible by integration")

        result = self.size("--pr", "7", github=github)

        self.assertEqual(result.code, 2)
        self.assertIn("gh api graphql failed: HTTP 403: Resource not accessible by integration", result.err)

    def test_the_api_is_not_called_under_the_block(self):
        self.over_block(1200)
        github = FakeGitHub()
        self.size("--pr", "7", github=github)
        self.assertEqual(github.calls, [])


if __name__ == "__main__":
    unittest.main()
