# Adopting repo-gates in a sophieships repo

Do every step below in one pull request on the adopting repo, in this order. The
commands assume the repo is checked out at its root and `gh` is authenticated as
`sophieships`. Replace `<repo>` with the repository name and `<sha>` with the pinned
repo-gates commit.

## 0. Before you start

- repo-gates is private. Other private repos of the `sophieships` account can use its
  action because its Actions access setting is "accessible from repositories owned by
  the user". Check it; the answer must be `{"access_level":"user"}`:

  ```sh
  gh api repos/sophieships/repo-gates/actions/permissions/access
  ```

- Pick the pin: the current `main` of repo-gates, as a full 40-character SHA. Never a
  tag or a branch name; the guard refuses anything else.

  ```sh
  git ls-remote https://github.com/sophieships/repo-gates refs/heads/main | cut -f1
  ```

- `uv` must be installed where hooks run (the Mac and sophie-ubuntu both have it). The
  first `uvx` run for a SHA fetches and builds it (about 2 to 4 s); later runs use the
  uv cache (about 0.2 s).

## 1. Add `.repo-gates.toml` at the repository root

```toml
version = "<sha>"
```

The thresholds and the cap are the same in every repo and have no keys here.

- A repo adopting the gates for the first time (portfolio-platform, GitGraph,
  sappho-workspace, berkeley-scene) adds `[size]` with `notice_only = true` for its
  first week. Over-the-block results are then printed without failing, also when the
  approval lookup fails (a missing token scope, for example), so a wrong path class or
  permission shows before it blocks anyone. A follow-up pull request a week later deletes
  the line; that tightens, so it needs no label.
- Allowances, when the repo has them, go in `[file_size.allowances]`, one
  `"path" = bytes` per line.
- Give every file already over the cap a ceiling, so a small change to one does not
  force a split. Commit the rest of the step first, then run, from the repository root:

  ```sh
  uvx --from "git+https://github.com/sophieships/repo-gates@<sha>" repo-gates file-size --ceilings --init
  ```

  It writes `[file_size.ceilings]` with each such file's size plus 4,000 bytes. Every
  added ceiling is a loosening the guard reports, so list them under the limits added
  in step 7. A file may grow up to its ceiling; a ceiling never forces a file to
  shrink.

  CI fails a pull request that leaves a changed file's ceiling more than 8,000 bytes
  above its size, and prints the value to set. Commit the shrink, then run
  `repo-gates file-size --ceilings` without `--init`: it lowers each ceiling to its
  file's size plus 4,000 bytes and drops the ones no longer needed. Lowering needs no
  label. The guard also counts renaming a file onto a path that has a ceiling as
  loosening, so do not leave a ceiling behind for a deleted file. An entry's trailing
  `# ...` comment survives the rewrite; a comment line between entries does not.

## 2. Mark path classes in `.gitattributes`

The size gate counts only production lines. It already treats these as not production:
lockfiles; `tests/`, `test/`, `__tests__/`, `__snapshots__/`, `e2e/`, `*.test.*`,
`*.spec.*`, `*_test.*`, `test_*.py`, `conftest.py`, `*.snap`; `fixtures/`,
`testdata/`; `docs/`, `*.md`, `*.mdx`, `*.rst`; and anything marked `binary`, `-diff`,
`linguist-generated` or `linguist-vendored`.

1. Run the gate on the repo's ten largest recent merges and read the file list under
   each size line:

   ```sh
   SHA=<sha>
   for m in $(git log --first-parent origin/main --format=%H -40 | head -40); do
     git rev-parse -q --verify "$m^2" >/dev/null || continue
     echo "== $(git log -1 --format=%s "$m")"
     uvx --from "git+https://github.com/sophieships/repo-gates@$SHA" repo-gates size --base "$m^1" --head "$m" | head -6
   done
   ```

