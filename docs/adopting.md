# Adopting repo-gates

Do steps 1 to 9 in one pull request on the adopting repo, in this order. The commands
assume the repo is checked out at its root and `gh` is authenticated as an account that
can create labels and rulesets in it. Replace `<owner>/<repo>` with the repository and
`<sha>` with the pinned repo-gates commit. Step 10, the public-text check, can come in
the same pull request or later.

## 0. Before you start

- Pick the pin: the current `main` of repo-gates, as a full 40-character SHA. Never a
  tag or a branch name; the guard refuses anything else.

  ```sh
  git ls-remote https://github.com/sophieships/repo-gates refs/heads/main | cut -f1
  ```

- `uv` must be installed on every machine where the hooks run. The first `uvx` run for a SHA fetches and builds it (about 2 to 4 s); later runs use the
  uv cache (about 0.2 s).

## 1. Add `.repo-gates.toml` at the repository root

```toml
version = "<sha>"
```

The thresholds and the cap are the same in every repo and have no keys here.

- A repo adopting the gates for the first time adds `[size]` with `notice_only = true`
  for its first week. Over-the-block results are then printed without failing, also when the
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
  repository contents" grants only contents, metadata and packages without one; such a
  job's label lookup fails with HTTP 403. repo-gates reads pull-request labels and
  closing issues through GraphQL and needs both.
- `fetch-depth: 0`: the gates measure the merge commit against its first parent, and need both parents of that commit.
- Leave `ref:` off the checkout step. On a pull request, actions/checkout checks out
  GitHub's merge commit of main and the pull request, and the action measures that
  commit; it fails when `HEAD` is anything else.
- The step runs guard, file-size and size, in that order, and fails if any failed.
- Instead of a new job, the step may go in an existing job that runs on pull requests,
  after its checkout. Give that job the three permissions above, and put the job's
  existing condition on the step, for example
  `if: steps.live.outputs.active == 'true' && github.event_name == 'pull_request'`.
- Use the same `<sha>` as `version` in `.repo-gates.toml`. Upgrading repo-gates later
  means changing both in one pull request, and that pull request needs the
  `ratchet-loosen` label: the guard treats any pin change as new rule code. The new
  version's guard also parses main's config, so first delete any key it no longer
  accepts, in a pull request of its own under the pin main has now. That pull request
  needs `ratchet-loosen` too if it deletes a value tighter than the default.
- Do not add `if:`, `continue-on-error:` or anything else inside the repo-gates step
  after adoption; the guard refuses any edit inside that step without `ratchet-loosen`.
  Settle the step's final form in the adoption pull request.

### The aggregate check

The aggregate job (for example `CI success`) must list the job that runs repo-gates in
its `needs:` and fail when any needed job failed or was cancelled. A repo without one
adds this job, listing every job in the workflow under `needs:`:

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

Add `gates` to the repo's local verify target, such as `verify:`. Over the block, `size` looks up the
branch's pull request with `gh` for a `size-ok` label on it or on the issue it closes;
open the draft pull request on the first push so that lookup has something to find.

## 6. Delete the old copies in the same pull request

- `scripts/pr_size.py` and `scripts/check_file_size.py`.
- The CI steps that ran them, and any `curl` or `github-script` step that only fetched
  labels for them.
- Their tests, and their entries in any changed-file classifier.
- Mentions in AGENTS.md, Makefile help text and `.gitattributes` comments that name the
  old scripts; point them at `repo-gates` instead.

## 7. Labels and the adoption pull request

The adoption pull request sets `version` for the first time and usually adds
`size-class` or generated rules, so the guard refuses
it until the owner applies `ratchet-loosen`. Say so in the
pull request body, list the rules and limits added, and wait. Agents never apply
`size-ok` or `ratchet-loosen`.

Create both labels if the repo lacks them (creating a label is not applying it):

```sh
gh label create size-ok --repo <owner>/<repo> --color 0E8A16 \
  --description "The owner approves a change over the size block" 2>/dev/null || true
gh label create ratchet-loosen --repo <owner>/<repo> --color B60205 \
  --description "The owner approves loosening a size gate" 2>/dev/null || true
```

