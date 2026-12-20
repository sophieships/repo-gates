# repo-gates

Gates for GitHub repositories, kept in one place so every repository that uses them
runs the same code: the PR-size gate, the file-size cap, the architecture-metrics
ratchet, a CI time audit, a merge train, a guard over their config, and a check that
keeps private details out of text that will be published. Each repo calls it from CI
through the composite actions in this repository and from its local hooks through
`uvx`, pinned to a commit. How a repo adopts
it is in [docs/adopting.md](docs/adopting.md).

Python 3.11 or newer, standard library only. Exit status for every command: 0 the gate
passed, 1 the gate failed, 2 a usage or environment error (bad config, missing commit,
gh not authenticated).

## Quick start

Nothing to install beyond `uv`: run a gate from a commit of this repository.

```
uvx --from "git+https://github.com/sophieships/repo-gates@<sha>" repo-gates size --base origin/main
```

On the branch that added this section it printed:

```
new 32 · moved 0 · deleted 2 · tests 11 · docs 57 · generated 0 (checkpoint 600, block 1,200)
      30 new      0 moved  .github/workflows/ci.yml
       2 new      0 moved  repo_gates/size.py
```

Exit status 0: the change is under the block. In CI, call the composite actions
(`uses: sophieships/repo-gates@<sha>`); [docs/adopting.md](docs/adopting.md) covers both.

## `repo-gates size`: how much new code a change adds

```
repo-gates size --base REF [--head REF] [--pr N]
```

A reviewer can hold only so much new code in mind, and a change that is large is
usually several changes that could land separately. The gate counts the lines between
`merge-base(base, head)` and `head` and puts every changed line in one class:

| Class | What it is | Limited? |
|---|---|---|
| new | added lines in production files that git does not detect as moved | yes |
| moved | added production lines that git detects as moved from elsewhere in the change | no |
| deleted | removed lines that are not part of a move, outside generated files | no |
| tests | added lines in test files | no |
| docs | added lines in doc and fixture files (one bucket) | no |
| generated | added lines in generated, vendored or binary files | no |

Moves are found with `git diff --color-moved=blocks --color-moved-ws=allow-indentation-change`:
a block of at least 20 alphanumeric characters removed in one place and added in
another, also when its indentation changed. A file split therefore costs only the lines
it adds, a feature counts in full, and code copied without removing the original counts
as new, which is the duplication the gate exists to stop. The diff runs without the
global and system git config and with every colour and diff setting fixed, so a user's
git config cannot change the count. On git 2.41 or newer it reads `.gitattributes` from
`head`, so an uncommitted `* -diff` cannot hide lines from a local run.

It always prints one size line and the production files with the most new lines:

```
new 412 · moved 1,830 · deleted 960 · tests 650 · docs 40 · generated 3,100 (checkpoint 600, block 1,200)
```

- Up to the checkpoint (600): nothing else.
- Over the checkpoint: it asks whether part of the change stands on its own and should
  land first, and passes.
- Over the block (1,200): it fails unless the repository's owner approved the size,
  asks for one reduction pass by a fresh size reviewer, and says not to shrink to fit.

Approval is the `size-ok` label, read fresh from the API with `gh` (a re-run's event
payload keeps the labels of the first run):

- on the pull request (`--pr N`); or
- on an issue in the same repository that the pull request closes (GraphQL
  `closingIssuesReferences`), when its body has a line `Size estimate: N` (case-insensitive; `~`,
  commas and Markdown emphasis are accepted). It covers changes of up to 2N new lines.

Without `--pr`, a run over the block looks up the open pull request of the
checked-out branch with `gh pr view`.

### Path classes

Classes come from `.gitattributes` as committed at `head`, then from built-in defaults:

1. **generated**: `binary`, `-diff`, `linguist-generated`, `linguist-vendored`.
2. **`size-class=test|docs|fixture|production`**: a custom attribute. `production`
   puts a path the defaults would exempt back in the count.
3. **Defaults**: lockfiles (`uv.lock`, `package-lock.json`, `bun.lock`, `yarn.lock`,
   `pnpm-lock.yaml`, `Cargo.lock`, `go.sum` and the like) are generated; `fixtures/` and
   `testdata/` are fixtures; `tests/`, `test/`, `__tests__/`, `__snapshots__/`, `e2e/`,
   `*.test.*`, `*.spec.*`, `*_test.*`, `test_*.py`, `conftest.py` and `*.snap` are tests;
   `docs/`, `*.md`, `*.mdx` and `*.rst` are docs.
4. Everything else is production, including `.gitattributes` and `.repo-gates.toml`.

`-size-cap` affects only the file-size cap: a file outside the cap still counts here.

## `repo-gates file-size`: how large one file may grow

```
repo-gates file-size --staged             # pre-commit hook: the index against HEAD
repo-gates file-size --range BASE HEAD    # CI: merge-base(BASE, HEAD) against HEAD
repo-gates file-size --ceilings [--init]  # rewrite [file_size.ceilings] from the files at HEAD
```

An agent reads a file whole, and a file past about 20,000 bytes (about 540 lines)
costs more context than the change needs. A changed file over the cap fails when:

- it has an allowance (a file judged to be one unit) and is over it; an allowance
  counts at most 37,000 bytes (about 1,000 lines) whatever the config says;
- it has no allowance and is new or crossed the cap in this change, whatever its
  ceiling;
- it has a ceiling, is over it, and grew; a ceiling has no maximum;
- it has neither and grew.