2. For each listed path that is not hand-written production code, add a rule:
   - written by a tool or script: `path linguist-generated`, with a comment naming the
     command that writes it;
   - copied from upstream: `path linguist-vendored`;
   - test code outside the default paths: `path size-class=test`;
   - data the tests read: `path size-class=fixture`;
   - prose: `path size-class=docs`.

   A path the defaults exempt that is really production code (for example a docs
   site's build scripts under `docs/`) gets `size-class=production`.
3. Do not mark hand-written production code to get a change under the block. Migrations
   are production code.

`-size-cap` takes a file out of the file-size cap only (data files, merged migrations,
append-only contracts); it does not change the size count.

## 3. Add the CI step

Add the action to the workflow that produces the repo's aggregate required check.

```yaml
  repo-gates:
    name: repo-gates
    if: github.event_name == 'pull_request'
    runs-on: <the runs-on expression the repo's other jobs use>
    timeout-minutes: 5
    permissions:
      contents: read
      pull-requests: read
      issues: read
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0
      - uses: sophieships/repo-gates@<sha>
```

- All three permissions are required. A job-level `permissions:` block sets every
  scope it does not name to `none`, and a repository whose default token is "read
  repository contents" (as fermplot and vocal-analyzer are) grants only contents,
  metadata and packages without one. vocal-analyzer PR #945's PR-size step failed with
  HTTP 403 for that reason: its job had no `permissions:` block, so the token had no
  `issues` or `pull-requests` scope, and it fetched `/issues/945/labels`. repo-gates
  reads pull-request labels and closing issues through GraphQL and needs both.
- `fetch-depth: 0`: the gates measure the merge commit against its first parent, and need both parents of that commit.
- Leave `ref:` off the checkout step. On a pull request, actions/checkout checks out
  GitHub's merge commit of main and the pull request, and the action measures that
  commit; it fails when `HEAD` is anything else.
- The step runs guard, file-size and size, in that order, and fails if any failed.
- Instead of a new job, the step may go in an existing job that runs on pull requests
  (fermplot: `detect-changes`, after its checkout). Give that job the three permissions
  above, and put the job's existing condition on the step (fermplot:
  `if: steps.live.outputs.active == 'true' && github.event_name == 'pull_request'`).
- Use the same `<sha>` as `version` in `.repo-gates.toml`. Upgrading repo-gates later
  means changing both in one pull request, and that pull request needs Sophie's
  `ratchet-loosen` label: the guard treats any pin change as new rule code. The new
  version's guard also parses main's config, so first delete any key it no longer
  accepts, in a pull request of its own under the pin main has now. That pull request
  needs `ratchet-loosen` too if it deletes a value tighter than the default.
- Do not add `if:`, `continue-on-error:` or anything else inside the repo-gates step
  after adoption; the guard refuses any edit inside that step without `ratchet-loosen`.
  Settle the step's final form in the adoption pull request.

### The aggregate check

The aggregate job (fermplot: `CI success`) must list the job that runs repo-gates in
its `needs:` and fail when any needed job failed or was cancelled. A repo without one
(vocal-analyzer) adds this job, listing every job in the workflow under `needs:`:

```yaml
  ci-success:
    name: CI success
    needs: [repo-gates, <every other job in this workflow>]
    if: always()
    runs-on: <the runs-on expression the repo's other jobs use>
    timeout-minutes: 5
    permissions:
      contents: read
    steps:
      - name: Fail if any job failed or was cancelled
        if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: |
          echo "::error::One or more CI jobs failed or were cancelled."
          exit 1
```

A skipped job counts as passing, so a path-filtered job does not block unrelated pull
requests.

## 4. Add the pre-commit hook line

In `.githooks/pre-commit`, replace the old `scripts/check_file_size.py --staged` call
with:

```sh
REPO_GATES_CONFIG="$(git rev-parse --show-toplevel)/.repo-gates.toml"
if [ -f "$REPO_GATES_CONFIG" ]; then
  REPO_GATES_SHA=$(sed -n 's/^version *= *"\([0-9a-f]\{40\}\)".*/\1/p' "$REPO_GATES_CONFIG")
  REPO_GATES_PY=$(env -u GIT_DIR -u GIT_INDEX_FILE -u GIT_WORK_TREE uvx -q --from "git+https://github.com/sophieships/repo-gates@$REPO_GATES_SHA" python -c 'import sys; print(sys.executable)') || exit 1
  "$REPO_GATES_PY" -m repo_gates file-size --staged || exit 1
fi
```

Git exports `GIT_DIR` and `GIT_INDEX_FILE` to hooks. uv fetches the pinned commit with
git, and with `GIT_DIR` set it writes to the repository's config (`core.bare = true`)
instead of its cache. So uv runs without them, and repo-gates then runs with them to
read the index.