## 8. Protect `main` with a ruleset

Without one, a direct push or a merge with red CI skips every gate. Check first:

```sh
gh api repos/<owner>/<repo>/rulesets
```

If a ruleset targeting `refs/heads/main` exists, confirm it
has a `pull_request` rule and a `required_status_checks` rule naming the aggregate
check, and change nothing else. Otherwise create one, with `context` set to the
aggregate job's `name:`:

```sh
gh api -X POST repos/<owner>/<repo>/rulesets --input - <<'EOF'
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
- `gh api repos/<owner>/<repo>/rulesets` lists the ruleset.

## 10. The public-text check

For a repository that is public, or will be, `repo-gates public-text` keeps private
details out of its files, its history and its pull requests. The README lists what it
matches.

1. Write your private terms (a former name, handle or email, host names) to
   `~/.config/repo-gates/private-terms` on each machine you commit from, one per line,
   and make it readable only by you (`chmod 600`). Never commit it. A line starting with
   `re:` is a regular expression; other lines match ignoring case.
2. Scan the whole tree and the whole history once, before the repository goes public:

   ```sh
   RG="uvx --from git+https://github.com/sophieships/repo-gates@<sha> repo-gates"
   $RG public-text --tree . --require-terms
   $RG public-text --range HEAD --require-terms
   ```

   Fix the tree in a pull request. A history finding stays readable once the
   repository is public, unless the history is rewritten.
3. Add the pre-push hook, `.githooks/pre-push`. Git passes it one line per pushed ref:
   local ref, local SHA, remote ref, remote SHA. It checks the commits the remote does
   not have yet:

   ```sh
   #!/bin/sh
   REPO_GATES_SHA=$(sed -n 's/^version *= *"\([0-9a-f]\{40\}\)".*/\1/p' "$(git rev-parse --show-toplevel)/.repo-gates.toml")
   REPO_GATES_PY=$(env -u GIT_DIR -u GIT_INDEX_FILE -u GIT_WORK_TREE uvx -q --from "git+https://github.com/sophieships/repo-gates@$REPO_GATES_SHA" python -c 'import sys; print(sys.executable)' </dev/null) || exit 1
   zero=0000000000000000000000000000000000000000
   while read -r local_ref local_sha remote_ref remote_sha; do
     [ "$local_sha" = "$zero" ] && continue   # a deleted ref pushes no commits
     if [ "$remote_sha" = "$zero" ]; then
       # A new branch: the commits no remote-tracking branch has.
       range="$local_sha $(git for-each-ref --format='^%(objectname)' refs/remotes)"
     else
       range="$remote_sha..$local_sha"
     fi
     "$REPO_GATES_PY" -m repo_gates public-text --require-terms --range "$range" </dev/null || exit 1
   done
   ```

   `--range` takes a revision range (`A..B`) or revisions separated by spaces
   (`B ^A1 ^A2`), as `git log` does. Point git at the hook with the repo's existing
   `make hooks` target (`git config core.hooksPath .githooks`).
4. Add the CI job. It needs the pull request's commits, so check out with
   `fetch-depth: 0`:

   ```yaml
     public-text:
       name: Public text
       if: github.event_name == 'pull_request'
       runs-on: <the runs-on expression the repo's other jobs use>
       timeout-minutes: 5
       permissions:
         contents: read
       steps:
         - uses: actions/checkout@v6
           with:
             fetch-depth: 0
         - uses: sophieships/repo-gates/public-text@<sha>
           with:
             private-terms: ${{ secrets.PRIVATE_TERMS }}
   ```

   Store the terms file's contents as the repository secret `PRIVATE_TERMS`
   (`gh secret set PRIVATE_TERMS < ~/.config/repo-gates/private-terms`). GitHub masks a
   secret's value in logs, and a finding names a term only by its line number. Without
   the secret, or on a pull request from a fork, which gets no secrets, the step runs
   the built-in patterns only. List the job in the aggregate check's `needs:`.
5. For a line a pattern fails that is right as written, such as a README's link to a
   local development server, add an entry under `[public_text] allow` in
   `.repo-gates.toml`. Adding one needs `ratchet-loosen`. No entry allows a private term.

## A weekly CI time audit

A repo that holds its CI jobs to time budgets adds this in a pull request of its own,
after the size gates are adopted. `repo-gates ci-audit` (see the README) reads the
recent runs of one workflow and fails when a job's median work time is over its budget
or the workflow's p95 host slot wait is over its budget in `[ci_budget]`.

GitHub-hosted jobs are excluded by default (`include_hosted = false`). Set
`include_hosted = true` under `[ci_budget]` to count them in the audit and in the
job budgets written by `--update`.

1. Write the first budgets. With at least `min_runs` (10) runs of every job in the
   window, from the repository root:

   ```sh
   SHA=<sha>
   GH_REPO=<owner>/<repo> uvx --from "git+https://github.com/sophieships/repo-gates@$SHA" \
     repo-gates ci-audit --workflow ci.yml --runs 150 --event pull_request --update
   ```

   It writes `[ci_budget.jobs."ci.yml"]` with each job's median setup + run seconds
   times 1.25, rounded up, with a minimum of 1 s. It also writes a `"ci.yml"` entry
   under `[ci_budget.slot_wait_p95]` with p95 host slot wait seconds times 1.25,
   rounded up. Below the job table, the report gives the number of jobs that waited on the
   runner host and the p50 and p95 across all counted jobs, with 0 s for each job
   without a matching annotation. A missing workflow entry leaves the line
   informational. Add `min_runs` or `setup_patterns` under `[ci_budget]` to
   change the defaults.
2. Add the workflow, `.github/workflows/ci-audit.yml`:

   ```yaml
   name: CI time audit
   on:
     schedule:
       - cron: "17 6 * * 1"   # Mondays 06:17 UTC
     workflow_dispatch:
   permissions:
     actions: read
     checks: read
     contents: read
     issues: write
   jobs:
     ci-audit:
       name: CI time audit
       runs-on: <the runs-on expression the repo's light jobs use>
       timeout-minutes: 10
       steps:
         - uses: actions/checkout@v6
         - uses: sophieships/repo-gates/ci-audit@<sha>
           with:
             workflow: ci.yml
   ```

   The job only calls the API, so the repo's lightest runner is enough. `runs` (150), `event` (`pull_request`) and `issue-title` (`CI over budget`) take
   those defaults; set `event: ""` to audit every event. Use the same `<sha>` as
   `version`. The checkout gives the audit the committed `.repo-gates.toml`.
3. When the audit fails, it comments on the open `CI over budget` issue, or opens one,
   with the report and the run's URL. Fix the job that got slower or investigate
   contention on the runner host. If the new time is accepted, raise the relevant
   budget by hand in a pull request with `ratchet-loosen`. Run step 1's command
   again when a job's median or the workflow's p95 slot wait falls. `--update`
   can lower a budget and keeps the lower value when the measurement rises.
   Lowering needs no label. Removing a job or slot wait budget, raising
   `min_runs`, or deleting `[ci_budget]` needs `ratchet-loosen`.

The audit lists jobs and check runs once per workflow run and reads annotations once
per counted job with annotations. These calls and the paged workflow run list count
toward the token's shared API limit.

## A weekly metrics due date report

After a downstream repository adopts the [metrics ratchet](#the-metrics-ratchet),
give each migration counter a finish date by adding `due = 2026-12-31` to its
`[metrics.metric."<name>"]` or `[metrics.ignore_list.<name>]` table. A dated metric
needs a `target`. A dated ignore list has a target of zero entries. Adding a due
date or moving it earlier passes the guard. Moving it later or removing it needs
`ratchet-loosen`.

Add `pace_start = { date = 2026-11-29, value = 75 }` to the same table as `due` to
track an even pace from a measurement taken before the due date. Baseline updates
leave this schedule alone. Adding `pace_start` passes the guard. Changing or removing it
needs `ratchet-loosen`. A dated entry without a pace start shows how much it needs
to change per week while there is time left.

Add `.github/workflows/metrics-report.yml` with the same repo-gates pin as `version`
and install the analysis tools for the dated metrics. The default checkout depth
is enough for the report.

```yaml
name: Metrics due date report
on:
  schedule:
    - cron: "32 6 * * 1"
  workflow_dispatch:
