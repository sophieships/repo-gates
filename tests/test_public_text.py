"""repo-gates public-text on throwaway repositories, with invented private terms."""

import glob
import io
import os
import subprocess
import unittest
from unittest import mock

from tests.helpers import FakeGitHub, RepoCase, git

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TERMS = """\
# invented terms for these tests
quillfeather
re:(?i)\\bbramwell\\b

old.alias@example.org
"""


class PublicText(RepoCase):
    def setUp(self):
        super().setUp()
        self.terms = os.path.join(self.repo, ".git", "private-terms")
        with open(self.terms, "w") as f:
            f.write(TERMS)
        env = mock.patch.dict(os.environ, {"REPO_GATES_PRIVATE_TERMS": self.terms})
        env.start()
        self.addCleanup(env.stop)

    def check(self, *args: str, stdin: str = ""):
        with mock.patch("sys.stdin", io.StringIO(stdin)):
            return self.cli("public-text", *args)

    def test_each_built_in_pattern_fails_its_line_and_the_match_is_redacted(self):
        self.write("notes.md", "\n".join([
            "Clean line.",
            "See /Users/ada/projects/plan.md for the plan.",
            "Linux: /home/ada/src and Windows: C:\\Users\\ada\\src",
            "Copied to ~/agents/fleet/report.html",
            "Served from box.tail1234.ts.net today",
            "Dashboard: http://127.0.0.1:3200/lineage/x and http://localhost:8000",
            "Log in ~/.claude/projects/-repo/abc.jsonl",
            "Resume codex://threads/0123 or session 0a1b2c3d",
        ]) + "\n")
        self.commit()

        result = self.check("--tree", ".")

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[:7], [
            "notes.md:2: home-path: See [redacted]projects/plan.md for the plan.",
            "notes.md:3: home-path: Linux: [redacted]src and Windows: [redacted]src",
            "notes.md:4: agents-path: Copied to [redacted]/fleet/report.html",
            "notes.md:5: tailscale-host: Served from [redacted] today",
            "notes.md:6: loopback-url: Dashboard: [redacted]/lineage/x and [redacted]",
            "notes.md:7: session-path: Log in ~/[redacted]-repo/abc.jsonl",
            "notes.md:8: session-path, session-id: Resume [redacted]0123 or [redacted]",
        ])
        self.assertIn("7 lines in 2 tracked files under . name a private detail.", result.out)

    def test_placeholders_and_directories_of_no_person_pass(self):
        self.write("docs/paths.md", "\n".join([
            "/Users/<name>/ and /home/$USER/ and C:\\Users\\%USERNAME%\\",
            "/Users/Shared/data and /home/runner/work",
            "Any host under *.ts.net, and https://example.com/home/page/",
        ]) + "\n")
        self.commit()

        result = self.check("--tree", ".")

        self.assertEqual(result.code, 0, result.out)
        self.assertEqual(result.out, "No private details in 2 tracked files under ..\n")

    def test_a_private_term_is_named_by_its_line_and_never_printed(self):
        self.write("a.txt", "Thanks QuillFeather and Bramwell.\nBramwellian is fine.\nMail old.alias@example.org\n")
        self.commit()

        result = self.check("--tree", ".")

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[:2], [
            "a.txt:1: private term #2, private term #3: Thanks [redacted] and [redacted].",
            "a.txt:3: private term #5: Mail [redacted]",
        ])
        for term in ("quillfeather", "QuillFeather", "Bramwell ", "old.alias"):
            self.assertNotIn(term, result.out + result.err)

    def test_an_allow_entry_passes_a_pattern_but_never_a_private_term(self):
        self.write(".repo-gates.toml", "[public_text]\nallow = [\n"
                                       "  { line = 'localhost:8000' },\n"
                                       "  { path = 'docs/*' },\n]\n")
        self.write("README.md", "Open http://localhost:8000\nOpen http://localhost:9000\n")
        self.write("docs/setup.md", "Clone into /Users/ada/src\nAsk quillfeather\n")
        self.commit()

        result = self.check("--tree", ".")

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[:2], [
            "README.md:2: loopback-url: Open [redacted]",
            "docs/setup.md:2: private term #2: Ask [redacted]",
        ])

    def test_a_repo_pattern_applies_and_may_not_redefine_a_built_in_one(self):
        self.write(".repo-gates.toml", "[public_text.patterns]\n\"internal-tracker\" = 'tracker\\.corp\\b'\n")
        self.write("a.md", "Filed at tracker.corp/123\n")
        self.commit()

        result = self.check("--tree", ".")
        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[0], "a.md:1: internal-tracker: Filed at [redacted]/123")

        self.write(".repo-gates.toml", "[public_text.patterns]\n\"home-path\" = 'x'\n")
        refused = self.check("--tree", ".")
        self.assertEqual(refused.code, 2)
        self.assertIn("redefines the built-in pattern home-path", refused.err)

    def test_a_missing_terms_file_runs_the_patterns_or_fails_when_terms_are_required(self):
        os.remove(self.terms)
        self.write("a.md", "quillfeather at /home/ada/x\n")
        self.commit()

        result = self.check("--tree", ".")
        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[0], "a.md:1: home-path: quillfeather at [redacted]x")
        self.assertIn("private terms not checked: no file at", result.err)

        required = self.check("--tree", ".", "--require-terms")
        self.assertEqual(required.code, 2)
        self.assertEqual(required.out, "")
        self.assertIn("--require-terms: no private-terms file at", required.err)

    def test_a_term_that_is_not_a_valid_regular_expression_names_its_line_only(self):
        with open(self.terms, "a") as f:
            f.write("re:secretword(\n")
        self.commit()

        result = self.check("--tree", ".")

        self.assertEqual(result.code, 2)
        self.assertIn("line 6 is not a valid regular expression", result.err)
        self.assertNotIn("secretword", result.err)

    def test_a_range_judges_added_lines_messages_and_identities_of_its_commits_only(self):
        git(self.repo, "checkout", "-q", "main")
        self.write("old.md", "written before the range: quillfeather\n")
        self.commit("base two")
        git(self.repo, "checkout", "-q", "change")
        git(self.repo, "merge", "-q", "main")
        self.write("app.py", "a = 1\nb = 2\nhost = 'box.tail1234.ts.net'\n")
        self.commit("add the app\n\nAsked Bramwell about it.")
        self.write("app.py", "a = 1\nb = 2\n")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.email=old.alias@example.org", "commit", "-q", "-m", "drop the host")
        first, second = git(self.repo, "log", "--format=%H", "-2").split()[::-1]

        result = self.check("--range", "main..change")

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[:4], [
            f"{second[:12]} author: private term #5: CI <[redacted]>",
            f"{second[:12]} committer: private term #5: CI <[redacted]>",
            f"{first[:12]} message:3: private term #3: Asked [redacted] about it.",
            f"{first[:12]} app.py:3: tailscale-host: host = '[redacted]'",
        ])
        self.assertIn("4 lines in 2 commits in main..change name a private detail.", result.out)
        self.assertEqual(self.check("--range", f"change ^{git(self.repo, 'rev-parse', 'main').strip()}").out,
                         result.out.replace("in main..change", "in the range"))

    def test_a_line_added_while_resolving_a_merge_is_judged(self):
        git(self.repo, "checkout", "-q", "main")
        self.write("notes.md", "from main\n")
        self.commit("main moves")
        git(self.repo, "checkout", "-q", "change")
        self.write("app.py", "a = 1\n")
        self.commit("add the app")
        git(self.repo, "merge", "-q", "--no-commit", "--no-ff", "main")
        self.write("app.py", "a = 1\nowner = 'quillfeather'\n")
        self.commit("merge main")
        merge = git(self.repo, "rev-parse", "HEAD").strip()

        result = self.check("--range", "main..change")

        self.assertEqual(result.code, 1)
        self.assertIn(f"{merge[:12]} app.py:2: private term #2: owner = '[redacted]'", result.out)
        self.assertIn("1 lines in 2 commits in main..change name a private detail.", result.out)

    def test_a_long_line_is_cut_to_the_text_around_its_first_match(self):
        self.write("notes.md", "x" * 200 + " quillfeather " + "y" * 200 + "\n")
        self.commit("add notes")

        result = self.check("--tree", ".")

        self.assertEqual(result.out.splitlines()[0],
                         "notes.md:1: private term #2: …" + "x" * 149 + " [redacted] " + "y" * 139 + "…")

    def test_a_binary_file_is_read_as_text_and_its_line_is_not_printed(self):
        with open(os.path.join(self.repo, "take.wav"), "wb") as f:
            f.write(b"RIFF\0\0\0\0WAVE artist=Quillfeather\0\n")
        self.commit("add a recording")

        for source in (("--tree", "."), ("--range", "main..change")):
            with self.subTest(source=source):
                result = self.check(*source)

                self.assertEqual(result.code, 1)
                self.assertIn("take.wav:1: private term #2: (binary line not shown)", result.out)
                self.assertNotIn("RIFF", result.out)

    def test_the_config_of_a_named_revision_decides_what_is_allowed(self):
        self.write(".repo-gates.toml", "[public_text]\nallow = [{ path = 'app.py' }]\n")
        self.write("app.py", "host = 'box.tail1234.ts.net'\n")
        self.commit("allow my own line")

        self.assertEqual(self.check("--range", "main..change").code, 0)
        result = self.check("--range", "main..change", "--config-rev", "main")

        self.assertEqual(result.code, 1)
        self.assertIn("app.py:1: tailscale-host: host = '[redacted]'", result.out)

    def test_a_pull_request_body_on_stdin_is_judged_line_by_line(self):
        result = self.check("--file", "-", stdin="Fixes #3\n\nSee http://127.0.0.1:3200/session/x\n")

        self.assertEqual(result.code, 1)
        self.assertEqual(result.out.splitlines()[0], "stdin:3: loopback-url: See [redacted]/session/x")

        clean = self.check("--file", "-", stdin="Fixes #3\n")
        self.assertEqual((clean.code, clean.out), (0, "No private details in stdin.\n"))

    def test_the_action_fails_a_pull_request_whose_commits_or_body_name_a_private_detail(self):
        self.write("app.py", "host = 'box.tail1234.ts.net'\n")
        self.write(".repo-gates.toml", "[public_text]\nallow = [{ path = 'app.py' }]\n")
        self.commit("add a host")
        with open(os.path.join(ROOT, "public-text", "action.yml")) as f:
            block = f.read().split("      run: |\n", 1)[1]
        script = "\n".join(line[8:] for line in block.splitlines())
        env = {**os.environ, "PYTHONPATH": ROOT, "EVENT_NAME": "pull_request", "RUNNER_TEMP": self.repo,
               "BASE_SHA": git(self.repo, "rev-parse", "main").strip(),
               "HEAD_SHA": git(self.repo, "rev-parse", "change").strip(),
               "PR_TITLE": "Add a host", "PR_BODY": "Asked Bramwell.", "PRIVATE_TERMS": "bramwell"}

        proc = subprocess.run(["bash", "-c", script], cwd=self.repo, env=env, capture_output=True, text=True)

        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("app.py:1: tailscale-host: host = '[redacted]'", proc.stdout)
        self.assertIn("stdin:3: private term #1: Asked [redacted].", proc.stdout)
        self.assertNotIn("Bramwell", proc.stdout)
        self.assertEqual(glob.glob(os.path.join(self.repo, "repo-gates-private-terms*")), [])


class Guard(RepoCase):
    def test_an_added_allow_entry_or_a_removed_pattern_needs_ratchet_loosen(self):
        with self.on_main():
            self.write(".repo-gates.toml", "[public_text.patterns]\ntracker = 'tracker'\n")
        self.write(".repo-gates.toml", "[public_text]\nallow = [{ path = 'docs/*' }]\n")
        self.commit()

        result = self.cli("guard", "--base", "main", "--pr", "5", github=FakeGitHub(prs={5: {"labels": []}}))

        self.assertEqual(result.code, 1)
        self.assertIn("public-text allow added: path docs/*, line any", result.out)
        self.assertIn("public-text pattern removed: tracker", result.out)


if __name__ == "__main__":
    unittest.main()