A checkout of a branch from before the adoption has no `.repo-gates.toml`. The hook
skips the check there, because one `core.hooksPath` can serve several worktrees, and CI
still checks that branch's merge with main.

The repo's existing `make hooks` target (`git config core.hooksPath .githooks`) stays.

## 5. Add the local gate to the Makefile

```make
REPO_GATES_SHA := $(shell sed -n 's/^version *= *"\([0-9a-f]\{40\}\)".*/\1/p' .repo-gates.toml)
REPO_GATES := uvx --from git+https://github.com/sophieships/repo-gates@$(REPO_GATES_SHA) repo-gates
BASE_REF ?= origin/main

.PHONY: gates
gates: ## Guard, file-size cap and PR size against BASE_REF
	@status=0; \
	$(REPO_GATES) guard --base $(BASE_REF) || status=1; \
	$(REPO_GATES) file-size --range $(BASE_REF) HEAD || status=1; \
	$(REPO_GATES) size --base $(BASE_REF) || status=1; \
	exit $$status
```

Like the action, it runs all three checks and fails at the end.

A local run measures the branch against its merge base with `BASE_REF`, so on a branch
behind main it uses the branch's limits; CI measures the merge with main and applies
main's.

Add `gates` to the repo's verify target (vocal-analyzer: `verify:`; fermplot: `ci-pr`
outside GitHub Actions, since its CI runs the action in its own job). Over the block, `size` looks up the
branch's pull request with `gh` for a `size-ok` label on it or on the issue it closes;
open the draft pull request on the first push so that lookup has something to find.

## 6. Delete the old copies in the same pull request

- `scripts/pr_size.py` and `scripts/check_file_size.py`.
- The CI steps that ran them, and any `curl` or `github-script` step that only fetched
  labels for them.
- Their tests, and their entries in any changed-file classifier.
- Mentions in AGENTS.md, Makefile help text and `.gitattributes` comments that name the
  old scripts; point them at `repo-gates` instead.

fermplot only: its metrics ratchet stays. `scripts/metrics_ratchet.py` counts
`repo.over_cap_files` with its own skip list; add `size-cap` to it, so the metric counts
the files the cap checks.

## 7. Labels and the adoption pull request

The adoption pull request sets `version` for the first time and usually adds
`size-class` or generated rules, so the guard refuses
it until Sophie applies `ratchet-loosen`. Say so in the
pull request body, list the rules and limits added, and wait. Agents never apply
`size-ok` or `ratchet-loosen`.

Create both labels if the repo lacks them (creating a label is not applying it):

```sh
gh label create size-ok --repo sophieships/<repo> --color 0E8A16 \
  --description "Sophie approves a change over the size block" 2>/dev/null || true
gh label create ratchet-loosen --repo sophieships/<repo> --color B60205 \
  --description "Sophie approves loosening a size gate" 2>/dev/null || true
```

## 8. Protect `main` with a ruleset

Without one, a direct push or a merge with red CI skips every gate. Check first:

```sh
gh api repos/sophieships/<repo>/rulesets
```

If a ruleset targeting `refs/heads/main` exists (fermplot: `protect_main`), confirm it
has a `pull_request` rule and a `required_status_checks` rule naming the aggregate
check, and change nothing else. Otherwise create one, with `context` set to the
aggregate job's `name:`:

```sh
gh api -X POST repos/sophieships/<repo>/rulesets --input - <<'EOF'
{
  "name": "protect_main",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
  "bypass_actors": [],
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {"type": "pull_request", "parameters": {
      "required_approving_review_count": 0,
      "dismiss_stale_reviews_on_push": false,
      "require_code_owner_review": false,
      "require_last_push_approval": false,
      "required_review_thread_resolution": false,
      "allowed_merge_methods": ["merge", "rebase"]}},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": false,
      "do_not_enforce_on_create": false,
      "required_status_checks": [{"context": "CI success"}]}}
  ]
}
EOF
```

Create the ruleset after the adoption pull request's CI has run once, so the aggregate
check exists, and before merging it.

## 9. Check before you hand off

- The pull request's CI log shows `== repo-gates guard`, `== repo-gates file-size` and
  `== repo-gates size`, each with its result, and the size line.
- `make gates` and a commit through the hook both run locally.
- `git grep -n -e scripts/pr_size -e scripts/check_file_size` finds nothing.
- `gh api repos/sophieships/<repo>/rulesets` lists the ruleset.
