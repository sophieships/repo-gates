"""repo-gates train against GitHub's REST API served from a real repository.

Forge keeps the refs, merges and trees in git, as GitHub does, so a conflict is git's
conflict and "the tree that landed is the tree that was tested" compares git trees.
"""

import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from repo_gates import train_common
from repo_gates.github import ApiError
from repo_gates.gitio import GateError
from tests.helpers import RepoCase, git

RUN_URL = "https://github.com/example/app/actions/runs/{}"


class Forge:
    def __init__(self, repo: str):
        self.repo = repo
        self.pulls: dict[int, dict] = {}
        self.checks: dict[str, list[dict]] = {}
        self.runs: list[dict] = []
        self.dispatches: list[dict] = []
        self.declared_inputs: set[str] | None = None
        self.comments: dict[int, list[str]] = {}
        self.job_logs: dict[int, str] = {}
        self.log_reads: list[int] = []
        self.issue_search: dict[str, list[int]] = {}
        self.searches: list[str] = []
        self.statuses: dict[str, dict] = {}
        self.refused: dict[int, int] = {}  # pull request -> HTTP status of its merge call
        self.recomputing: dict[int, int] = {}  # pull request -> merge calls GitHub answers 405 first
        self.conflicting_heads: set[str] = set()
        self.refused_heads: dict[int, str] = {}  # pull request -> GitHub's 409 for merging its head into a branch
        self.computing: dict[int, int] = {}  # pull request -> reads that answer mergeable: null first
        self.labels_lag = False  # reads still show the labels a call removed
        self.lagging_labels: dict[int, set[str]] = {}
        self.delete_merged_branches = False
        self.protected: set[str] = set()  # branches GitHub never deletes on merge
        self.refused_retarget: set[int] = set()  # pull requests whose base change GitHub refuses
        self.unlisted_polls = 0  # how many listings a new run stays out of
        self.listing_lags = False  # the issue listing still shows merged pull requests
        self.finishing: tuple[int, str] | None = None  # listings until the newest run completes, its conclusion
        self.sleeps = 0
        self.writes: list[tuple[str, str]] = []
        self._clock = 0

    def git(self, *args: str) -> str:
        return git(self.repo, *args).strip()

    def open_pull(self, number: int, branch: str, *, labels=("queue",), check="success", draft=False,
                  base="main", fork=False, author="contributor", body="") -> None:
        self.pulls[number] = {"branch": branch, "labels": set(labels), "draft": draft, "base": base,
                              "author": author, "merged_head": None, "body": body,
                              "repo": "stranger/app" if fork else "example/app"}
        if check:
            self.check(number, check)

    def check(self, number: int, conclusion: str) -> None:
        runs = self.checks.setdefault(self.head(number), [])
        runs.append({"id": sum(len(r) for r in self.checks.values()) + 1, "status": "completed",
                     "conclusion": conclusion})

    def head(self, number: int) -> str:
        pull = self.pulls[number]
        return pull["merged_head"] or self.git("rev-parse", pull["branch"])

    def finish(self, conclusion: str, backend_runner: str | None = "runner-1", *, branch: str | None = None) -> None:
        """Complete the newest run on the selected branch, or the newest run overall."""
        run = next(run for run in reversed(self.runs) if branch is None or run["head_branch"] == branch)
        check = "failure" if branch and conclusion == "cancelled" else conclusion
        jobs = [("Frontend", "success", "runner-2"), ("Backend", conclusion, backend_runner),
                ("CI success", check, "runner-2")]
        run.update(status="completed", conclusion=conclusion, jobs=[
            {"id": 100 * run["id"] + index, "name": name, "conclusion": result, "status": "completed",
             "runner_name": runner}
            for index, (name, result, runner) in enumerate(jobs, 1)
        ])
        self.checks.setdefault(run["head_sha"], []).append(
            {"id": sum(len(r) for r in self.checks.values()) + 1, "status": "completed", "conclusion": check})

    def merge(self, base: str, head: str, message: str) -> str | None:
        """Merge head into the branch base without a checkout; None when base has it."""
        if subprocess.run(["git", "merge-base", "--is-ancestor", head, base], cwd=self.repo, check=False).returncode == 0:
            return None
        merged = subprocess.run(["git", "merge-tree", "--write-tree", base, head], cwd=self.repo,
                                capture_output=True, text=True, check=False)
        if merged.returncode:
            self.conflicting_heads.add(head)
            raise GateError("gh api  failed: gh: Merge conflict (HTTP 409)")
        self._clock += 1
        date = f"2026-11-17T00:00:{self._clock:02d}Z"
        commit = subprocess.run(
            ["git", "commit-tree", merged.stdout.split()[0], "-p", base, "-p", head, "-m", message],
            cwd=self.repo, check=True, capture_output=True, text=True,
            env={"GIT_AUTHOR_NAME": "bot", "GIT_AUTHOR_EMAIL": "bot@example.invalid", "GIT_AUTHOR_DATE": date,
                 "GIT_COMMITTER_NAME": "bot", "GIT_COMMITTER_EMAIL": "bot@example.invalid",
                 "GIT_COMMITTER_DATE": date, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
        ).stdout.strip()
        self.git("update-ref", f"refs/heads/{base}", commit)
        return commit

    def merge_pull(self, number: int, commit_message: str = "") -> None:
        pull = self.pulls[number]
        head = self.head(number)
        self.merge(pull["base"], head, f"Merge pull request #{number}" + (f"\n\n{commit_message}" if commit_message else ""))
        pull["merged_head"] = head
        if self.delete_merged_branches and pull["branch"] not in self.protected:
            self.git("branch", "-D", pull["branch"])
            for child in self.pulls.values():
                if child["base"] == pull["branch"] and not child["merged_head"]:
                    child["base"] = pull["base"]

    def shown_labels(self, number: int) -> set[str]:
        return self.pulls[number]["labels"] | self.lagging_labels.get(number, set())

    def _mergeable(self, number: int, head: str) -> bool | None:
        if self.computing.get(number):
            self.computing[number] -= 1
            return None
        return head not in self.conflicting_heads

    def _pull(self, number: int) -> dict:
        pull = self.pulls[number]
        head = self.head(number)
        return {"number": number, "draft": pull["draft"], "merged": pull["merged_head"] is not None,
                "state": "closed" if pull["merged_head"] else "open", "mergeable": self._mergeable(number, head),
                "user": {"login": pull["author"]}, "body": pull["body"],
                "base": {"ref": pull["base"], "repo": {"full_name": "example/app"}},
                "head": {"sha": head, "ref": pull["branch"], "repo": {"full_name": pull["repo"]}},
                "labels": [{"name": n} for n in sorted(self.shown_labels(number))]}

    def _commit(self, ref: str) -> dict:
        sha, *parents = self.git("rev-list", "--parents", "-n", "1", ref).split()
        return {"sha": sha, "parents": [{"sha": p} for p in parents],
                "commit": {"message": self.git("log", "-1", "--format=%B", sha),
                           "tree": {"sha": self.git("rev-parse", f"{sha}^{{tree}}")}}}

    def __call__(self, *args: str) -> str:
        assert args[:2] == ("api", "--method"), args
        method, endpoint = args[2:4]
        path = "/search/issues" if endpoint == "search/issues" else unquote(
            endpoint.removeprefix("repos/{owner}/{repo}").lstrip("/"))
        fields = dict(a.split("=", 1) for a in args[5::2])
        if method != "GET":
            self.writes.append((method, path))
        response = self._route(method, path, fields)
        return response if isinstance(response, str) else json.dumps(response)

    def _route(self, method: str, path: str, fields: dict):
        parts = path.split("/")
        if path == "":
            return {"default_branch": "main"}
        if parts[0] == "branches":
            return {"protected": path.removeprefix("branches/") in self.protected}
        if path.startswith("git/matching-refs/heads/"):
            prefix = "refs/heads/" + path.removeprefix("git/matching-refs/heads/")
            refs = self.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/")
            return [{"ref": line.split()[0], "object": {"sha": line.split()[1]}}
                    for line in refs.splitlines() if line.startswith(prefix)]
        if path.startswith("git/ref/heads/"):
            return {"object": {"sha": self.git("rev-parse", path.removeprefix("git/ref/heads/"))}}
        if (method, path) == ("POST", "git/refs"):
            if subprocess.run(["git", "show-ref", "--verify", "--quiet", fields["ref"]],
                              cwd=self.repo, check=False).returncode == 0:
                raise GateError("gh: Reference already exists (HTTP 422)")
            self.git("update-ref", fields["ref"], fields["sha"])
            return {}
        if method == "DELETE" and path.startswith("git/refs/heads/"):
            self.git("update-ref", "-d", path.removeprefix("git/"))
            return None
        if (method, path) == ("POST", "merges"):
            for number, message in self.refused_heads.items():
                if fields["head"] == self.head(number):
                    raise GateError(f"gh api  failed: gh: {message} (HTTP 409)")
            sha = self.merge(fields["base"], fields["head"], fields["commit_message"])
            return None if sha is None else {"sha": sha}
        if parts[0] == "statuses":
            self.statuses[parts[1]] = fields
            return {}
        if parts[0] == "commits" and parts[-1] == "check-runs":
            runs = [r for r in self.checks.get(parts[1], []) if fields["check_name"] == "CI success"]
            return {"check_runs": runs}
        if parts[0] == "commits":
            return self._commit(path.removeprefix("commits/"))
        if path == "issues":
            numbers = [n for n, p in self.pulls.items() if fields["labels"] in self.shown_labels(n) and (self.listing_lags or not p["merged_head"])]
            return [{"number": 1}, *({"number": n, "pull_request": {}} for n in numbers)]
        if parts[0] == "pulls" and method == "GET":
            return self._pull(int(parts[1]))
        if parts[0] == "pulls" and method == "PATCH":
            number = int(parts[1])
            if number in self.refused_retarget:
                raise GateError(f"gh: Validation Failed: A pull request already exists for example:pr-{number}. (HTTP 422)")
            self.pulls[number]["base"] = fields["base"]
            return self._pull(number)
        if parts[0] == "pulls" and parts[-1] == "merge":
            number = int(parts[1])
            if number in self.refused:
                raise GateError(f"gh api  failed: gh: Merging is blocked (HTTP {self.refused[number]})")
            if self.recomputing.get(number):
                self.recomputing[number] -= 1
                raise GateError("gh api  failed: gh: Base branch was modified. Review and try the merge again. (HTTP 405)")
            message = fields.pop("commit_message", "")
            assert fields == {"merge_method": "merge", "sha": self.head(number)}, fields
            self.merge_pull(number, message)
            return {"merged": True}
        if parts[0] == "issues" and parts[2] == "labels":
            labels = self.pulls[int(parts[1])]["labels"]
            labels.add(fields["labels[]"]) if method == "POST" else labels.remove(parts[3])
            if method == "DELETE" and self.labels_lag:
                self.lagging_labels.setdefault(int(parts[1]), set()).add(parts[3])
            return []
        if parts[0] == "issues" and parts[2] == "comments":
            if method == "GET":
                return [{"body": body} for body in self.comments.get(int(parts[1]), [])]
            self.comments.setdefault(int(parts[1]), []).append(fields["body"])
            return {}
        if parts[:2] == ["actions", "runs"] and parts[3] == "jobs":
            jobs = self.runs[int(parts[2]) - 1].get("jobs", [])
            start = (int(fields["page"]) - 1) * 100
            return {"jobs": jobs[start:start + 100], "total_count": len(jobs)}
        if parts[:2] == ["actions", "jobs"] and parts[3] == "logs":
            number = int(parts[2])
            self.log_reads.append(number)
            return self.job_logs.get(number, "")
        if path == "/search/issues":
            query = fields["q"]
            self.searches.append(query)
            numbers = self.issue_search.get(query, [])
            start = (int(fields["page"]) - 1) * 100
            return {"items": [{"number": n} for n in numbers[start:start + 100]], "total_count": len(numbers)}
        if path == "actions/workflows/ci.yml/runs":
            assert fields["event"] == "workflow_dispatch"
            if self.finishing:
                left, conclusion = self.finishing
                self.finishing = (left - 1, conclusion) if left > 1 else None
                if left == 1:
                    self.finish(conclusion)
            listed = [r for r in self.runs if r["head_branch"] == fields["branch"] and r["unlisted"] == 0]
            for run in self.runs:
                run["unlisted"] = max(0, run["unlisted"] - 1)
            return {"workflow_runs": listed}
        if path == "actions/workflows/ci.yml/dispatches":
            self.dispatches.append(fields)
            if self.declared_inputs is not None:
                inputs = {key[7:-1] for key in fields if key.startswith("inputs[")}
                if unexpected := inputs - self.declared_inputs:
                    raise GateError(f"gh: Unexpected inputs provided: {json.dumps(sorted(unexpected))} (HTTP 422)")
            number = len(self.runs) + 1
            self.runs.append({"id": number, "head_branch": fields["ref"], "head_sha": self.git("rev-parse", fields["ref"]),
                              "status": "queued", "conclusion": None, "html_url": RUN_URL.format(number),
                              "created_at": "2026-11-17T00:00:00Z",
                              "unlisted": self.unlisted_polls})
            return None
        raise AssertionError(f"unexpected call: {method} {path}")


class Train(RepoCase):
    SEARCH = ("--targeted-input", "test_files")

    def setUp(self):
        super().setUp()
        self.forge = Forge(self.repo)

    def branch(self, name: str, files: dict[str, str], start: str = "main") -> None:
        git(self.repo, "checkout", "-q", "-B", name, start)
        for path, content in files.items():
            self.write(path, content)
        self.commit(name)
        git(self.repo, "checkout", "-q", "change")

    def pull(self, number: int, files: dict[str, str], *, parent: int | None = None, **options) -> None:
        start = "main"
        if parent is not None:
            start = options["base"] = f"pr-{parent}"
        self.branch(f"pr-{number}", files, start)
        self.forge.open_pull(number, f"pr-{number}", **options)

    def advance(self, *extra: str, stacked: bool = True):
        def sleep(_seconds):
            self.forge.sleeps += 1

        with mock.patch("time.sleep", sleep):
            result = self.cli("train", "--workflow", "ci.yml", *extra, *(("--stacked",) if stacked else ()),
                              github=self.forge)
        self.assertEqual(result.code, 0, result.err)
        return result

    def trains(self) -> list[str]:
        return git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/train/").split()

    def files(self, ref: str) -> list[str]:
        return git(self.repo, "ls-tree", "-r", "--name-only", ref).split()

    def sha(self, ref: str) -> str:
        return git(self.repo, "rev-parse", ref).strip()

    def merged(self) -> list[int]:
        return [number for number, pull in self.forge.pulls.items() if pull["merged_head"]]

    def run_branches(self) -> list[str]:
        return [run["head_branch"] for run in self.forge.runs]

    def probe(self, number: int) -> str:
        base = self.forge.runs[0]["head_branch"].removeprefix("train/")
        return f"train/probe/{base}/{number}"

    def finish_probe(self, number: int, conclusion: str, log: str = "", runner: str | None = "runner-1") -> None:
        branch = self.probe(number)
        self.forge.finish(conclusion, runner, branch=branch)
        run = next(run for run in reversed(self.forge.runs) if run["head_branch"] == branch)
        self.forge.job_logs[run["jobs"][1]["id"]] = log

    def red_batch(self, *routing: str, **middle_pull) -> str:
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, **middle_pull)
        self.pull(7, {"seven.txt": "7\n"})
        self.advance(*self.SEARCH, *routing)
        self.forge.finish("failure")
        self.forge.job_logs[102] = self.fixture("train_pytest_failure.txt")
        return self.sha("main")

    def fixture(self, name: str) -> str:
        return (Path(__file__).with_name("fixtures") / name).read_text(encoding="utf-8")

    @contextmanager
    def search_case(self):
        case = Train()
        case.setUp()
        try:
            yield case
        finally:
            case.tearDown()

    def test_ready_pull_requests_ride_one_train_with_one_full_run(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.pull(7, {"seven.txt": "7\n"}, draft=True)
        self.pull(8, {"eight.txt": "8\n"}, check="failure")
        self.pull(9, {"nine.txt": "9\n"})
        self.forge.check(9, "skipped")
        self.pull(10, {"ten.txt": "10\n"}, labels=())
        self.pull(11, {"eleven.txt": "11\n"}, base="release")
        self.pull(12, {"twelve.txt": "12\n"}, check=None)
        self.pull(13, {"thirteen.txt": "13\n"}, fork=True)
        main = self.sha("main")

        result = self.advance()

        self.assertEqual(self.trains(), [f"train/{main}"])
        self.assertEqual(self.files(f"train/{main}"), ["README", "five.txt", "three.txt"])
        self.assertEqual([(r["head_branch"], r["head_sha"]) for r in self.forge.runs],
                         [(f"train/{main}", self.sha(f"train/{main}"))])
        self.assertEqual(self.sha("main"), main)
        self.assertIn("#7 waits: draft", result.out)
        self.assertIn("#8 waits: `CI success` has not passed on its head", result.out)
        self.assertIn("#9 waits: `CI success` has not passed on its head", result.out)
        self.assertIn("#11 waits: its base is release", result.out)
        self.assertIn("#12 waits: `CI success` has not passed on its head", result.out)
        self.assertIn("#13 waits: its branch is in another repository", result.out)
        self.assertNotIn("#10", result.out)

    def test_a_green_stack_lands_parent_first_and_retargets_each_child_before_its_merge(self):
        self.pull(7, {"seven.txt": "7\n"})
        self.pull(3, {"three.txt": "3\n"}, parent=7)
        self.pull(5, {"five.txt": "5\n"}, parent=3)

        result = self.advance()
        train = self.trains()[0]
        self.assertIn(f"Train {train}: #7, #3, #5;", result.out)
        tested = self.sha(f"{train}^{{tree}}")
        self.forge.finish("success")
        self.advance()

        self.assertEqual([write for write in self.forge.writes if write[1].startswith("pulls/")], [
            ("PUT", "pulls/7/merge"), ("PATCH", "pulls/3"), ("PUT", "pulls/3/merge"),
            ("PATCH", "pulls/5"), ("PUT", "pulls/5/merge"),
        ])
        self.assertEqual(self.sha("main^{tree}"), tested)
        self.assertEqual(self.files("main"), ["README", "five.txt", "seven.txt", "three.txt"])
        self.assertEqual(self.run_branches(), [train])

    def test_a_landed_merge_commit_names_the_issues_its_pull_request_closes(self):
        self.pull(3, {"three.txt": "3\n"}, body="Closes #41 and fixes: #42.\nRefs #43. Resolved #41.")
        self.pull(5, {"five.txt": "5\n"}, body="Refs #44; prefixes #45 and closest #46.")

        self.advance()
        self.forge.finish("success")
        self.advance()

        merges = {message.strip().splitlines()[0]: message.strip()
                  for message in self.forge.git("log", "--merges", "--format=%B%x00", "main").split("\0")
                  if message.strip()}
        self.assertEqual(merges["Merge pull request #3"], "Merge pull request #3\n\nCloses #41\nCloses #42")
        self.assertEqual(merges["Merge pull request #5"], "Merge pull request #5")

    def test_a_child_github_retargets_on_branch_deletion_lands_without_a_patch(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.forge.delete_merged_branches = True
        self.advance()
        self.forge.finish("success")

        self.advance()

        self.assertEqual(self.merged(), [3, 5])
        self.assertNotIn(("PATCH", "pulls/5"), self.forge.writes)

    def test_a_refused_retarget_ejects_the_child_and_the_queue_moves_on(self):
        self.forge.refused_retarget = {5}
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.pull(9, {"nine.txt": "9\n"})
        self.advance("--max-batch", "2")
        self.forge.finish("success")

        result = self.advance("--max-batch", "2")

        self.assertEqual(self.merged(), [3])
        self.assertNotIn("queue", self.forge.pulls[5]["labels"])
        self.assertIn("GitHub refused to change its base to `main`", self.forge.comments[5][-1])
        self.assertIn("#5 could not be merged.", result.out)
        self.assertIn({"ref": "main"}, self.forge.dispatches)
        self.assertEqual(self.forge.dispatches[-1], {"ref": self.trains()[0]})
        self.assertIn("nine.txt", self.files(self.trains()[0]))

    def test_without_stacked_a_pull_request_on_a_queued_branch_waits_for_its_base(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)

        result = self.advance(stacked=False)

        self.assertIn("#5 waits: its base is pr-3", result.out)
        self.assertEqual(self.files(self.trains()[0]), ["README", "three.txt"])

    def test_a_fix_based_on_a_protected_release_branch_keeps_its_base(self):
        self.forge.protected = {"release"}
        self.branch("release", {"release.txt": "1.2\n"}, "main")
        self.forge.open_pull(3, "release")
        self.branch("fix", {"fix.txt": "fix\n"}, "release")
        self.forge.open_pull(5, "fix", base="release")

        result = self.advance()
        self.forge.finish("success")
        self.advance()

        self.assertIn("#5 waits: its base is release", result.out)
        self.assertEqual(self.merged(), [3])
        self.assertEqual(self.forge.pulls[5]["base"], "release")
        self.assertNotIn(("PATCH", "pulls/5"), self.forge.writes)

    def test_a_child_whose_parent_has_not_passed_waits_for_it(self):
        self.pull(3, {"three.txt": "3\n"}, check="failure")
        self.pull(5, {"five.txt": "5\n"}, parent=3)

        result = self.advance()

        self.assertIn("#5 waits: parent #3 is not aboard.", result.out)
        self.assertEqual(self.forge.writes, [])
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertIn("#5 queued: waiting for its parent (stacked on #3)", self.advance("--dry-run").out)

    def test_a_child_waits_when_a_conflict_ejects_its_parent(self):
        self.pull(3, {"README": "three\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.branch("main", {"README": "default\n"})

        result = self.advance()

        self.assertIn("#5 waits: parent #3 is not aboard.", result.out)
        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertEqual(self.run_branches(), [])

    def test_a_branch_with_only_a_fork_or_unqueued_head_is_not_a_stacked_base(self):
        self.pull(3, {"three.txt": "3\n"}, fork=True)
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.pull(7, {"seven.txt": "7\n"}, labels=())
        self.pull(9, {"nine.txt": "9\n"}, parent=7)

        result = self.advance()

        self.assertIn("#5 waits: its base is pr-3", result.out)
        self.assertIn("#9 waits: its base is pr-7", result.out)
        self.assertEqual(self.run_branches(), [])

    def test_batch_limit_defers_the_tail_of_a_stack(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.pull(7, {"seven.txt": "7\n"}, parent=5)
        self.forge.delete_merged_branches = True

        result = self.advance("--max-batch", "2")

        self.assertIn(f"Train {self.trains()[0]}: #3, #5;", result.out)
        self.assertIn("#7 waits for the next train with parent #5.", result.out)
        self.forge.finish("success")
        result = self.advance("--max-batch", "2")
        self.assertEqual(self.merged(), [3, 5])
        self.assertIn(f"Train {self.trains()[0]}: #7;", result.out)

    def test_a_priority_child_brings_its_chain_ahead_of_ordinary_pull_requests(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(7, {"seven.txt": "7\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=7, labels=("queue-priority",))

        result = self.advance()

        self.assertIn(f"Train {self.trains()[0]}: #7, #5, #3;", result.out)

    def test_a_suspect_child_rides_with_only_its_ancestors(self):
        self.pull(3, {"three.txt": "3\n"}, labels=("queue-priority",))
        self.pull(7, {"seven.txt": "7\n"})
        self.pull(9, {"nine.txt": "9\n"}, parent=7, labels=("queue", "queue-suspect"))
        self.pull(11, {"eleven.txt": "11\n"}, parent=9)

        result = self.advance()

        self.assertIn(f"Train {self.trains()[0]}: #7, #9;", result.out)

    def test_a_cleared_child_brings_its_ancestors_on_the_cleared_ride(self):
        self.pull(3, {"three.txt": "3\n"}, labels=("queue", "queue-suspect"))
        self.pull(7, {"seven.txt": "7\n"})
        self.pull(9, {"nine.txt": "9\n"}, parent=7, labels=("queue", "queue-cleared"))

        result = self.advance(*self.SEARCH)

        self.assertIn(f"Train {self.trains()[0]}: #7, #9;", result.out)

    def test_a_priority_pull_request_rides_before_older_queued_pull_requests(self):
        self.pull(5, {"five.txt": "5\n"})
        self.pull(3, {"three.txt": "3\n"})
        self.pull(7, {"seven.txt": "7\n"}, labels=("queue-priority",))

        result = self.advance()

        self.assertIn(f"Train {self.trains()[0]}: #7, #3, #5;", result.out)

    def test_a_suspect_rides_alone_ahead_of_a_priority_pull_request(self):
        self.pull(3, {"three.txt": "3\n"}, labels=("queue-priority",))
        self.pull(5, {"five.txt": "5\n"}, labels=("queue", "queue-suspect"))

        result = self.advance()

        self.assertIn(f"Train {self.trains()[0]}: #5;", result.out)

    def test_pull_requests_with_the_configured_priority_label_ride_once_in_number_order(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(8, {"eight.txt": "8\n"}, labels=("urgent",))
        self.pull(5, {"five.txt": "5\n"}, labels=("queue", "urgent"))

        result = self.advance("--priority-label", "urgent", "--max-batch", "2")

        self.assertIn(f"Train {self.trains()[0]}: #5, #8;", result.out)

    def test_a_priority_pull_request_waits_for_its_check_while_others_ride(self):
        self.pull(3, {"three.txt": "3\n"}, labels=("queue-priority",), check="failure")
        self.pull(5, {"five.txt": "5\n"})
        self.pull(7, {"seven.txt": "7\n"})

        result = self.advance()

        self.assertIn("#3 waits: `CI success` has not passed on its head", result.out)
        self.assertIn(f"Train {self.trains()[0]}: #5, #7;", result.out)

    def test_a_batch_with_a_listed_author_requests_hosted_runners(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, author="dependabot[bot]")

        self.advance("--hosted-authors", "another-bot[bot] dependabot[bot]", "--hosted-input", "use_hosted")

        self.assertEqual(self.forge.dispatches, [{"ref": self.trains()[0], "inputs[use_hosted]": "true"}])

    def test_a_listed_author_whose_pull_request_conflicts_does_not_affect_the_batch(self):
        self.pull(3, {"shared.txt": "three\n"})
        self.pull(5, {"shared.txt": "five\n"}, author="dependabot[bot]")

        self.advance("--hosted-authors", "dependabot[bot]", "--hosted-input", "use_hosted")

        self.assertEqual(self.forge.dispatches, [{"ref": self.trains()[0], "inputs[use_hosted]": "false"}])

    def test_redispatch_routes_on_the_assembled_members_even_if_the_queue_changed(self):
        self.pull(3, {"three.txt": "3\n"}, author="dependabot[bot]")
        self.advance()
        train = self.trains()[0]
        self.forge.runs.clear()
        self.forge.pulls[3]["labels"].clear()

        self.advance("--hosted-authors", "dependabot[bot]", "--hosted-input", "use_hosted")

        self.assertEqual(self.forge.dispatches, [{"ref": train}, {"ref": train, "inputs[use_hosted]": "true"}])

    def test_a_train_without_a_run_is_rebuilt_once_main_declares_the_hosted_input(self):
        routing = ("--hosted-authors", "dependabot[bot]", "--hosted-input", "use_hosted")
        workflow = ".github/workflows/ci.yml"
        self.branch("main", {workflow: "on: workflow_dispatch\n"})
        self.pull(3, {"three.txt": "3\n"}, author="dependabot[bot]")
        self.pull(5, {"five.txt": "5\n"})
        route = self.forge._route
        outage = None

        def routed(method, path, fields):
            if outage == (method, path.partition("/train/")[0]):
                raise ApiError("gh: temporary failure (HTTP 503)", 503)
            if path == "actions/workflows/ci.yml/dispatches":
                declared = "use_hosted" in self.forge.git("show", f"{fields['ref']}:{workflow}")
                self.forge.declared_inputs = {"use_hosted"} if declared else set()
            return route(method, path, fields)

        dispatch = ("POST", "actions/workflows/ci.yml/dispatches")
        with mock.patch.object(self.forge, "_route", routed):
            outage = dispatch
            self.assertNotEqual(self.cli("train", "--workflow", "ci.yml", github=self.forge).code, 0)
            stale, = self.trains()
            self.branch("main", {workflow: "on: {workflow_dispatch: {inputs: {use_hosted: {type: boolean}}}}\n"}, "main")
            for outage in (("DELETE", "git/refs/heads"), ("POST", "git/refs"), dispatch):
                result = self.cli("train", "--workflow", "ci.yml", *routing, github=self.forge)
                self.assertNotEqual(result.code, 0)
                self.assertIn("HTTP 503", result.err)
            outage = None
            self.advance(*routing)

        train = f"train/{self.sha('main')}"
        self.assertNotEqual(train, stale)
        self.assertEqual(self.trains(), [train])
        self.assertEqual(self.forge.dispatches, [{"ref": train, "inputs[use_hosted]": "true"}])
        self.forge.finish("success")
        self.advance(*routing)
        self.assertEqual(self.merged(), [3, 5])
        self.assertEqual(self.forge.comments, {})

    def test_a_train_branch_nobody_assembled_is_never_deleted(self):
        self.pull(3, {"three.txt": "3\n"})
        self.branch("train/experiment", {"work.txt": "unmerged\n"})

        result = self.cli("train", "--workflow", "ci.yml", github=self.forge)

        self.assertNotEqual(result.code, 0)
        self.assertIn("train/experiment is not experiment plus the train's merges", result.err)
        self.assertEqual(self.trains(), ["train/experiment"])

    def test_work_pushed_to_a_train_during_recovery_is_kept(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.runs.clear()
        train, = self.trains()
        self.branch("main", {"other.txt": "moved\n"}, "main")
        members = train_common.members

        def push_after_the_check(branch, tip):
            found = members(branch, tip)
            self.branch(train, {"unmerged.txt": "work\n"}, train)
            return found

        with mock.patch.object(train_common, "members", push_after_the_check):
            result = self.cli("train", "--workflow", "ci.yml", github=self.forge)

        self.assertNotEqual(result.code, 0)
        self.assertIn("unmerged.txt", self.files(train))

    def test_a_run_listed_late_keeps_its_train_when_main_moved(self):
        self.pull(3, {"three.txt": "3\n"})
        self.forge.unlisted_polls = train_common.RUN_POLLS + 1
        self.advance()
        train, = self.trains()
        self.branch("main", {"other.txt": "moved\n"}, "main")

        self.advance()

        self.assertEqual(self.trains(), [train])
        self.assertEqual(len(self.forge.dispatches), 1)

    def test_a_hosted_input_the_current_main_lacks_fails_each_call_after_one_dispatch(self):
        self.pull(3, {"three.txt": "3\n"}, author="dependabot[bot]")
        self.forge.declared_inputs = set()
        train = f"train/{self.sha('main')}"

        for calls in (1, 2):
            result = self.cli("train", "--workflow", "ci.yml", "--hosted-authors", "dependabot[bot]",
                              "--hosted-input", "use_hosted", github=self.forge)

            self.assertNotEqual(result.code, 0)
            self.assertIn('Unexpected inputs provided: ["use_hosted"]', result.err)
            self.assertEqual(self.forge.dispatches, [{"ref": train, "inputs[use_hosted]": "true"}] * calls)
            self.assertEqual(self.trains(), [train])
            self.assertEqual(self.forge.pulls[3]["labels"], {"queue"})

    def test_a_dispatch_omits_inputs_unless_both_routing_options_are_set(self):
        self.pull(3, {"three.txt": "3\n"}, author="dependabot[bot]")
        for options in ((), ("--hosted-authors", "dependabot[bot]"), ("--hosted-input", "use_hosted")):
            with self.subTest(options=options):
                self.forge.runs.clear()
                self.advance(*options)
                self.assertEqual(self.forge.dispatches[-1], {"ref": self.trains()[0]})

    def test_a_call_during_the_run_changes_nothing(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.runs[-1]["status"] = "in_progress"
        writes = list(self.forge.writes)

        result = self.advance()

        self.assertEqual(self.forge.writes, writes)
        self.assertIn(f"run {RUN_URL.format(1)} is in_progress", result.out)

    def test_a_green_run_lands_every_member_and_main_is_the_tested_tree(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.advance()
        tested = self.sha(f"{self.trains()[0]}^{{tree}}")
        self.forge.finish("success")

        result = self.advance()

        self.assertEqual(self.merged(), [3, 5])
        self.assertEqual(self.sha("main^{tree}"), tested)
        self.assertEqual(self.trains(), [])
        self.assertEqual(len(self.forge.runs), 1)
        self.assertIn(f"Landed #3, #5 on main: the tree run {RUN_URL.format(1)} tested.", result.out)
        self.assertEqual(self.forge.statuses, {self.sha("main"): {
            "state": "success", "context": "merge train", "target_url": RUN_URL.format(1),
            "description": "The merge train's run passed on this tree (#3, #5).",
        }})

    def test_a_pull_request_queued_during_the_run_rides_the_next_train(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.pull(6, {"six.txt": "6\n"})
        self.advance()
        self.assertEqual(len(self.forge.runs), 1)
        self.forge.finish("success")

        self.advance()

        self.assertEqual(self.merged(), [3])
        self.assertEqual(self.trains(), [f"train/{self.sha('main')}"])
        self.assertEqual(self.files(self.trains()[0]), ["README", "six.txt", "three.txt"])
        self.assertEqual(len(self.forge.runs), 2)

    def test_the_train_takes_no_more_than_max_batch(self):
        for number in (3, 4, 5):
            self.pull(number, {f"{number}.txt": "x\n"})

        self.advance("--max-batch", "2")

        self.assertEqual(self.files(self.trains()[0]), ["3.txt", "4.txt", "README"])

    def test_a_red_train_of_several_retests_each_member_alone(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.advance()
        main = self.sha("main")
        self.forge.finish("failure")

        self.advance()

        self.assertEqual(self.sha("main"), main)
        self.assertEqual(self.forge.pulls[3]["labels"], {"queue", "queue-suspect"})
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue", "queue-suspect"})
        self.assertIn(f"run with #3, #5 failed: {RUN_URL.format(1)}", self.forge.comments[5][0])
        self.assertEqual(self.files(self.trains()[0]), ["README", "three.txt"])
        self.assertEqual(len(self.forge.runs), 2)
        self.assertEqual(self.trains(), [f"train/{main}"])

    def test_a_red_batch_whose_jobs_name_failing_tests_probes_each_member_alone(self):
        base = self.red_batch()

        self.advance(*self.SEARCH)

        self.assertEqual(self.trains(), [f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5",
                                         f"train/probe/{base}/7"])
        self.assertEqual(self.sha("main"), base)
        self.assertEqual(self.forge.log_reads, [102, 103])
        self.assertEqual(self.forge.dispatches, [
            {"ref": f"train/{base}"},
            {"ref": f"train/probe/{base}/3", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]'},
            {"ref": f"train/probe/{base}/5", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]'},
            {"ref": f"train/probe/{base}/7", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]'},
        ])
        for number, branch, file in ((3, f"train/probe/{base}/3", "three.txt"),
                                     (5, f"train/probe/{base}/5", "five.txt"),
                                     (7, f"train/probe/{base}/7", "seven.txt")):
            with self.subTest(number=number):
                self.assertEqual(self.files(branch), ["README", file])
                self.assertEqual(self.sha(f"{branch}^1"), base)
                self.assertEqual(self.sha(f"{branch}^2"), self.sha(f"pr-{number}"))
                self.assertEqual(self.forge.git("log", "-1", "--format=%B", branch),
                                 f"Probe pull request #{number} for the merge train\n\n"
                                 'Run: 1\nTest files: ["tests/test_cart.py", "tests/test_stock.py"]')
                self.assertEqual(self.forge.pulls[number]["labels"], {"queue"})
                body, = self.forge.comments[number]
                self.assertTrue(body.endswith("<!-- repo-gates: train run 1 -->"))

    def test_a_failed_parent_probe_leaves_descendants_queued_even_if_they_finished_first(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.pull(7, {"seven.txt": "7\n"}, parent=5)
        self.advance(*self.SEARCH)
        self.forge.finish("failure")
        self.forge.job_logs[102] = self.fixture("train_pytest_failure.txt")
        self.advance(*self.SEARCH)
        failure = self.fixture("train_probe_pytest_failure.txt")
        self.finish_probe(5, "failure", failure)
        self.finish_probe(7, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertEqual(self.forge.pulls[7]["labels"], {"queue"})
        self.finish_probe(3, "failure", failure)
        result = self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue", "queue-suspect"})
        self.assertEqual(self.forge.pulls[7]["labels"], {"queue", "queue-suspect"})
        self.assertIn("removed this pull request from the queue", self.forge.comments[3][-1])
        self.assertIn("undecided", result.out)
        for number in (5, 7):
            self.assertIn("ancestor #3 failed its probe", self.forge.comments[number][-1])
        self.assertEqual(self.trains(), [])

    def test_failing_files_from_two_jobs_share_one_list(self):
        base = self.red_batch()
        self.forge.runs[0]["jobs"][0]["conclusion"] = "failure"
        self.forge.job_logs[101] = self.fixture("train_vitest_failure.txt")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.dispatches[-1], {
            "ref": f"train/probe/{base}/7",
            "inputs[test_files]": '["src/cart/cart.test.tsx", "tests/test_cart.py", "tests/test_stock.py"]',
        })

    def test_the_member_whose_probe_fails_leaves_and_the_rest_land_after_one_full_run(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.finish_probe(5, "failure", self.fixture("train_probe_pytest_failure.txt"))
        self.finish_probe(3, "success")
        self.finish_probe(7, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[5]["labels"], set())
        self.assertIn(RUN_URL.format(3), self.forge.comments[5][-1])
        self.assertIn(RUN_URL.format(1), self.forge.comments[5][-1])
        self.assertTrue(self.forge.comments[5][-1].endswith("<!-- repo-gates: probe for train run 1 -->"))
        self.assertEqual(self.forge.pulls[3]["labels"], {"queue", "queue-cleared"})
        self.assertEqual(self.forge.pulls[7]["labels"], {"queue", "queue-cleared"})
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "seven.txt", "three.txt"])
        self.assertEqual(self.forge.dispatches[-1], {"ref": f"train/{base}"})
        self.assertEqual(len(self.forge.dispatches), 5)
        self.assertEqual(self.merged(), [])
        tested = self.sha(f"train/{base}^{{tree}}")
        self.forge.finish("success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.merged(), [3, 7])
        self.assertEqual(self.sha("main^{tree}"), tested)
        self.assertEqual(self.trains(), [])

    def test_each_member_whose_probe_fails_leaves_the_queue(self):
        for all_fail in (False, True):
            with self.subTest(all_fail=all_fail), self.search_case() as case:
                base = case.red_batch()
                case.advance(*case.SEARCH)
                if all_fail:
                    case.pull(9, {"nine.txt": "9\n"})
                log = case.fixture("train_probe_pytest_failure.txt")
                case.finish_probe(3, "failure", log)
                case.finish_probe(5, "failure" if all_fail else "success", log)
                case.finish_probe(7, "failure", log)

                case.advance(*case.SEARCH)

                for number, url in ((3, RUN_URL.format(2)),
                                    (7, RUN_URL.format(4))):
                    self.assertEqual(case.forge.pulls[number]["labels"], set())
                    self.assertIn(url, case.forge.comments[number][-1])
                self.assertEqual(case.trains(), [f"train/{base}"])
                if all_fail:
                    self.assertEqual(case.forge.pulls[5]["labels"], set())
                    self.assertIn(RUN_URL.format(3), case.forge.comments[5][-1])
                    self.assertEqual(case.files(f"train/{base}"), ["README", "nine.txt"])
                else:
                    self.assertEqual(case.forge.pulls[5]["labels"], {"queue", "queue-cleared"})
                    self.assertEqual(case.files(f"train/{base}"), ["README", "five.txt"])

    def test_when_every_probe_passes_the_batch_runs_once_more_and_lands(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        for number in (3, 5, 7):
            self.finish_probe(number, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "five.txt", "seven.txt", "three.txt"])
        self.assertEqual(self.forge.dispatches[-1], {"ref": f"train/{base}"})
        self.forge.finish("success")
        self.advance(*self.SEARCH)

        self.assertEqual(self.merged(), [3, 5, 7])
        self.assertEqual(len(self.forge.runs), 5)

    def test_when_the_cleared_batch_fails_again_each_member_rides_alone(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        for number in (3, 5, 7):
            self.finish_probe(number, "success")
        self.advance(*self.SEARCH)
        self.forge.finish("failure")
        self.forge.job_logs[502] = self.fixture("train_pytest_failure.txt")

        self.advance(*self.SEARCH)

        for number in (3, 5, 7):
            self.assertEqual(self.forge.pulls[number]["labels"], {"queue", "queue-suspect"})
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "three.txt"])
        self.assertEqual(self.forge.dispatches[4:], [{"ref": f"train/{base}"}, {"ref": f"train/{base}"}])

    def test_a_red_batch_whose_failures_are_not_all_named_rides_alone_as_before(self):
        for problem in ("unnamed", "lint", "expired", "too many files", "too many jobs"):
            with self.subTest(problem=problem), self.search_case() as case:
                base = case.red_batch()
                if problem == "unnamed":
                    case.forge.job_logs[102] = "Backend tests did not start.\n"
                elif problem == "lint":
                    case.forge.runs[0]["jobs"][0]["conclusion"] = "failure"
                    case.forge.job_logs[101] = "Lint failed.\n"
                elif problem == "too many files":
                    case.forge.job_logs[102] = "\n".join(f"FAILED tests/test_item_{i}.py::test_item" for i in range(21))
                elif problem == "too many jobs":
                    case.forge.runs[0]["jobs"].extend(
                        {"id": i, "name": f"Tests {i}", "conclusion": "failure", "runner_name": "runner"}
                        for i in range(104, 113))
                    case.forge.job_logs.update({i: "FAILED tests/test_cart.py::test_total" for i in range(104, 113)})
                route = case.forge._route

                def expired_log(method, path, fields):
                    if problem == "expired" and path == "actions/jobs/102/logs":
                        raise ApiError("gh: log expired (HTTP 410)", 410)
                    return route(method, path, fields)

                with mock.patch.object(case.forge, "_route", expired_log):
                    case.advance(*case.SEARCH)

                for number in (3, 5, 7):
                    self.assertEqual(case.forge.pulls[number]["labels"], {"queue", "queue-suspect"})
                self.assertEqual(case.trains(), [f"train/{base}"])
                self.assertEqual(case.files(f"train/{base}"), ["README", "three.txt"])
                self.assertEqual(case.forge.dispatches, [{"ref": f"train/{base}"}, {"ref": f"train/{base}"}])

    def test_a_workflow_that_refuses_the_input_sends_each_member_to_a_solo_ride(self):
        base = self.red_batch()
        self.forge.declared_inputs = {"use_hosted"}

        self.advance(*self.SEARCH)

        for number in (3, 5, 7):
            self.assertEqual(self.forge.pulls[number]["labels"], {"queue", "queue-suspect"})
            self.assertIn('Unexpected inputs provided: ["test_files"]', self.forge.comments[number][-1])
            self.assertTrue(self.forge.comments[number][-1].endswith("<!-- repo-gates: probe for train run 1 -->"))
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "three.txt"])
        self.assertEqual(self.run_branches(), [f"train/{base}", f"train/{base}"])

    def test_a_probe_that_got_no_runner_or_was_cancelled_runs_once_more_then_rides_alone(self):
        for conclusion, runner in (("cancelled", "runner-1"), ("failure", None)):
            with self.subTest(conclusion=conclusion), self.search_case() as case:
                base = case.red_batch()
                case.advance(*case.SEARCH)
                case.finish_probe(3, "success")
                case.finish_probe(5, conclusion, runner=runner)
                case.finish_probe(7, "success")
                case.forge.unlisted_polls = 2

                case.advance(*case.SEARCH)

                self.assertEqual(case.forge.sleeps, 2)
                self.assertEqual(case.forge.pulls[5]["labels"], {"queue"})
                self.assertEqual(len(case.forge.comments[5]), 1)
                self.assertEqual(case.forge.dispatches[-1], {
                    "ref": f"train/probe/{base}/5", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]',
                })
                self.assertEqual(case.forge.runs[2]["head_sha"], case.forge.runs[4]["head_sha"])
                case.finish_probe(5, conclusion, runner=runner)

                case.advance(*case.SEARCH)

                self.assertEqual(case.forge.pulls[5]["labels"], {"queue", "queue-suspect"})
                self.assertEqual(len(case.forge.comments[5]), 2)
                self.assertIn(RUN_URL.format(3), case.forge.comments[5][-1])
                self.assertIn(RUN_URL.format(5), case.forge.comments[5][-1])
                self.assertEqual(case.forge.pulls[3]["labels"], {"queue", "queue-cleared"})
                self.assertEqual(case.forge.pulls[7]["labels"], {"queue", "queue-cleared"})
                self.assertEqual(case.files(f"train/{base}"), ["README", "seven.txt", "three.txt"])
                self.assertEqual(case.run_branches(), [
                    f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5", f"train/probe/{base}/7",
                    f"train/probe/{base}/5", f"train/{base}",
                ])

    def test_a_probe_that_fails_outside_its_files_sends_the_member_to_a_solo_ride(self):
        for log in ("The database never became ready.\n",
                    "FAILED tests/test_checkout.py::test_order\n",
                    "[gw0] [100%] FAILED tests/test_cart.py::test_total\n"):
            with self.subTest(log=log), self.search_case() as case:
                case.red_batch()
                case.advance(*case.SEARCH)
                case.finish_probe(3, "success")
                case.finish_probe(5, "failure", log)
                case.finish_probe(7, "success")

                case.advance(*case.SEARCH)

                self.assertEqual(case.forge.pulls[5]["labels"], {"queue", "queue-suspect"})
                self.assertIn("did not establish a failure in a named file", case.forge.comments[5][-1])
                self.assertTrue(case.forge.comments[5][-1].endswith("<!-- repo-gates: probe for train run 1 -->"))

    def test_a_call_during_the_search_writes_nothing_and_assembles_no_train(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.pull(9, {"nine.txt": "9\n"}, labels=("queue-priority",))
        writes, reads = list(self.forge.writes), list(self.forge.log_reads)

        result = self.advance(*self.SEARCH)

        self.assertEqual(self.forge.writes, writes)
        self.assertEqual(self.forge.log_reads, reads)
        self.assertEqual(self.trains(), [f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5",
                                         f"train/probe/{base}/7"])
        self.assertIn(f"Probe train/probe/{base}/3: pending; {RUN_URL.format(2)} is queued.",
                      result.out)
        self.assertIn(f"Probe train/probe/{base}/5: pending; {RUN_URL.format(3)} is queued.",
                      result.out)
        self.assertIn(f"Probe train/probe/{base}/7: pending; {RUN_URL.format(4)} is queued.",
                      result.out)

    def test_main_moving_during_the_search_keeps_the_verdicts_and_the_cleared_ride_on_the_new_main(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.branch("main", {"direct.txt": "direct\n"})
        new_base = self.sha("main")
        self.finish_probe(3, "success")
        self.finish_probe(5, "failure", self.fixture("train_probe_pytest_failure.txt"))
        self.finish_probe(7, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[5]["labels"], set())
        self.assertEqual(self.trains(), [f"train/{new_base}"])
        self.assertEqual(self.files(f"train/{new_base}"), ["README", "direct.txt", "seven.txt", "three.txt"])
        self.assertEqual(self.run_branches(), [
            f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5", f"train/probe/{base}/7",
            f"train/{new_base}",
        ])

    def test_a_member_pushed_during_the_search_gets_no_verdict_and_rides_later(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.branch("pr-5", {"five.txt": "new head\n"}, start="pr-5")
        self.forge.check(5, "success")
        self.finish_probe(3, "success")
        self.finish_probe(5, "failure", self.fixture("train_probe_pytest_failure.txt"))
        self.finish_probe(7, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        body, = self.forge.comments[5]
        self.assertTrue(body.endswith("<!-- repo-gates: train run 1 -->"))
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "seven.txt", "three.txt"])
        self.forge.finish("success")

        self.advance(*self.SEARCH)

        new_base = self.sha("main")
        self.assertEqual(self.merged(), [3, 7])
        self.assertEqual(self.trains(), [f"train/{new_base}"])
        self.assertEqual(self.forge.dispatches[-1], {"ref": f"train/{new_base}"})
        self.assertEqual(self.forge.git("show", f"train/{new_base}:five.txt"), "new head")

    def test_a_cleared_member_pushed_during_the_search_loses_its_clearance(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.finish_probe(3, "success")
        self.advance(*self.SEARCH)
        self.assertEqual(self.forge.pulls[3]["labels"], {"queue", "queue-cleared"})
        self.branch("pr-3", {"three.txt": "new head\n"}, start="pr-3")
        self.forge.check(3, "success")
        self.finish_probe(5, "failure", self.fixture("train_probe_pytest_failure.txt"))
        self.finish_probe(7, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[3]["labels"], {"queue"})
        self.assertEqual(self.forge.pulls[7]["labels"], {"queue", "queue-cleared"})
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "seven.txt"])

    def test_a_cleared_member_pushed_during_its_full_run_loses_its_clearance(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.finish_probe(3, "success")
        self.finish_probe(5, "failure", self.fixture("train_probe_pytest_failure.txt"))
        self.finish_probe(7, "success")
        self.advance(*self.SEARCH)
        self.assertEqual(self.files(f"train/{base}"), ["README", "seven.txt", "three.txt"])
        self.branch("pr-3", {"three.txt": "new head\n"}, start="pr-3")
        self.forge.check(3, "success")
        self.forge.finish("success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.merged(), [])
        self.assertEqual(self.forge.pulls[3]["labels"], {"queue"})
        self.assertEqual(self.files(f"train/{base}"), ["README", "seven.txt"])

    def test_a_log_outage_after_the_search_started_is_read_again_by_the_next_call(self):
        base = self.red_batch()
        route = self.forge._route

        def refused_merge(method, path, fields):
            if (method, path) == ("POST", "merges") and fields["base"] == f"train/probe/{base}/3":
                raise ApiError("gh: temporary failure (HTTP 503)", 503)
            return route(method, path, fields)

        def log_outage(method, path, fields):
            if path == "actions/jobs/102/logs":
                raise ApiError("gh: bad gateway (HTTP 502)", 502)
            return route(method, path, fields)

        for failure in (refused_merge, log_outage):
            with mock.patch.object(self.forge, "_route", failure):
                result = self.cli("train", "--workflow", "ci.yml", *self.SEARCH, github=self.forge)
            self.assertNotEqual(result.code, 0)
        self.assertEqual([self.forge.pulls[n]["labels"] for n in (3, 5, 7)], [{"queue"}] * 3)

        self.advance(*self.SEARCH)

        self.assertEqual(self.run_branches(), [
            f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5", f"train/probe/{base}/7",
        ])
        self.assertEqual([self.forge.pulls[n]["labels"] for n in (3, 5, 7)], [{"queue"}] * 3)

    def test_a_call_that_died_while_making_probes_is_finished_by_the_next(self):
        base = self.red_batch()
        self.forge.issue_search['repo:example/app is:issue is:open in:title,body "tests/test_cart.py"'] = [41]
        route = self.forge._route

        def refused_merge(method, path, fields):
            if (method, path) == ("POST", "merges") and fields["base"] == f"train/probe/{base}/5":
                raise ApiError("gh: temporary failure (HTTP 503)", 503)
            return route(method, path, fields)

        with mock.patch.object(self.forge, "_route", refused_merge):
            result = self.cli("train", "--workflow", "ci.yml", *self.SEARCH, github=self.forge)
        self.assertNotEqual(result.code, 0)
        self.assertEqual(self.sha(f"train/probe/{base}/5"), base)
        self.assertEqual(self.trains(), [f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5"])
        self.forge.job_logs.clear()

        self.advance(*self.SEARCH)

        self.assertEqual(self.run_branches(), [
            f"train/{base}", f"train/probe/{base}/3", f"train/probe/{base}/5", f"train/probe/{base}/7",
        ])
        self.assertEqual(self.forge.dispatches[-1], {
            "ref": f"train/probe/{base}/7", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]',
        })
        self.assertEqual(self.files(f"train/probe/{base}/5"), ["README", "five.txt"])
        for number in (3, 5, 7, 41):
            body, = self.forge.comments[number]
            self.assertTrue(body.endswith("<!-- repo-gates: train run 1 -->"))

    def test_a_start_comment_preserves_the_search_before_the_first_probe_ref_exists(self):
        base = self.red_batch()
        route = self.forge._route

        def refused_create(method, path, fields):
            if (method, path) == ("POST", "git/refs") and fields["ref"] == f"refs/heads/train/probe/{base}/3":
                raise ApiError("gh: temporary failure (HTTP 503)", 503)
            return route(method, path, fields)

        with mock.patch.object(self.forge, "_route", refused_create):
            result = self.cli("train", "--workflow", "ci.yml", *self.SEARCH, github=self.forge)
        self.assertNotEqual(result.code, 0)
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.forge.merge_pull(5)
        self.forge.merge_pull(7)

        self.advance(*self.SEARCH)

        self.assertEqual(self.trains(), [f"train/{base}", f"train/probe/{base}/3"])
        self.assertEqual(self.forge.dispatches[-1], {
            "ref": f"train/probe/{base}/3", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]',
        })
        body, = self.forge.comments[3]
        self.assertTrue(body.endswith("<!-- repo-gates: train run 1 -->"))
        self.assertEqual(self.forge.pulls[3]["labels"], {"queue"})
        self.assertNotIn(5, self.forge.comments)
        self.assertNotIn(7, self.forge.comments)

    def test_a_probe_from_an_earlier_run_is_replaced_before_it_can_decide_a_member(self):
        base = self.red_batch()
        self.forge.git("branch", f"train/probe/{base}/3", base)
        stale = self.forge.merge(f"train/probe/{base}/3", self.sha("pr-7"),
                                 'Probe pull request #3 for the merge train\n\n'
                                 'Run: 99\nTest files: ["tests/test_other.py"]')

        self.advance(*self.SEARCH)

        self.assertNotEqual(self.sha(f"train/probe/{base}/3"), stale)
        self.assertEqual(self.files(f"train/probe/{base}/3"), ["README", "three.txt"])
        self.assertEqual(self.forge.dispatches[1], {
            "ref": f"train/probe/{base}/3", "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]',
        })

    def test_a_call_that_died_after_labeling_a_member_finishes_the_verdict_comment(self):
        self.red_batch()
        self.advance(*self.SEARCH)
        self.finish_probe(3, "success")
        route = self.forge._route

        def refused_comment(method, path, fields):
            if (method, path) == ("POST", "issues/3/comments"):
                raise ApiError("gh: temporary failure (HTTP 503)", 503)
            return route(method, path, fields)

        with mock.patch.object(self.forge, "_route", refused_comment):
            result = self.cli("train", "--workflow", "ci.yml", *self.SEARCH, github=self.forge)
        self.assertNotEqual(result.code, 0)
        self.assertEqual(self.forge.pulls[3]["labels"], {"queue", "queue-cleared"})
        self.assertEqual(len(self.forge.comments[3]), 1)

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.writes.count(("POST", "issues/3/labels")), 1)
        self.assertEqual(len(self.forge.comments[3]), 2)
        self.assertTrue(self.forge.comments[3][-1].endswith("<!-- repo-gates: probe for train run 1 -->"))

    def test_a_call_that_died_after_the_verdicts_is_finished_by_the_next(self):
        for target in ("train", "probe"):
            with self.subTest(target=target), self.search_case() as case:
                base = case.red_batch()
                case.advance(*case.SEARCH)
                for number in (3, 5, 7):
                    case.finish_probe(number, "success")
                route = case.forge._route
                refused = f"git/refs/heads/train/{base}" if target == "train" else f"git/refs/heads/train/probe/{base}/5"

                def refused_delete(method, path, fields):
                    if (method, path) == ("DELETE", refused):
                        raise ApiError("gh: temporary failure (HTTP 503)", 503)
                    return route(method, path, fields)

                with mock.patch.object(case.forge, "_route", refused_delete):
                    result = case.cli("train", "--workflow", "ci.yml", *case.SEARCH, github=case.forge)
                self.assertNotEqual(result.code, 0)
                verdict_writes = [write for write in case.forge.writes if write[1].startswith("issues/")]

                case.advance(*case.SEARCH)

                self.assertEqual([write for write in case.forge.writes if write[1].startswith("issues/")],
                                 verdict_writes)
                for number in (3, 5, 7):
                    self.assertEqual(case.forge.pulls[number]["labels"], {"queue", "queue-cleared"})
                    self.assertEqual(len(case.forge.comments[number]), 2)
                    self.assertTrue(case.forge.comments[number][-1].endswith("<!-- repo-gates: probe for train run 1 -->"))
                self.assertEqual(case.trains(), [f"train/{base}"])
                self.assertEqual(case.files(f"train/{base}"), ["README", "five.txt", "seven.txt", "three.txt"])
                self.assertEqual(case.forge.dispatches[-1], {"ref": f"train/{base}"})

    def test_a_member_ejected_and_queued_again_during_the_search_is_not_judged_again(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.finish_probe(5, "failure", self.fixture("train_probe_pytest_failure.txt"))
        self.advance(*self.SEARCH)
        self.assertEqual(self.forge.pulls[5]["labels"], set())
        self.forge.pulls[5]["labels"].add("queue")
        self.finish_probe(3, "success")
        self.finish_probe(7, "success")

        self.advance(*self.SEARCH)

        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertEqual(len(self.forge.comments[5]), 2)
        self.assertTrue(self.forge.comments[5][-1].endswith("<!-- repo-gates: probe for train run 1 -->"))
        self.assertEqual(self.trains(), [f"train/{base}"])
        self.assertEqual(self.files(f"train/{base}"), ["README", "seven.txt", "three.txt"])
        self.forge.finish("success")

        self.advance(*self.SEARCH)

        new_base = self.sha("main")
        self.assertEqual(self.files(f"train/{new_base}"), ["README", "five.txt", "seven.txt", "three.txt"])
        self.assertEqual(self.forge.dispatches[-1], {"ref": f"train/{new_base}"})

    def test_probe_dispatches_route_a_listed_author_to_hosted_runners(self):
        routing = ("--hosted-authors", "listed-author", "--hosted-input", "use_hosted")
        base = self.red_batch(*routing, author="listed-author")

        self.advance(*self.SEARCH, *routing)

        self.assertEqual(self.forge.dispatches, [
            {"ref": f"train/{base}", "inputs[use_hosted]": "true"},
            {"ref": f"train/probe/{base}/3", "inputs[use_hosted]": "false",
             "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]'},
            {"ref": f"train/probe/{base}/5", "inputs[use_hosted]": "true",
             "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]'},
            {"ref": f"train/probe/{base}/7", "inputs[use_hosted]": "false",
             "inputs[test_files]": '["tests/test_cart.py", "tests/test_stock.py"]'},
        ])

    def test_a_dry_run_describes_the_search_and_changes_nothing(self):
        base = self.red_batch()
        self.advance(*self.SEARCH)
        self.finish_probe(5, "success")
        self.forge.runs[2].update(status="in_progress", conclusion=None)
        self.advance(*self.SEARCH)
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue", "queue-cleared"})
        writes = list(self.forge.writes)

        result = self.advance(*self.SEARCH, "--dry-run")

        self.assertEqual(self.forge.writes, writes)
        self.assertIn(f"Probe train/probe/{base}/3: run {RUN_URL.format(2)} queued.", result.out)
        self.assertIn(f"Probe train/probe/{base}/5: run {RUN_URL.format(3)} in_progress.",
                      result.out)
        self.assertIn(f"Probe train/probe/{base}/7: run {RUN_URL.format(4)} queued.", result.out)

    def test_the_targeted_and_hosted_inputs_must_have_different_names(self):
        result = self.cli("train", "--workflow", "ci.yml", "--hosted-input", "test_files", *self.SEARCH,
                          github=self.forge)

        self.assertEqual(result.code, 2)
        self.assertIn("--targeted-input and --hosted-input must name different inputs", result.err)
        self.assertEqual(self.forge.writes, [])

    def test_a_failed_run_comments_once_on_each_issue_naming_its_failing_tests(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.job_logs[101] = "FAILED tests/test_successful_job.py::test_ignored\n"
        fixture = Path(__file__).with_name("fixtures") / "train_pytest_failure.txt"
        self.forge.job_logs[102] = fixture.read_text(encoding="utf-8")
        self.forge.job_logs[103] = (
            "2026-11-17T00:01:04.8734299Z FAILED tests/test_cart.py::test_coupon - AssertionError\n"
            "2026-11-17T00:01:06.8759431Z \x1b[31mFAIL\x1b[0m web/cart.test.ts > cart > applies a coupon\n"
            "2026-11-17T00:01:07.2453079Z \x1b[41m\x1b[1m FAIL \x1b[22m\x1b[49m \x1b[30m\x1b[45m dom \x1b[49m\x1b[39m "
            "web/stock.test.ts\x1b[2m > \x1b[22mstock\x1b[2m > \x1b[22mcounts\n"
            "2026-11-17T00:01:08.8776271Z   ✘  1 [chromium] › e2e/cart.spec.ts:15:3 › opens cart (5.0s)\n"
        )
        query = 'repo:example/app is:issue is:open in:title,body "{}"'
        self.forge.issue_search = {
            query.format("tests/test_cart.py::test_total"): [41, 42],
            query.format("tests/test_cart.py"): [41],
            query.format("web/cart.test.ts"): [42],
            query.format("web/stock.test.ts"): [44],
            query.format("e2e/cart.spec.ts"): [43],
        }

        self.advance()

        self.assertEqual(self.forge.log_reads, [102, 103])
        self.assertEqual(self.forge.searches, [query.format(test_id) for test_id in (
            "tests/test_cart.py::test_total", "tests/test_cart.py::test_coupon", "tests/test_cart.py",
            "tests/test_stock.py::test_stock", "tests/test_stock.py", "web/cart.test.ts", "web/stock.test.ts",
            "e2e/cart.spec.ts",
        )])
        self.assertEqual(self.forge.comments.keys(), {3, 5, 41, 42, 43, 44})
        for number, expected in {
            41: ["tests/test_cart.py::test_total[discounted item]", "tests/test_cart.py::test_coupon"],
            42: ["tests/test_cart.py::test_total[discounted item]", "web/cart.test.ts"],
            43: ["e2e/cart.spec.ts"],
            44: ["web/stock.test.ts"],
        }.items():
            with self.subTest(issue=number):
                body, = self.forge.comments[number]
                self.assertIn("#3, #5", body)
                self.assertIn(RUN_URL.format(1), body)
                for test_id in expected:
                    self.assertEqual(body.count(test_id), 1)
                self.assertNotIn("test_stock", body)
                self.assertNotIn("test_empty_cart", body)

    def test_unavailable_job_logs_do_not_stop_ejection_or_reporting_other_jobs(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.job_logs[103] = "FAILED tests/test_cart.py::test_coupon - AssertionError\n"
        self.forge.issue_search['repo:example/app is:issue is:open in:title,body "tests/test_cart.py::test_coupon"'] = [41]
        route = self.forge._route

        def expired_log(method, path, fields):
            if path == "actions/jobs/102/logs":
                self.assertEqual(self.forge.pulls[3]["labels"], set())
                raise ApiError("gh: log expired (HTTP 410)\nAdditional detail", 410)
            return route(method, path, fields)

        with mock.patch.object(self.forge, "_route", expired_log):
            result = self.advance()

        self.assertEqual(self.trains(), [])
        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertIn("failed with this pull request alone on the train", self.forge.comments[3][0])
        self.assertIn("tests/test_cart.py::test_coupon", self.forge.comments[41][0])
        self.assertIn("Could not read logs for job 102: gh: log expired (HTTP 410)", result.out.splitlines())
        self.assertNotIn("Additional detail", result.out)

    def test_an_issue_search_error_does_not_stop_the_train_or_other_searches(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.job_logs[102] = "FAIL web/cart.test.ts > cart\nFAIL web/stock.test.ts > stock\n"
        self.forge.issue_search['repo:example/app is:issue is:open in:title,body "web/stock.test.ts"'] = [41]
        route = self.forge._route

        def unavailable_search(method, path, fields):
            if path == "/search/issues" and '"web/cart.test.ts"' in fields["q"]:
                raise ApiError("gh: search unavailable (HTTP 503)", 503)
            return route(method, path, fields)

        with mock.patch.object(self.forge, "_route", unavailable_search):
            result = self.advance()

        self.assertEqual(self.trains(), [])
        self.assertIn("web/stock.test.ts", self.forge.comments[41][0])
        self.assertIn("Could not search for web/cart.test.ts: gh: search unavailable (HTTP 503)", result.out.splitlines())

    def test_resettling_the_run_does_not_repeat_the_issue_comment(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.job_logs[102] = "FAILED tests/test_cart.py::test_coupon - AssertionError\n"
        self.forge.issue_search['repo:example/app is:issue is:open in:title,body "tests/test_cart.py::test_coupon"'] = [41]
        route = self.forge._route

        def refused_delete(method, path, fields):
            if method == "DELETE" and path.startswith("git/refs/heads/train/"):
                raise ApiError("gh: temporary failure (HTTP 503)", 503)
            return route(method, path, fields)

        with mock.patch.object(self.forge, "_route", refused_delete):
            result = self.cli("train", "--workflow", "ci.yml", github=self.forge)
        self.assertNotEqual(result.code, 0)
        self.advance()

        self.assertEqual(self.trains(), [])
        body, = self.forge.comments[41]
        self.assertIn("tests/test_cart.py::test_coupon", body)

    def test_reporting_limits_failed_job_reads_and_issue_searches(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.runs[-1]["jobs"] = [
            {"id": number, "name": "Check", "conclusion": "success" if number <= 200 else "failure",
             "runner_name": "runner-1"}
            for number in range(101, 212)
        ]
        self.forge.job_logs[201] = "\n".join(f"FAILED tests/test_cart_{i}.py::test_total" for i in range(1, 12))

        self.advance()

        self.assertEqual(self.forge.log_reads, [201, 202, 203, 204, 205, 206, 207, 208, 209, 210])
        self.assertEqual(len(self.forge.searches), 20)
        self.assertTrue(self.forge.searches[-1].endswith('"tests/test_cart_10.py"'))
        self.assertEqual(self.forge.comments.keys(), {3})

    def test_reporting_limits_distinct_ids_even_when_they_share_one_search(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.job_logs[102] = "\n".join(f"FAILED tests/test_cart.py::test_total[case-{i}]" for i in range(1, 22))
        self.forge.issue_search['repo:example/app is:issue is:open in:title,body "tests/test_cart.py::test_total"'] = [41]

        self.advance()

        body, = self.forge.comments[41]
        self.assertEqual(body.count("tests/test_cart.py::test_total["), 20)
        self.assertIn("tests/test_cart.py::test_total[case-20]", body)
        self.assertNotIn("tests/test_cart.py::test_total[case-21]", body)
        self.assertEqual(len(self.forge.searches), 1)

    def test_later_failed_jobs_are_read_after_the_issue_report_limit(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.forge.runs[-1]["jobs"][0]["conclusion"] = "failure"
        self.forge.job_logs[101] = (
            "FAILED tests/test_cart.py::test_total[case-01]\n"
            "FAILED tests/test_cart.py::test_total[case-02]\n"
            "FAILED tests/test_cart.py::test_total[case-03]\n"
            "FAILED tests/test_cart.py::test_total[case-04]\n"
            "FAILED tests/test_cart.py::test_total[case-05]\n"
            "FAILED tests/test_cart.py::test_total[case-06]\n"
            "FAILED tests/test_cart.py::test_total[case-07]\n"
            "FAILED tests/test_cart.py::test_total[case-08]\n"
            "FAILED tests/test_cart.py::test_total[case-09]\n"
            "FAILED tests/test_cart.py::test_total[case-10]\n"
            "FAILED tests/test_cart.py::test_total[case-11]\n"
            "FAILED tests/test_cart.py::test_total[case-12]\n"
            "FAILED tests/test_cart.py::test_total[case-13]\n"
            "FAILED tests/test_cart.py::test_total[case-14]\n"
            "FAILED tests/test_cart.py::test_total[case-15]\n"
            "FAILED tests/test_cart.py::test_total[case-16]\n"
            "FAILED tests/test_cart.py::test_total[case-17]\n"
            "FAILED tests/test_cart.py::test_total[case-18]\n"
            "FAILED tests/test_cart.py::test_total[case-19]\n"
            "FAILED tests/test_cart.py::test_total[case-20]\n"
            "FAILED tests/test_cart.py::test_total[case-21]\n"
        )
        self.forge.job_logs[102] = "FAILED tests/test_stock.py::test_stock\n"

        self.advance()

        self.assertEqual(self.forge.log_reads, [101, 102, 103])

    def test_the_member_that_fails_alone_leaves_the_queue_and_the_other_lands(self):
        self.pull(3, {"three.txt": "3\n"}, labels=("queue", "queue-priority"))
        self.pull(5, {"five.txt": "5\n"})
        self.advance()
        self.forge.finish("failure")
        self.advance()
        self.forge.finish("failure")

        self.advance()

        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertIn(f"failed with this pull request alone on the train: {RUN_URL.format(2)}",
                      self.forge.comments[3][-1])
        self.assertEqual(self.files(self.trains()[0]), ["README", "five.txt"])

        self.forge.finish("success")
        self.advance()

        self.assertEqual(self.merged(), [5])
        self.assertEqual(self.files("main"), ["README", "five.txt"])

    def test_a_conflict_with_main_leaves_the_queue_and_a_conflict_with_a_member_waits(self):
        self.pull(3, {"README": "three\n"})
        self.pull(4, {"shared.txt": "four\n"})
        self.pull(5, {"shared.txt": "five\n"})
        self.branch("main", {"README": "main\n"})

        result = self.advance()

        self.assertEqual(self.files(self.trains()[0]), ["README", "shared.txt"])
        self.assertEqual(git(self.repo, "show", f"{self.trains()[0]}:shared.txt"), "four\n")
        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertIn("it conflicts with `main` (GitHub answered: Merge conflict (HTTP 409)).",
                      self.forge.comments[3][0])
        self.assertIn("#3 conflicts with main (Merge conflict (HTTP 409)).", result.out)
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertNotIn(5, self.forge.comments)
        self.assertIn("GitHub refused to merge #5 after #4 (Merge conflict (HTTP 409)); it waits for the next train.",
                      result.out)

    def test_a_409_for_a_mergeable_pull_request_is_not_reported_as_a_conflict(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.forge.refused_heads[3] = "Merge refused"

        result = self.advance()

        self.assertEqual(self.forge.comments, {3: [
            "The merge train removed this pull request from the queue: GitHub reports that it can merge into `main`, "
            "but the train's token could not create the merge (GitHub answered: Merge refused (HTTP 409)).\n\n"
            "Add the `queue` label again when that is resolved."]})
        self.assertNotIn("conflict", result.out)
        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertEqual(self.files(self.trains()[0]), ["README", "five.txt"])

    def test_a_409_waits_for_github_to_compute_whether_the_pull_request_conflicts(self):
        self.pull(3, {"README": "three\n"})
        self.branch("main", {"README": "main\n"})
        self.forge.computing[3] = 3  # the queue's read, then two after the 409

        self.advance()

        self.assertEqual(self.forge.sleeps, 2)
        body, = self.forge.comments[3]
        self.assertIn("it conflicts with `main` (GitHub answered: Merge conflict (HTTP 409)).", body)

    def test_a_409_github_never_explains_is_reported_as_undetermined(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.forge.refused_heads[3] = "Merge refused"
        self.forge.computing[3] = 100

        self.advance()

        body, = self.forge.comments[3]
        self.assertIn("GitHub refused to merge it into the train (GitHub answered: Merge refused (HTTP 409)) and did "
                      "not report whether it conflicts with `main`.", body)
        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertEqual(self.files(self.trains()[0]), ["README", "five.txt"])

    def test_a_409_behind_another_member_waits_even_when_the_pull_request_is_mergeable(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.forge.refused_heads[5] = "Merge refused"

        result = self.advance()

        self.assertIn("GitHub refused to merge #5 after #3 (Merge refused (HTTP 409)); it waits for the next train.",
                      result.out)
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertEqual(self.forge.comments, {})

    def test_a_pull_request_fixed_while_github_checks_its_conflict_stays_queued(self):
        self.pull(3, {"README": "three\n"})
        self.branch("main", {"README": "main\n"})
        self.forge.computing[3] = 2
        read = self.forge._mergeable

        def push_the_fix(number, head):
            answer = read(number, head)
            if answer is None and head in self.forge.conflicting_heads:
                self.branch("pr-3", {"three.txt": "3\n"}, "main")
                self.forge.check(3, "success")
            return answer

        with mock.patch.object(self.forge, "_mergeable", push_the_fix):
            result = self.advance()

        self.assertIn("#3 changed while GitHub checked it; it waits for the next call.", result.out)
        self.assertEqual(self.forge.comments, {})
        self.advance()
        self.assertEqual(self.files(self.trains()[0]), ["README", "three.txt"])

    def test_a_second_train_does_not_merge_a_pull_request_the_first_one_ejected(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        train, = self.trains()
        git(self.repo, "branch", "-m", train, "unlisted")
        self.branch("main", {})  # another commit with the same tree
        self.advance()
        git(self.repo, "branch", "-m", "unlisted", train)
        settled_first, settled_second = self.trains()
        self.forge.finish("failure", branch=settled_first)
        self.forge.finish("success", branch=settled_second)
        self.forge.labels_lag = True

        self.advance()

        self.assertEqual(len(self.forge.comments[3]), 1)
        self.assertEqual(self.merged(), [])

    def test_an_ejected_pull_request_whose_labels_still_show_is_passed_over_until_it_is_queued_again(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.forge.refused_heads[3] = "Merge refused"
        self.forge.labels_lag = True

        self.advance("--max-batch", "1")

        self.assertEqual(len(self.forge.comments[3]), 1)
        self.assertEqual(self.files(self.trains()[0]), ["README", "five.txt"])

        self.forge.finish("success")
        self.forge.labels_lag = False
        self.forge.lagging_labels.clear()
        self.forge.refused_heads.clear()
        self.forge.pulls[3]["labels"].add("queue")
        self.advance("--max-batch", "1")

        self.assertEqual(self.merged(), [5])
        self.assertEqual(self.files(self.trains()[0]), ["README", "five.txt", "three.txt"])
        self.assertEqual(len(self.forge.comments[3]), 1)

    def test_a_child_stays_queued_when_its_ejected_parents_labels_still_show(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, parent=3)
        self.pull(9, {"nine.txt": "9\n"})
        self.forge.refused_heads[3] = "Merge refused"
        self.forge.labels_lag = True

        result = self.advance("--max-batch", "2")

        self.assertIn("#5 waits: its base is pr-3", result.out)
        self.assertEqual(self.forge.pulls[5]["labels"], {"queue"})
        self.assertEqual({number: len(bodies) for number, bodies in self.forge.comments.items()}, {3: 1})
        self.assertEqual(self.files(self.trains()[0]), ["README", "nine.txt"])

    def test_a_pull_request_ejected_after_its_run_does_not_ride_again_while_its_labels_still_show(self):
        for outcome in ("red run", "refused landing"):
            with self.subTest(outcome=outcome), self.search_case() as case:
                case.pull(3, {"three.txt": "3\n"})
                case.pull(5, {"five.txt": "5\n"})
                case.advance("--max-batch", "1")
                case.forge.finish("failure" if outcome == "red run" else "success")
                case.forge.refused[3] = 405
                case.forge.labels_lag = True

                case.advance("--max-batch", "1")

                self.assertEqual(len(case.forge.comments[3]), 1)
                self.assertEqual(case.files(case.trains()[0]), ["README", "five.txt"])
                self.assertEqual(len(case.forge.runs), 2)

    def test_a_pull_request_alone_on_two_red_trains_is_ejected_once(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("failure")
        self.branch("main", {"direct.txt": "direct\n"})
        second = f"train/{self.sha('main')}"
        self.forge.git("branch", second, "main")
        self.forge.merge(second, self.sha("pr-3"), "Merge pull request #3 into the merge train")
        self.forge._route("POST", "actions/workflows/ci.yml/dispatches", {"ref": second})
        self.forge.finish("failure")

        self.advance()

        self.assertEqual(self.trains(), [])
        self.assertEqual(len(self.forge.comments[3]), 1)

    def test_main_moving_during_the_run_rebuilds_the_train_on_the_new_main(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.branch("main", {"direct.txt": "d\n"})
        self.forge.finish("success")

        result = self.advance()

        self.assertEqual(self.merged(), [])
        self.assertEqual(self.trains(), [f"train/{self.sha('main')}"])
        self.assertEqual(self.files(self.trains()[0]), ["README", "direct.txt", "three.txt"])
        self.assertEqual(self.run_branches(), [self.forge.runs[0]["head_branch"], self.trains()[0]])
        self.assertIn("`main` moved while the train ran. #3 stays queued for the next train.", result.out)

    def test_a_member_pushed_during_the_run_does_not_land(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.advance()
        self.branch("pr-3", {"three.txt": "changed\n"}, start="pr-3")
        self.forge.finish("success")

        result = self.advance()

        self.assertEqual(self.merged(), [])
        self.assertIn("#3 changed while the train ran.", result.out)
        self.assertEqual(self.files(self.trains()[0]), ["README", "five.txt"])

    def test_a_cancelled_run_keeps_the_members_and_starts_another(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("cancelled")

        self.advance()

        self.assertEqual(self.forge.pulls[3]["labels"], {"queue"})
        self.assertNotIn(3, self.forge.comments)
        self.assertEqual([run["status"] for run in self.forge.runs], ["completed", "queued"])
        self.assertEqual(self.files(self.trains()[0]), ["README", "three.txt"])

    def test_a_run_whose_failed_job_got_no_runner_keeps_the_member_and_starts_another(self):
        self.pull(3, {"three.txt": "3\n"}, author="dependabot[bot]")
        routing = ("--hosted-authors", "dependabot[bot]", "--hosted-input", "use_hosted")
        self.advance(*routing)
        self.forge.finish("failure", backend_runner=None)

        result = self.advance(*routing)

        self.assertEqual(self.forge.pulls[3]["labels"], {"queue"})
        self.assertNotIn(3, self.forge.comments)
        self.assertEqual([run["status"] for run in self.forge.runs], ["completed", "queued"])
        self.assertEqual(self.forge.dispatches, [
            {"ref": self.trains()[0], "inputs[use_hosted]": "true"},
            {"ref": self.trains()[0], "inputs[use_hosted]": "true"},
        ])
        self.assertIn(f"No runner picked up the failed jobs of {RUN_URL.format(1)}; #3 stays queued.", result.out)

    def test_a_run_that_failed_only_after_its_check_passed_lands(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        tested = self.sha(f"{self.trains()[0]}^{{tree}}")
        self.forge.finish("success")
        self.forge.runs[-1]["conclusion"] = "failure"
        self.forge.runs[-1]["jobs"].append({"name": "Advance the train", "conclusion": "failure", "runner_name": "runner-2"})

        result = self.advance()

        self.assertEqual(self.merged(), [3])
        self.assertEqual(self.sha("main^{tree}"), tested)
        self.assertNotIn(3, self.forge.comments)
        self.assertEqual(self.trains(), [])
        self.assertIn(f"Run {RUN_URL.format(1)} is failure, but `CI success` passed on the train's tip.", result.out)
        self.assertIn(f"Landed #3 on main: the tree run {RUN_URL.format(1)} tested.", result.out)

    def test_a_call_that_died_between_two_merges_is_finished_by_the_next(self):
        self.pull(3, {"three.txt": "3\n"}, labels=("queue", "queue-priority"))
        self.pull(5, {"five.txt": "5\n"}, labels=("queue-priority", "reviewed"))
        self.advance()
        tested = self.sha(f"{self.trains()[0]}^{{tree}}")
        self.forge.finish("success")
        self.forge.merge_pull(3)

        self.advance()

        self.assertEqual(self.merged(), [3, 5])
        self.assertEqual(self.forge.pulls[3]["labels"], set())
        self.assertEqual(self.forge.pulls[5]["labels"], {"reviewed"})
        self.assertEqual(self.sha("main^{tree}"), tested)
        self.assertEqual(self.trains(), [])
        self.assertEqual(len(self.forge.runs), 1)

    def test_a_merge_refused_after_a_landing_starts_a_full_run_on_main(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"}, author="dependabot[bot]")
        routing = ("--hosted-authors", "dependabot[bot]", "--hosted-input", "use_hosted")
        self.advance(*routing)
        train = self.trains()[0]
        self.forge.finish("success")
        self.forge.refused[5] = 405

        self.advance(*routing)

        self.assertEqual(self.merged(), [3])
        self.assertEqual(self.forge.pulls[5]["labels"], set())
        self.assertIn("GitHub refused the merge", self.forge.comments[5][0])
        self.assertIn("Merging is blocked (HTTP 405)", self.forge.comments[5][0])
        self.assertEqual(self.run_branches(), [train, "main"])
        self.assertEqual(self.forge.dispatches[-1], {"ref": "main", "inputs[use_hosted]": "false"})
        self.assertEqual(self.forge.statuses, {})
        self.assertEqual(self.trains(), [])

    def test_partial_landing_requests_hosted_recovery_for_a_listed_author_that_landed(self):
        self.pull(3, {"three.txt": "3\n"}, author="dependabot[bot]")
        self.pull(5, {"five.txt": "5\n"})
        routing = ("--hosted-authors", "dependabot[bot]", "--hosted-input", "use_hosted")
        self.advance(*routing)
        self.forge.finish("success")
        self.forge.refused[5] = 405

        self.advance(*routing)

        self.assertEqual(self.merged(), [3])
        self.assertEqual(self.forge.dispatches[-1], {"ref": "main", "inputs[use_hosted]": "true"})

    def test_a_merge_github_is_not_ready_for_is_tried_again(self):
        self.pull(3, {"three.txt": "3\n"})
        self.pull(5, {"five.txt": "5\n"})
        self.advance()
        self.forge.finish("success")
        self.forge.recomputing[5] = 2

        self.advance()

        self.assertEqual(self.merged(), [3, 5])
        self.assertEqual(self.forge.sleeps, 2)
        self.assertNotIn(5, self.forge.comments)
        self.assertEqual(len(self.forge.runs), 1)

    def test_a_landed_pull_request_the_listing_still_shows_is_left_alone(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finish("success")
        self.forge.listing_lags = True

        self.advance()

        self.assertEqual(self.merged(), [3])
        self.assertNotIn(3, self.forge.comments)
        self.assertEqual(self.trains(), [])

    def test_a_call_told_to_wait_lands_the_run_that_completes_meanwhile(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finishing = (3, "success")

        self.advance("--wait", "120")

        self.assertEqual(self.merged(), [3])
        self.assertEqual(self.forge.sleeps, 2)

    def test_a_call_stops_waiting_after_the_seconds_it_was_given(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.forge.finishing = (50, "success")

        result = self.advance("--wait", "10")

        self.assertEqual(self.merged(), [])
        self.assertEqual(self.forge.sleeps, 2)
        self.assertIn(f"run {RUN_URL.format(1)} is queued", result.out)

    def test_a_run_that_is_listed_late_is_not_dispatched_twice(self):
        self.pull(3, {"three.txt": "3\n"})
        self.forge.unlisted_polls = 2

        self.advance()
        self.advance()

        self.assertEqual(len(self.forge.runs), 1)
        self.assertEqual(self.forge.sleeps, 2)

    def test_a_dry_run_prints_the_train_and_the_queue_and_changes_nothing(self):
        self.pull(3, {"three.txt": "3\n"})
        self.advance()
        self.pull(5, {"five.txt": "5\n"})
        self.pull(7, {"seven.txt": "7\n"}, draft=True)
        writes = list(self.forge.writes)

        result = self.advance("--dry-run")

        self.assertEqual(self.forge.writes, writes)
        self.assertIn(f"Train {self.trains()[0]}: #3; run {RUN_URL.format(1)} queued.", result.out)
        self.assertIn("#5 queued: ready", result.out)
        self.assertIn("#7 queued: draft", result.out)