permissions:
  contents: read
  issues: write
jobs:
  metrics-report:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v6
      # Install the tools for dated metrics here.
      - uses: sophieships/repo-gates/metrics-report@<sha>
```

When work is behind or overdue, the job fails and opens or comments on the open
`Metrics behind schedule` issue with the table and a link to the run. Override
`issue-title` to choose a different title. A passing report leaves the issue alone.

## A merge train

For a repo whose pull-request check runs a selection of the tests and whose whole
suite runs on the default branch afterwards. `repo-gates train` (see the README) moves
that full run in front of the merge and shares it between the queued pull requests. A
repo whose pull-request check already runs the whole suite gains nothing: the train
would run it a second time.

1. The CI workflow needs `workflow_dispatch:` under `on:`, and a full dispatched
   run must run every lane. Its last job starts the train on train and probe
   branches, because
   GitHub starts no `workflow_run` for a run the workflow's token dispatched:

   ```yaml
   advance-train:
     name: Advance the merge train
     needs: [<the job that is the required check>]
     if: always() && github.event_name == 'workflow_dispatch' && startsWith(github.ref_name, 'train/')
     runs-on: <the runs-on expression the repo's light jobs use>
     timeout-minutes: 5
     permissions:
       actions: write
     steps:
       - env:
           GH_TOKEN: ${{ github.token }}
           GH_REPO: ${{ github.repository }}
           DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}
         run: gh workflow run merge-train.yml --ref "$DEFAULT_BRANCH"
   ```
   To enable targeted runs, declare a string input under `on:` with an empty default.

   ```yaml
   workflow_dispatch:
     inputs:
       test_files:
         type: string
         default: ''
   ```

   When the input is non-empty, parse it as a JSON array of test file paths. In
   each lane, run the paths that exist under its working directory and match its
   test suffix. Skip lanes with no matching files and lanes such as lint, build,
   and audits that run no named tests. Keep the required check and the last job
   above, even when every lane skips. The check passes if every lane that ran
   passed. Print failures as pytest `FAILED`, Vitest `FAIL`, or Playwright `✘`.
   A probe that fails only outside the input's files is undecided.
2. Create the labels `queue`, `queue-priority`, and `queue-suspect`. For targeted
   runs, also create `queue-cleared`.
3. Add `.github/workflows/merge-train.yml`:

   ```yaml
   name: Merge train
   on:
     # Not pull_request_target: GitHub refuses that event on a public repository unless an
     # Actions policy allows it. A fork's run gets a read-only token, so the job skips forks.
     pull_request:
       types: [labeled]
     workflow_run:
       workflows: [CI]
       types: [completed]
     # The CI workflow's `advance-train` job, at the end of a train's run.
     workflow_dispatch:
   permissions:
     actions: write
     checks: read
     contents: write
     issues: write
     pull-requests: write
     statuses: write
   concurrency:
     group: merge-train
     cancel-in-progress: false
   jobs:
     train:
       name: Merge train
       if: >-
         github.event_name != 'pull_request' ||
         (github.event.pull_request.head.repo.full_name == github.repository &&
         (github.event.label.name == 'queue' || github.event.label.name == 'queue-priority'))
       runs-on: <the runs-on expression the repo's light jobs use>
       timeout-minutes: 10
       steps:
         - uses: sophieships/repo-gates/train@<sha>
           with:
             workflow: ci.yml
             targeted-input: test_files # omit if the CI workflow does not support targeted runs
             stacked: true # omit unless queued pull requests are based on each other's branches
             wait: ${{ github.event_name == 'workflow_dispatch' && '120' || '0' }}
   ```

   A `pull_request` run takes this file from the pull request's merge commit, so a
   pull request that edits it runs its own copy when it is labelled. The train refuses
   a pull request from another repository, so a fork's label has nothing to start.
   `workflows:` takes the CI workflow's `name:`, `workflow:` its file name. One call
   takes seconds and holds no runner while the suite runs. `actions: write` includes
   the read permission needed to download failed job logs. `issues: write` allows
   the train to remove queue labels and to comment on open issues that name failing tests.
4. Tell agents, in the repo's AGENTS.md, to add `queue` where they used to set
   auto-merge, and that a pull request the train removed has a comment saying why.
5. A workflow that reruns failed CI jobs skips the `train/` branches. The train
   rebuilds a batch whose failed jobs got no runner and handles probe retries
   itself.
6. A check that asks "did CI pass on this commit of the default branch" (a publish
   script, a deploy gate) also accepts the `merge train` commit status: the commits
   the train lands have that status and no run of their own.
7. Until the repository has a rule that only the train may merge, a direct merge
   still works and still gets the default branch's own run.

A pull request that changes a workflow file may be refused by GitHub when the train
merges it with the workflow's token; the train then removes it from the queue with
GitHub's message, and it merges directly.

## The metrics ratchet

A repo that tracks architecture metrics (import cycles, dead code, duplication, files
over the cap, mutation scores) adds them in a pull request of its own after the size
gates are adopted. The baseline only moves toward each metric's target: `check` fails a
regression, `tighten` records progress, and the guard refuses a loosened baseline
without `ratchet-loosen`.

1. Add the analysis tools to the repo's own dependencies; repo-gates runs them and
   installs none. Python tools (grimp, vulture) go in a uv dependency group of the
   project whose directory is the metric's `cwd`; Node tools (jscpd, madge, knip) in
   the dev dependencies of the package whose `node_modules/.bin` is `node_bin`.
2. Declare the metrics in `.repo-gates.toml`. The README lists each tool's keys.
   This example uses a downstream repository with Python and web code.

   ```toml
   [metrics]
   baseline = "scripts/metrics-baseline.json"

   [metrics.metric."python.import_cycles"]
   tool = "grimp"
   package = "sample_app"
   count = "cycles"
   target = 0

   [metrics.metric."python.modules_in_cycles"]
   tool = "grimp"
   package = "sample_app"
   count = "modules"
   target = 0

   [metrics.metric."python.cycle_imports"]
   tool = "grimp"
   package = "sample_app"
   count = "edges"
   target = 0

   [metrics.metric."web.import_cycles"]
   tool = "madge"
   root = "web/app"
   ts_config = "tsconfig.json"
   count = "cycles"
   target = 0

   [metrics.metric."web.modules_in_cycles"]
   tool = "madge"
   root = "web/app"
   ts_config = "tsconfig.json"
   count = "modules"
   target = 0

   [metrics.metric."web.cycle_imports"]
   tool = "madge"
   root = "web/app"
   ts_config = "tsconfig.json"
   count = "edges"
   target = 0

   [metrics.metric."python.clone_tokens"]
   tool = "jscpd"
   format = "python"
   paths = ["src/sample_app", "tests"]
   ignore = "**/__pycache__/**"
   percent = "python.clone_percent"

   [metrics.metric."web.clone_tokens"]
   tool = "jscpd"
   format = "typescript"
   paths = ["web/app"]
   ignore = "**/node_modules/**"
   percent = "web.clone_percent"

   [metrics.metric."python.vulture_findings"]
   tool = "vulture"
   paths = ["src/sample_app"]
   whitelist = "vulture_whitelist.py"
   target = 0

   [metrics.metric."web.knip_findings"]
   tool = "knip"
   target = 0

   [metrics.metric."repo.over_cap_files"]
   tool = "over_cap"
   target = 0

   [metrics.metric."python.mutation_score"]
   tool = "recorded"
   direction = "higher"

   [metrics.ignore_list.vulture_whitelist]
   kind = "lines"
   file = "vulture_whitelist.py"

   [metrics.ignore_list.knip_ignores]
   kind = "json"
   file = "knip.json"
   keys = ["ignore", "ignoreDependencies", "ignoreBinaries", "ignoreUnresolved"]
   ```

   For grimp and madge, `count = "cycles"` counts the import cycles (each group of
   modules that reach one another through imports is one), `"modules"` the modules in
   them and `"edges"` the imports between two modules of one cycle. `edges` sits beside
   `cycles` because an import that merges two cycles into one lowers `cycles`, and an
   import added inside a cycle leaves `cycles` and `modules` as they were; both raise
   `edges`. A madge metric without `count` counts `cycles`. The README has the full
   definitions.

   A metric with no target to reach (clone tokens, mutation scores) leaves `target`
   out. Name a metric `<area>.<what>` so the baseline reads on its own.
3. Write the first baseline and commit it:

   ```sh
   SHA=<sha>
   RG="uvx --from git+https://github.com/sophieships/repo-gates@$SHA repo-gates"
   $RG metrics measure --out scripts/metrics-baseline.json
   $RG metrics record python.mutation_score=0.71   # once measured
   ```

   Add a `"recorded_scope"` object to the baseline by hand naming, for each recorded
   metric, the tool, version, commit and scope it was measured with. repo-gates keeps
   keys it does not read.
4. Add a CI job that installs the tools and runs `check`, and list it in the aggregate
   check's `needs:`:

   ```yaml
     metrics:
       name: Metrics ratchet
       runs-on: <the runs-on expression the repo's other jobs use>
       timeout-minutes: 10
       permissions:
         contents: read
       steps:
         - uses: actions/checkout@v6
           with:
             fetch-depth: 0   # split-group coupling reads the last 400 commits
         - <the repo's toolchain and install steps for the analysis tools>
         - name: Fail if an architecture metric regressed
           uses: sophieships/repo-gates/metrics@<sha>   # the SHA in .repo-gates.toml
   ```

   The action runs from the runner's download of repo-gates, so the job also works on a
   GitHub-hosted runner, which has no credentials for a private fork of repo-gates.
   For local runs, add a Makefile target that runs the pinned version (`REPO_GATES` from step 5 above):

   ```make
   .PHONY: metrics-check
   metrics-check: ## Fail when an architecture metric regressed
   	$(REPO_GATES) metrics check
   ```

   The guard already runs in the repo-gates step from the pinned SHA, so a pull request
   cannot change the rules its baseline is checked by.
5. After a change improves a metric, run `$RG metrics tighten` and commit the baseline
   in that pull request.

The pull request that adds `[metrics]` needs `ratchet-loosen`, as a first `version` does
in [section 7](#7-labels-and-the-adoption-pull-request): the base branch has no
`[metrics]` to judge the first baseline by, so the owner reviews its values and ignore
lists once per repo. Say so in the pull request body and list the baseline values.
After that, adding a metric that the baseline does not hold, or an ignore list, needs
no label. Changing or removing a metric's definition, moving a value away from its
target, or any edit to an ignore list's file, deleting stale entries included, needs
`ratchet-loosen`.

An ignore list can opt out of that last rule with `removals_tighten = true` in its
`[metrics.ignore_list.<name>]` table (`lines` and `pattern` kinds only). The guard then
passes an edit to the list's file that only removes lines, each one a counted entry.
Adding, changing or removing any other line, or removing the file, still needs the
label. The flag is the repo's statement, set per list, because whether removing an entry
tightens depends on what else the file holds:

- `.importlinter` with `pattern = '^\s+\S+\s*->\s*\S+'` counts only `ignore_imports`
  entries, and removing one makes its contract stricter. Safe to opt in.
- `.dependency-cruiser.cjs` counts `pathNot`, which can sit on an `allowed` rule, where
  removing it widens what is allowed. Must not opt in.
- A vulture whitelist (`lines`) can turn the text that remains into live names when
  lines are removed. Must not opt in.

Turning the flag on needs `ratchet-loosen` once, and the pull request that turns it on is
judged without it. Turning it off needs no label.