A renamed file is compared with its size under its old name, or is new if its old path
was skipped. A file already over the cap without an allowance or a ceiling may shrink or
stay the same but never grow, so the cap ratchets a repo down without a flag day. A
ceiling never forces a shrink either: a file already over a ceiling set below its size
is held to its size, as a file with no limit is. Paths
marked `binary`, `-diff`, `linguist-generated`, `linguist-vendored` or `-size-cap` are
skipped. Allowances and ceilings come from the change's own `.repo-gates.toml` (the
index for `--staged`). The failure names the limit the file broke, for example
`(ceiling 52,691 bytes)`, explains how to find a seam and split, and says not to shrink
to fit or choose shorter names.

In CI (`--range`) only, a changed file over the cap that has a ceiling and no allowance
also fails when the ceiling is more than 8,000 bytes above its size. A file that shrank
must have its ceiling lowered in the same pull request, or it could grow back later
without review. The failure gives the value to set, the file's size plus 4,000 bytes,
for example `app/split.py: 30,000 bytes, ceiling 52,000; set it to 34,000`; running
`repo-gates file-size --ceilings` after committing the shrink writes the same value.
Lowering a ceiling needs no label. The pre-commit hook (`--staged`) skips this check,
because `--ceilings` reads the committed files and the hook would block the commit that
does the shrinking.

### Ceilings

A ceiling lets a file that was already over the cap grow a little, so a small change to
it does not force a split in the same pull request. `--ceilings` rewrites the
`[file_size.ceilings]` table from the tracked files at `HEAD` (the table from the
working tree's `.repo-gates.toml`):

- each ceiling becomes the smaller of itself and the file's size plus 4,000 bytes;
- the ceiling of a file that is deleted, at or under the cap, or skipped by its
  attributes is dropped;
- with `--init`, every file over the cap that is not skipped and has neither an
  allowance nor a ceiling gets its size plus 4,000 bytes. This is for adoption, and the
  guard counts every added ceiling as loosening. A path that is not valid UTF-8 cannot
  be a TOML key, so it gets no ceiling and stays held to its size.

The table is written sorted by path; every other line of the file keeps its bytes,
comments included, and a second run changes nothing. An entry's trailing `# ...`
comment stays with it while its path keeps a ceiling, and comment lines between two
entries are dropped. A ceiling table written inline or as dotted keys is an error: write
it as its own `[file_size.ceilings]` table. The new file replaces the old one in a
single rename, so a failed run leaves the config as it was. Like the `metrics` commands,
it refuses a `.repo-gates.toml` that is a symlink or lies behind one (exit 2). Run it
after a pull request shrinks an over-cap file, and commit the result; lowering a ceiling
needs no label.

## `repo-gates guard`: the gates cannot be loosened quietly

```
repo-gates guard --base REF [--head REF] [--pr N]
```

The gates read allowances and path classes from the change being checked, so a change
could raise its own limit. The guard compares `head` with `merge-base(base, head)` and fails,
unless the pull request has the `ratchet-loosen` label, when the change:

- turns on `notice_only`;
- adds or raises an allowance: above the old allowance, or above the cap when the path
  had none, whatever its ceiling says. An allowance lets a new file or one crossing the
  cap pass and a ceiling never does, so swapping a ceiling for a smaller allowance
  counts;
- adds or raises a ceiling: above the old ceiling, or, when the path had none, above
  the larger of the cap and the file's size at the merge base, whatever its allowance
  says. A new ceiling below an over-cap file's size is a tightening, and the one
  `--ceilings --init` writes for a 48,000-byte file is reported as `48,000 -> 52,000`;
- renames a file onto a path that has a ceiling, whether the ceiling is new or was
  already there (a ceiling left on a deleted path, for example), and including a rename
  that changes only case. A ceiling moved with its file to the new path is reported
  both as an added ceiling and as the rename;
- removes a file's allowance, or renames a file, so that the file may grow larger under
  `head`'s limit for its new path than under the merge base's limit for its old path.
  A file's limit is its allowance (counted at most 37,000 bytes), else the cap when the
  file is held inside it, else the larger of its ceiling and the size it is held to
  (the smaller of its sizes at the merge base and `head`). Deleting the 25,000 allowance of a 25,500-byte
  file counts, and so does renaming that file with the allowance deleted or left under
  the old path, deleting an allowance that leaves a higher ceiling, or renaming a file
  onto a path with a higher allowance. Deleting the 30,000-byte allowance of a
  22,000-byte file passes. Lowering or removing a ceiling passes: without one, an
  over-cap file is held to its size;
- takes a file out of production or out of the file-size cap: every file at `head` is
  classified under the merge base's `.gitattributes` and under `head`'s, so adding,
  deleting or reordering a rule counts;
- renames a file inside the file-size cap onto a path that `head`'s attributes skip,
  such as `a.py` to `a.csv` under an existing `*.csv -size-cap` rule;
- adds a `.gitattributes` rule (in any directory) that sets `size-class` other than
  `production`, `binary`, `-diff`, `linguist-generated`, `linguist-vendored` or
  `-size-cap`, directly or through an `[attr]` macro, even before any file matches it;
- raises or removes a `[ci_budget]` job or slot wait budget, raises `min_runs`, or deletes the
  `[ci_budget]` table, whatever it held. Removing the budget of a job that no longer
  runs counts too: the guard cannot tell a renamed job from a deleted one;
- changes `version` in `.repo-gates.toml` or the workflow's
  `sophieships/repo-gates@<sha>` pin. A new pin is new rule code, and the guard does
  not check that the SHA is on repo-gates main;
- adds a `[public_text]` allow entry, or changes or removes a pattern under
  `[public_text.patterns]`;
- has fewer repo-gates steps in `.github/workflows/*.yml` than before, or changes
  anything else inside a repo-gates step, such as an added `if:` or
  `continue-on-error:`. A step runs from its `- ` line to the next line at the same
  indentation or less; blank and comment-only lines never end it. A repo-gates step is
  one that uses `sophieships/repo-gates@<sha>` or an action in a directory of it, such
  as `sophieships/repo-gates/public-text@<sha>`.

A pin that is not a full commit SHA, or that differs from `version`, fails whatever
the labels say.

A pull request runs its own version of the workflow, so it can change how the gates
run in ways a text check cannot see (a job-level condition, for example). The guard
catches the honest edits; review catches the rest.

Only the repository's owner applies `size-ok`. The adopting repository's `AGENTS.md`
says who applies `ratchet-loosen`.

## `repo-gates metrics`: architecture metrics never regress

```
repo-gates metrics measure [--out FILE]   # print or write the current metrics as JSON
repo-gates metrics check                  # fail when a metric is worse than the baseline
repo-gates metrics report [--report-issue TITLE]  # check progress toward due dates
repo-gates metrics tighten                # move the baseline to every metric that improved
repo-gates metrics record KEY=VALUE ...   # store a metric measured outside CI
```

A repo declares its metrics under `[metrics]` in `.repo-gates.toml` and commits a
baseline JSON file. `check` fails when a metric moved away from its target compared with
the baseline, when a metric in the baseline was not measured, when an ignore list has
more entries, or when a split group's co-change share rose. `tighten` rewrites the
baseline with every value that improved and leaves the rest. `record` stores a recorded
metric (a mutation score) and refuses a value worse than the baseline. The commands run
from the repository root and read the working tree's config.

Each metric names a tool. repo-gates runs it from the repository's environment and
installs none of them: Python tools with `uv run --quiet --no-sync python -P -W ignore` in the metric's
`cwd` (`-P` keeps a module in the repository from replacing the tool; grimp gets a
top-level package name, which it locates without importing, and no cache), Node tools from `node_bin` (default `node_modules/.bin`).
`cwd`, `node_bin`, `baseline` and each ignore list's `file` are relative to the
repository root, with no empty, `.` or `..` part and no trailing slash; any other form
is a config error.

| `tool` | Counts | Keys (required, then optional) |
|---|---|---|
| `grimp` | import cycles in a Python package, by `count` (below) | `package`, `count`; `cwd` |
| `vulture` | findings | `paths`; `cwd`, `min_confidence` (60), `whitelist`, `ignore_decorators` (functions and classes under these decorators, such as `"@cli.command"`, are not findings), `ignore_field_bases` (fields of classes that inherit from these bases, such as `"BaseModel"`, are not findings; below) |
| `jscpd` | duplicated tokens (strict mode, 50 tokens, 5 lines; files up to 100,000,000 lines or 10 GB) | `paths`, `format`; `cwd`, `ignore`, `percent` (a detail key for the percentage) |
| `madge` | import cycles under a JavaScript or TypeScript `root`, by `count` (below) | `root`; `count` (`cycles`), `cwd`, `extensions` (`ts,tsx`), `ts_config` |
| `knip` | unused files plus every issue entry in knip 5's or 6's JSON report, each enum or class member counted once; a row's `file` and `owners` are not issues | `cwd` |
| `over_cap` | tracked files over the file-size cap that the cap does not skip | none |
| `pattern` | matches of a multiline regex in the tracked text files under `paths`, or with `count = "files"` the files holding one | `pattern`, `paths`; `count` (`matches`), `cwd` |
| `recorded` | a value stored with `record`, never measured | none |

grimp and madge each give repo-gates the import graph (module to the modules it
imports), and repo-gates finds its import cycles: the strongly connected components with
more than one module. `count = "cycles"` counts the components, `"modules"` the modules
in them and `"edges"` the imports from one module of a component to another of the same
component; a module importing itself is in none of the three. An import that joins two
cycles into one lowers `cycles` and raises `edges`, and an import added inside a cycle
raises only `edges`, so a ratchet on `cycles` alone passes both. The tool runs once per
package or root for all three counts.

A madge metric without `count` counts `cycles`. Before repo-gates counted components it
counted the chains `madge --circular` printed; each component holds at least one of
those chains, so a baseline recorded as chains is never below the component count.

A `pattern` metric ratchets a migration that no linter covers, such as reads of a
CSS custom property being retired:

```toml
[metrics.metric."web.shipped_token_reads"]
tool = "pattern"
pattern = 'var\(--(fog|fog-2|line-2)(?![\w-])'
paths = ["web/ui-src", "src/app/static"]
target = 0
```

The metric uses Python's `re` syntax, as do `pattern` ignore lists, and rejects POSIX
bracket classes such as `[[:digit:]]` when loading the config. The metric counts each
tracked regular file once, including during a merge, and skips symlinked paths and
files under symlinked directories. A file is skipped as binary if Git attributes
mark it `binary`, `-text`, or `-diff`, or if a NUL byte appears in its first 8,000 bytes.
`paths` are Git pathspecs relative to `cwd`. A pathspec that matches no tracked file
is an error (exit 2).

A vulture run that writes to stderr is an error (exit 2): vulture reports a file it
cannot parse there, such as one with a misplaced `# type:` comment, and leaves its
findings out of the count. Python's own warnings, such as the `SyntaxWarning` for an
invalid escape in a file vulture still reads, are ignored, whatever `PYTHONWARNINGS` says.
A madge run that could not parse a file is an error too: madge drops that file's imports
from its graph, which can hide a cycle. repo-gates runs madge with
`NODE_DEBUG=precinct`, which reports a `.js` file precinct cannot parse, and a
`--require` preload placed first in `NODE_OPTIONS` that names a `.ts` or `.tsx` file whose
parser threw. The preload says when it has wrapped precinct; a run where it did not (one
that loads precinct through an ESM import or by path) is an error.

`ignore_field_bases` is for a framework that reads a model's fields itself, such as
pydantic serialising a response model: vulture counts a field no code reads by name. An
unused variable is then not a finding when it is an annotated name, other than a
`ClassVar`, in the body of a class under `paths` that inherits from one of the bases.
A base is matched as written in the source, without its subscript: `"BaseModel"`
matches `class Run(BaseModel)` and `class Page(BaseModel, Generic[T])` but not
`class Run(pydantic.BaseModel)`, which `"pydantic.BaseModel"` matches. A base that is
not named leads, by its last dotted part, to every class of that name under `paths`,
so a subclass of a subclass inherits too. A field of the same name in another class
still counts, and so does every other kind of finding. repo-gates finds the fields with
the repository's Python, as it runs vulture.

Every metric also takes `direction` (`lower`, the default, or `higher`) and `target`.
An ignore list is counted by `kind`: `lines` (non-blank lines not starting with `#`),
`json` (the entries under `keys`) or `pattern` (matches of a multiline regex), always
from `file`. A missing file counts 0 when the baseline has no entries for it, and is an
error otherwise. Split groups live in the baseline's
`split_groups` (`name: [paths]`); each one's coupling is the share of the last 400
non-merge commits touching the group that touch more than one of its files.

### Due dates

Set `due = 2026-12-31` as an unquoted TOML date on a metric with a `target` or on
an ignore list. An ignore list's target is zero entries. To track pace, add
`pace_start = { date = 2026-11-29, value = 75 }` to the same table as `due`, using
a value measured on a date earlier than `due`. Pace moves at an even rate from that
value to the target on the due date and stays fixed when the baseline is rewritten.
The guard requires
`ratchet-loosen` to postpone or remove a due date or to change or remove an existing
pace start. Adding either key or moving a due date earlier passes on a valid schedule.

`metrics report` uses the same measurement tools as `metrics measure` for dated
entries and uses the stored value for a recorded metric. It lists undated entries
by name. Each dated row shows current and baseline values, the target, the due
date, and days left in UTC. An entry is `done` when it reaches its target in the
configured direction and `overdue` when it misses the deadline.

With a pace start, the pace column gives the value needed today and the status can
also be `on pace` or `behind`. The pace column shows the exact target from the due
date onward. Without a pace start, unfinished entries are `open` through the due
date. While days remain, the `per week` column shows the average change needed
each week to reach the target from the current value.

The command exits 1 if any entry is behind or overdue and exits 0 otherwise.
With `--report-issue TITLE`, a failing report opens an issue with that exact title
or comments on the open one. See the [weekly workflow](docs/adopting.md#a-weekly-metrics-due-date-report).

### Guarding the ratchet

`measure` and `check` run the pull request's own tree with its own tool environment, so
a pull request that edits its workflow, dependencies or tool config can change its own
result; review catches that. The guard runs from the pinned repo-gates SHA against the
base branch's config and baseline, so baseline and threshold edits cannot pass it
unlabelled.

The guard refuses, without `ratchet-loosen`, a baseline value moved away from its
target (judged by the merge base's direction) or dropped, a split group changed or
dropped, an ignore list grown, any edit to an ignore list's file (deletions included)
or its removal, and a change to or removal of a metric, an ignore list, `baseline`,
`node_bin` or the `[metrics]` table. Defining a metric that the merge base's baseline
already holds also needs the label, because the definition sets the direction `check`
uses. A pull request that adds `[metrics]` needs the label, so the owner reviews each
repo's first baseline. Deleting lines from a Python whitelist can turn the text that
remains into live names, and a `json` or `pattern` file holds rules beside its counted
entries, such as a scoping key or a forbidden module, so the guard treats every edit to
an ignore list's file as loosening. A `lines` or `pattern` list that sets
`removals_tighten = true` states that removing its entries tightens it: while the flag is
on at the merge base and at head, an edit that only removes lines (split at `\n` only and
compared as bytes), each a counted entry in valid UTF-8 (for `pattern`, a line the
pattern matches), with the count falling by one per line, passes. A file that holds a bare
`\r`, `\v`, `\f`, `\x1c`-`\x1e`, `\x85`, U+2028 or U+2029, which a reader may take for
a line break, never passes this way. Turning the flag on, on a new list too, is
loosening; turning it off is not.
`.repo-gates.toml`, the baseline and each ignore list must be regular files: the guard
reads the blob git stores, which for a symlink is its target's name, so it refuses a
config, baseline or ignore-list path that is not a regular file at head, or that lies
behind a symlinked directory or a submodule, without the label, and the `metrics` commands refuse to read one through a symlink or one that
is not a regular file (exit 2).
The guard likewise refuses a metric's `cwd` or `node_bin` that is not a plain directory
at head or lies behind a symlink or a submodule; one absent from the tree, such as an
installed `node_modules/.bin`, passes. A path added or changed since the merge base
under `node_bin`, or named `node_modules` or `.venv` (a symlink or submodule included)
or inside such a directory anywhere in the tree, is loosening too, because it would run
in place of an installed tool or the Python the tools run in. The guard reports one line
per such directory with its path count; paths the merge base already tracks, such as a
test fixture, pass. A pull request that adds `[metrics]` is judged by every such path at
head, because once it merges the merge base tracks them all.
Adding a metric that the baseline does not hold, or an ignore list, passes.
The guard does not judge the tools' own config files (`.knip.json`, `[tool.vulture]`,
`.madgerc`, `package.json#jscpd`), inline suppressions, `package.json` lifecycle scripts
or dependency sources (`file:` dependencies, `[tool.uv.sources]` paths, build hooks): a
change to any of them shows in the pull request's diff, so review judges it.

## `repo-gates ci-audit`: CI jobs stay inside their time budgets

```
repo-gates ci-audit --workflow ci.yml [--runs 150] [--event pull_request] [--update] [--report-issue TITLE]
```

It reads the last `--runs` completed runs of the workflow in the repository gh resolves
(`GH_REPO` or the checkout), only those of `--event` when given. If there are zero
completed runs for that selection, the audit exits 2. It lists jobs and check runs
once per workflow run and reads annotations once per counted job with
annotations. These requests read up to 100 items each. Jobs in the `GitHub Actions`
runner group are excluded from budgets by default. Set `include_hosted = true` under
`[ci_budget]` to count them. The audit measures four times for each counted job that
concluded success or failure.

- **Wait** is the time in the runner queue, from job creation to start.
- **Setup** includes steps whose names match the built-in setup patterns or a regex in
  `setup_patterns`. Matches start at the beginning of the name and ignore case.
  `SETUP_PATTERNS` in `repo_gates/ci_audit.py` includes checkout, toolchain and install
  steps, `Set up job`, `Post ` steps, `Complete job` and others.
- **Slot wait** is time spent waiting for slots on the runner host, summed from matching
  `Host slot wait` annotations.
- **Run** is the job's duration after subtracting setup and slot wait, with a
  minimum of zero seconds.

A job record that appears twice is counted once, keyed on name, start time and runner:
a re-run lists the jobs it reused, and a run that completes while the list is paged can
shift a run onto the next page. Job names are matched exactly, matrix suffix included.

It prints one plain-text table, suitable for an issue body inside a code block: per job,
the run count, wait, setup and run at p50 and p95, slot wait at p50, the median work
time (setup + run), the budget and a status. Times are in seconds, p50 is the median,
and p95 is the nearest rank. Below the table, the host slot wait line gives the number
of jobs with a positive wait and the p50 and p95 across all counted jobs, including
jobs with fewer than `min_runs` samples. Each job with no matching annotation
contributes 0 s. When there are completed runs but no counted jobs, the line reads
`Host slot wait: 0 jobs waited, p50 -, p95 -`, followed by the budget if configured.
The report also gives the number of GitHub-hosted jobs excluded from budgets and
whole-run wall time per event at p50 and p95 for first-attempt runs that ran a
budgeted job, or a measured job before the workflow has job budgets.

Each job's budget applies to the median of setup + run over the runs read. On runners
that share one host, one run's time can vary 2–3 times with load; a
per-run time limit would fail a job because the host was busy, and the median over
many runs moves only when the job itself got slower. Runner queue and slot wait are
excluded from the budget for the same reason. For each job with at least `min_runs`
runs (default 10):

- median work over its budget fails, naming the median, the budget and the job's three
  slowest steps by median;
- no budget fails, and tells the reader to run `repo-gates ci-audit --workflow ... --update`
  and commit the result, so every new job gets a budget.

A job with fewer runs is reported as `not enough runs` and passes. A budgeted job that
no longer appears in any run is reported as `no longer runs` and passes.

Set a workflow's host slot wait budget in `[ci_budget.slot_wait_p95]` using the
workflow filename as the key and a nonnegative integer number of seconds as the value.
The audit fails when the measured p95 exceeds that budget. Without an entry for the
workflow, the line is informational.

`--update` rewrites the workflow's budgets in `.repo-gates.toml`. For a job with at
least `min_runs` runs, it sets or lowers the budget to ceil(median × 1.25) seconds
with a 1 s minimum. It removes budgets for jobs that no longer run. When there are
counted jobs, it sets or lowers the slot wait budget to ceil(p95 × 1.25) seconds.
Raising a budget takes a manual edit and
the guard asks for `ratchet-loosen`. The updated budgets are written together, with
the rest of the file kept as with `file-size --ceilings`. Use explicit table headers
for budgets that `--update` rewrites. The audit then judges the measurements against
the new budgets.

`--report-issue TITLE`: when the audit fails (exit 1), it comments with the report on
the open issue whose title is exactly TITLE, or opens one, adding the Actions run URL
when it runs in Actions. A usage or environment error (exit 2) files nothing. The
`ci-audit` composite action uses it (see [docs/adopting.md](docs/adopting.md#a-weekly-ci-time-audit)).
## `repo-gates public-text`: no private details in published text

```
repo-gates public-text --tree DIR    [--require-terms]  # every tracked file under DIR, as on disk
repo-gates public-text --range RANGE [--require-terms]  # what the commits in a revision range add to history
repo-gates public-text --file PATH   [--require-terms]  # one file, or - for stdin (a pull request body)
```

`--config-rev REV`, with any source, reads `.repo-gates.toml` as committed at `REV`.

Text in a public repository, its history, its pull requests and its issues is readable
by anyone, and a commit once pushed stays in the history. The check fails each line that
names a private detail. `--range` (for example `origin/main..HEAD`, or `HEAD` for the
whole history) judges every commit in the range: each line it adds, including one a
later commit removes, its message, and its author's and committer's names and emails.
For a merge commit the added lines are those its resolution adds to the automatic merge
of its parents.

Two kinds of rule judge each line.

**Patterns**, each with a name, built in for details that are private on any machine:

| Name | Matches |
|---|---|
| `home-path` | `/Users/<name>/`, `/home/<name>/`, `C:\Users\<name>\`; not a placeholder such as `<name>`, `$USER` or `%USERNAME%`, nor `Shared`, `Public` or `runner` |
| `agents-path` | `~/agents`, `$HOME/agents` |
| `tailscale-host` | a host name under `.ts.net` |
| `loopback-url` | `http://` or `https://` to `localhost`, `127.x.x.x`, `[::1]` or `0.0.0.0` with a port |
| `session-path` | `.claude/projects/`, `.codex/sessions`, `.codex/archived_sessions`, `codex://threads/` |
| `session-id` | `agent-<hex>`, a `<uuid>.jsonl` file name, a Codex `rollout-<date>-<uuid>` name, `session <8 hex digits>` |

A repo adds its own under `[public_text.patterns]` and may not reuse a built-in name.
A line matched by an entry of `[public_text] allow` is not judged by any pattern. An
entry has `path` (an `fnmatch` glob on the path from the repository root, where `*`
also matches `/`), `line` (a regular expression searched in the line), or both; a
`path` entry never matches a commit message or identity.

**Private terms**: literal strings or regular expressions that are private to you, such
as a former name, handle or email, or a host name. They live in a file outside every
repository, because listing them in a public repository would publish them. The path
is `$REPO_GATES_PRIVATE_TERMS`, else `~/.config/repo-gates/private-terms`:

```
# one term per line; blank lines and lines starting with # are skipped
Old Name
old.name@example.org
re:(?i)\boldhandle\b
```

A plain line matches ignoring case; a line starting with `re:` is a Python regular
expression, case-sensitive unless it says `(?i)`. No allow entry applies to a private
term. A finding names a term only as `private term #<line number in the file>`, and an
invalid expression is reported by line number, so the output never shows a term. When
the file is missing, the patterns run alone and stderr says the terms were not checked;
with `--require-terms` a missing file is an error (exit 2).

Each finding is one line: where it is, the rules it broke, and the line with every match
replaced by `[redacted]`:

```
README.md:6: home-path: The design is in `[redacted]notes/plan.md`.
3f2a9c1d8e7b message:3: private term #4: Reviewed by [redacted].
3f2a9c1d8e7b author: private term #2: Old Name <[redacted]>
stdin:5: loopback-url: Dashboard: [redacted]/runs/12
```

`--tree` reads every file `git ls-files` lists under the directory, reading a symlink
as its target's name. `--tree` and `--range` read a binary file as text, so a name in a
recording's or an image's metadata is found; text stored as UTF-16 is not. A finding in
a binary line names the line without printing it, and a line longer than 300
characters is cut to the text around its first match.

Allow entries and repo patterns come from `.repo-gates.toml` in the working tree of the
checkout the command runs in, or from the commit `--config-rev` names; `--file` outside
a checkout uses the built-in patterns only.

`public-text/action.yml` runs the check on a pull request: the range from the base
commit to the head commit, then the title and body, both under the base commit's
`.repo-gates.toml`, so an allow entry takes effect once it is merged. Its
`private-terms` input takes the
terms as text, from a repository secret; with it the run uses `--require-terms`, without
it only the patterns run. See [docs/adopting.md](docs/adopting.md#10-the-public-text-check).

## `repo-gates train`: the full suite runs once per batch, before main moves

```
repo-gates train --workflow ci.yml [--check "CI success"] [--label queue] [--priority-label queue-priority]
                 [--max-batch 5] [--wait 0] [--dry-run]
                 [--hosted-authors "LOGIN ..."] [--hosted-input INPUT] [--targeted-input INPUT] [--stacked]
```

A pull request's own check can then stay small (static checks and the tests its diff
selects) while the whole suite still passes on every tree that reaches the default
branch. The suite runs once for a batch of pull requests, on the exact tree that
lands, instead of once per pull request before the merge and again on the default
branch after it. GitHub's merge queue does this for organization repositories; the
train does it for the others, with the workflow's own token.

A pull request joins the queue when someone adds the `--label` label (`queue` by
default). The `--priority-label` label (`queue-priority` by default) also queues a
pull request and puts it ahead of ordinary ready pull requests. Use it for a pull
request that repairs the train or CI, or that the maintainer wants merged first.

A queued pull request can use another open, queued pull request's head branch in
the same repository as its base. It needs the same passing head check as a pull
request based on the default branch. A stack rides in parent order. The train keeps
the stack together up to `--max-batch` and leaves any remaining children queued for
a later train. A child that cannot board with its parent waits with the parent's
pull request number in the reason. Stacking is off unless the consumer repository
sets `--stacked` (action input `stacked: true`), and a protected base branch, such as a
long-lived release branch, never makes a stack: a fix based on it is meant for it. A
pull request based on a branch that no queued pull request in the same repository
heads, or on a protected one, waits with `its base is <branch>`. Once a parent has
landed, a child outside that batch can ride when its base is the default branch. If
GitHub refuses to change a stacked member's base, the train ejects that member as it
does on a refused merge.

The stack takes its root pull request's place in number order. A ready priority
member gives the stack priority. A cleared member can bring the ancestors it
needs. A suspect rides with only its ancestors.

Each call advances the train as far as it can and exits. It reads its state from
GitHub. The train is a branch `train/<sha of the default branch it started from>`,
its members are the merge commits on that branch, and its result is the workflow run
on it, so a call that died at any step is finished by the next one.

| What the call finds | What it does |
|---|---|
| no train branch | Assembles a batch of up to `--max-batch` open, non-draft pull requests from the repository's own branches. They must carry either queue label and have passed `--check` on their head. When targeted runs are enabled, ready members with `queue-cleared` ride together first. Then a ready suspect rides with its ancestors, then priority stacks and pull requests ride ahead of ordinary ones. The train merges each head into the branch with the Merges API and dispatches `--workflow` on it (`workflow_dispatch`). |
| the train has members and no run | Dispatches the workflow again if the default branch is still at the train's base. Otherwise it rebuilds the train on the new base so the workflow receives the current runner settings. |
| the train's run is queued or in progress | Nothing. |
| the run succeeded | Merges each member pull request with a merge commit, in the train's order, and removes both queue labels. Before merging a stacked member, the train changes its base to the default branch if GitHub has not already done so. Before each merge the default branch's tree must equal the train's tree before that member, and after it the train's tree with that member. The default branch's new head then gets a `merge train` commit status that links the run. |
| the run failed, one member | Removes both queue labels and comments with the run's URL. |
| the run failed, several members eligible for targeted runs | Keeps the red train branch and dispatches a probe for each unchanged, queued member on its own branch. |
| the train has probes | Reads each probe's check job and applies the verdict. Once all probes are decided or their members have left the search, deletes the train and its probes and assembles again. |
| the run failed, several members, and no search starts | Adds `queue-suspect` to each, removes `queue-cleared` and comments. Each suspect then rides with only the ancestors it needs. |
| the run was cancelled or failed only in jobs no runner picked up, the default branch moved, or a member got a new commit or no longer has either queue label | Deletes the branch and assembles again; nobody is removed. |

On a failed run, the train reads the logs of the
first 10 failed jobs, or all failed jobs if there are fewer. It looks for pytest,
Vitest, and Playwright failures. For issue reports, it takes the first 20 distinct
test IDs and makes up to 20 searches of open issue titles and bodies in the same
repository. For pytest, it searches for the node ID without parameters, then for
the file path if the node ID has no matches. For Vitest and Playwright, it searches
for the file path. Each matching issue gets one comment per run with the run URL,
the pull requests, and the matching test IDs. The train logs API errors and
continues handling the queue.

A pull request from a fork never boards: the train's run gets the workflow's token and
secrets, which a fork's own run does not. Anyone who can push to the repository can
already merge a pull request whose check passed, and the train gives them nothing
more: a `train/` branch someone pushed by hand lands only pull requests that are
queued and passed, and only while each merge gives the tree the branch claims.

A skipped check is not a pass: a ruleset accepts a `--check` that was skipped (a
draft's run), the train does not. If GitHub returns HTTP 409 for the first member,
the train checks whether GitHub reports a conflict with the default branch.
The removal comment distinguishes a conflict, a merge the train's token could
not create, and an unknown result. It includes GitHub's message. A 409 behind
another member leaves the pull request queued for the next train. Each call
removes a pull request at most once, even if GitHub still shows its queue labels.

Merges made with the workflow's token start no `push` run, so the default branch does
not rerun a tree that already passed. When a refused merge leaves the default branch
on part of a train, a tree no run tested, the call dispatches the workflow on the
default branch. `--dry-run` prints the train, its run, any probes and their run
states, and each queued pull request with what it waits for. It names the parent
of each stacked pull request. It changes nothing.

GitHub starts no workflow when a run that the workflow's token dispatched completes,
so nothing would call the train when its own run ends. The CI workflow's last job
therefore starts the train's workflow on a `train/` branch, and that call passes
`--wait 120`: the run is still in progress while its last job runs and completes
seconds later.

The workflow needs a `workflow_dispatch` trigger for a full run. The
train token needs `actions: write` to dispatch workflows and download job logs, and
`issues: write` to remove queue labels and post issue comments. Until a ruleset
requires the train, a direct merge still moves the default branch, so a train in
flight is rebuilt on the new commit when its successful run ends. See
[docs/adopting.md](docs/adopting.md#a-merge-train).

### Targeted runs after a batch fails

A consumer repository can set `--targeted-input` (action input `targeted-input`) to
the name of a string `workflow_dispatch` input with an empty default. Use a different
name from `--hosted-input`. An empty setting leaves failed batches on the solo-ride
path.

A search starts when at least two members are still queued at the heads the train
merged, no member has `queue-cleared` or `queue-suspect`, and the failed logs name
the tests. The train requires at most 10 failed jobs with readable logs and at
least one failing test ID in each failed job except `--check`. The IDs must name
between one and 20 distinct files.

Each probe branch, `train/probe/<base>/<number>`, merges just that pull request
into the batch's original base. A stacked pull request's head already includes
its ancestors' changes. The probe sends the named input as a sorted JSON
array of distinct test files. Each path is relative to the working directory of
the job that printed it. The workflow runs the named files that exist in the
probe's tree, skips lanes with no named files, and still runs `--check` and the
job that advances the train. Full runs omit the targeted input.

A passing probe adds `queue-cleared`. A probe that fails a named file removes
its member from the queue. The train holds a stacked member's verdict while an
ancestor's probe is pending. If the ancestor's probe fails, the stacked member's
verdict is undecided and it stays queued until its base is settled. A canceled
probe, a probe whose failed jobs got no
runner, or a completed run without a completed check gets one retry. Other
undecided outcomes send that member to another ride with only the ancestors it
needs, with a comment. Members that
leave the queue, merge, or change heads during the search receive no verdict.

The search holds the train's slot and stays on the original base if the default
branch moves. Cleared members need a full run on the current base before they can
land. A red cleared batch retests each member with only the ancestors it needs. Delete any
`train/probe/` branches before switching to a version that predates targeted runs.

### Route batches to GitHub-hosted runners

A train run starts from `workflow_dispatch`, so it has no `pull_request` event data.
Set these optional keys in the merge train action's `with` block.

```yaml
with:
  workflow: ci.yml
  hosted-authors: 'dependabot[bot]'
  hosted-input: use_hosted
```

`hosted-authors` (`--hosted-authors`) is a space-separated list of exact GitHub pull
request author logins. `hosted-input` (`--hosted-input`) names a boolean input declared
by the CI workflow. Each batch dispatch, including a redispatch or retry, sends `true`
when any member has a listed author and `false` otherwise. If either setting is empty,
the train omits the input. If a partial landing triggers CI on the default branch,
the train checks the authors of the members that landed.

Declare the input on the default branch before enabling the settings. Use it in
`runs-on` for each job that runs batch code. This example also routes Dependabot and
fork PRs on the `pull_request` event.

```yaml
on:
  pull_request:
  workflow_dispatch:
    inputs:
      use_hosted:
        description: Run this batch on GitHub-hosted runners
        type: boolean
        default: false
jobs:
  test:
    runs-on: >-
      ${{ ((github.event_name == 'workflow_dispatch' && inputs.use_hosted) ||
           (github.event_name == 'pull_request' &&
            (github.event.pull_request.user.login == 'dependabot[bot]' ||
             github.event.pull_request.head.repo.full_name != github.repository)))
          && 'ubuntu-latest' || 'self-hosted' }}
    steps:
      - run: echo "Run the test suite here"
```

## Config: `.repo-gates.toml`

```toml
version = "<40-character repo-gates commit SHA, the same one the workflow pins>"

[size]
notice_only = false   # true: report a block without failing, for a repo's first week

[file_size.allowances]
"backend/app/models/core.py" = 30000

[file_size.ceilings]  # written by `repo-gates file-size --ceilings`
"backend/app/services/ingest.py" = 52691

[metrics]                 # optional: the metrics ratchet, see above
baseline = "scripts/metrics-baseline.json"
node_bin = "node_modules/.bin"

[metrics.metric."backend.import_cycles"]
tool = "grimp"
package = "app"
count = "cycles"
cwd = "backend"
target = 0

[metrics.ignore_list.knip_ignores]
kind = "json"
file = "knip.json"
keys = ["ignore", "ignoreDependencies"]

[ci_budget]               # optional: CI time budgets, see ci-audit above
min_runs = 10             # a job with fewer runs in the audit is not judged
setup_patterns = ["Run make bootstrap"]   # regexes added to the built-in setup steps
include_hosted = false

[ci_budget.jobs."ci.yml"] # one table per workflow file: "job name" = seconds; written by --update
"lint-and-test (3.11)" = 472
"browser-e2e" = 332

[ci_budget.slot_wait_p95] # workflow filename = seconds; written by --update
"ci.yml" = 30

[public_text]             # optional: lines the public-text patterns may not fail
allow = [
  { path = "docs/*", line = 'localhost:8000' },
]

[public_text.patterns]    # optional: the repo's own patterns, name = regular expression
"internal-tracker" = 'tracker\.example\.internal'
```

A missing file or key takes the default shown. An unknown key is an error. The
checkpoint (600), the block (1,200), the cap (20,000 bytes), the allowance maximum
(37,000 bytes) and the ceiling headroom (4,000 bytes) are the same in every repo: they
are set in this repository, and a change to one reaches each repo when it moves its pin.

## CI: the composite action

`action.yml` runs guard, file-size and size in one step (guard, then file-size, then size),
prints each result, and fails if any failed. It runs `python3 -P -m repo_gates` from the
action's own checkout (`-P` keeps a `repo_gates` package in the pull request off the
import path) and does nothing on events other than pull requests. It measures the merge
commit actions/checkout checks out for a pull request (`refs/pull/N/merge`): base
`HEAD^1`, head `HEAD`. The limits, attributes and workflow it reads are therefore main
merged with the pull request, so a limit main tightened after the branch point applies,
and a change main made is not counted as the pull request's. It fails if `HEAD` is not
a merge whose second parent is the pull request's head commit. It works on GitHub-hosted
`ubuntu-latest` and on a self-hosted runner with python3 3.11 or newer and gh. The caller checks
out with `fetch-depth: 0` and grants `contents: read`, `pull-requests: read` and
`issues: read`. See [docs/adopting.md](docs/adopting.md).

`ci-audit/action.yml` (`uses: sophieships/repo-gates/ci-audit@<sha>`) runs
`repo-gates ci-audit --report-issue` the same way, from the action's own checkout with
`python3 -P`. Inputs: `workflow`, `runs` (150), `event` (`pull_request`; empty for every
event), `token` and `issue-title` (`CI over budget`). The step fails when the audit
fails, after filing or commenting on the issue, and on exit 2 without filing.

`metrics/action.yml` (`uses: sophieships/repo-gates/metrics@<sha>`) runs `repo-gates metrics
check` the same way, in the caller's checkout, and fails when the check fails. The runner
downloads the action like any other, so a job on a GitHub-hosted runner can run the
ratchet without credentials for a private fork of repo-gates. A job that installs repo-gates with
`uvx --from git+https://…` cannot. The job installs the tools its metrics call first.

`metrics-report/action.yml` runs `repo-gates metrics report --report-issue` in the
caller's checkout. It takes `token` (the workflow token by default) and `issue-title`
(`Metrics behind schedule`). The job checks out the repository, installs the tools
its dated metrics use, and grants `contents: read` and `issues: write`.

`train/action.yml` (`uses: sophieships/repo-gates/train@<sha>`) runs `repo-gates train`
the same way. Inputs are `workflow`, `check` (`CI success`), `label` (`queue`),
`priority-label` (`queue-priority`), `max-batch` (5), `wait` (0), `hosted-authors`,
`hosted-input`, `targeted-input` (all empty by default), `stacked` (`false`), and `token`.
It reads GitHub only, so its job needs no checkout.

## Development

```
make test    # unittest, building throwaway git repositories
```

`make test` needs `node` on PATH: without it the madge stand-ins exit 127 and their tests fail.

## License

MIT; see [LICENSE](LICENSE).
