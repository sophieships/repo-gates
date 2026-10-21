"""The PR-size gate: count new production lines and hold a change over the block.

Every changed line falls in one class. Only new production lines meet the thresholds:

- new: added lines in production files that git does not detect as moved
- moved: added lines in production files that git detects as moved from elsewhere in the
  change; the lines removed from the old place are not counted again
- deleted: removed lines that are not part of a move, outside generated files
- tests, docs: added lines in test files, and in doc and fixture files
- generated: added lines in generated, vendored or binary files

Copied code without a matching removal is not a move, so it counts as new.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import classes, diffcount, github, gitio
from .config import Config
from .messages import NO_SHRINK

APPROVAL_LABEL = "size-ok"
ESTIMATE = re.compile(r"^[\s>*_-]*size estimate[*_\s]*:[*_\s]*~?\s*(\d[\d,]*)", re.IGNORECASE | re.MULTILINE)
TOP_FILES = 10

CHECKPOINT_QUESTION = (
    "Does part of this stand on its own (a shared model, a refactor, something another lane "
    "will build on)? If so, land it first. Otherwise continue and say why in one line of "
    "your handoff."
)

BLOCK_MESSAGE = f"""
Over the block without approval. Stop adding scope and do not mark the pull request ready.
One reduction pass, then report. Each allowed move makes the code better, and that is why
it also makes it smaller:

  1. Land a standalone part first: a shared model, a preparatory refactor, or a vertical
     slice that works and is tested on its own (its own ticket with acceptance criteria).
     The rest rebases onto it.
  2. Reuse what exists: replace new code that duplicates an existing function, hook or
     component.
  3. Cut what the ticket did not ask for: speculative options, unused parameters,
     abstractions with one caller, extras beyond the acceptance criteria. An extra worth
     having becomes its own issue.
  4. Separate mechanical change from behaviour change: renames, moves and codemods go in
     their own pull request.

Forbidden moves, which make the code shorter without making it better:

  - compacting code or tests
  - merging tests or adding helpers to save lines
  - stripping docs or comments
  - dropping an acceptance criterion
  - a split whose first pull request does not work alone: a layer, code with no caller
    until the next pull request, or two live APIs without a tracker
  - reclassifying paths (size-class or generated marks in .gitattributes)

{NO_SHRINK}

If it is still over the block after one pass, defer the ticket and report the size line
and, for each allowed move, why it does not apply. Only Sophie approves: the `{APPROVAL_LABEL}`
label on the pull request, or on the issue it closes with a body line `Size estimate: N`
(that covers up to 2N new lines). Re-run this job after she does."""


@dataclass
class Measure:
    new: int = 0
    moved: int = 0
    deleted: int = 0
    tests: int = 0
    docs: int = 0
    generated: int = 0
    production_files: list[diffcount.FileCount] = field(default_factory=list)

    def line(self, config: Config) -> str:
        return (
            f"new {self.new:,} · moved {self.moved:,} · deleted {self.deleted:,} · "
            f"tests {self.tests:,} · docs {self.docs:,} · generated {self.generated:,} "
            f"(checkpoint {config.checkpoint:,}, block {config.block:,})"
        )


def measure(merge_base: str, head: str) -> Measure:
    """Classify every changed line between merge_base and head."""
    counts = diffcount.count(merge_base, head)
    attrs = gitio.attributes([c.path for c in counts], head)
    result = Measure()
    for c in counts:
        kind = classes.classify(c.path, attrs.get(c.path, {}))
        if kind == classes.GENERATED:
            result.generated += c.new + c.moved
            continue
        result.deleted += c.removed
        if kind == classes.PRODUCTION:
            result.new += c.new
            result.moved += c.moved
            if c.new or c.moved:
                result.production_files.append(c)
        elif kind == classes.TESTS:
            result.tests += c.new + c.moved
        else:
            result.docs += c.new + c.moved
    result.production_files.sort(key=lambda c: (-c.new, -c.moved, c.path))
    return result


def estimate(body: str) -> int | None:
    match = ESTIMATE.search(body)
    return int(match.group(1).replace(",", "")) if match else None


def approval(new: int, pr: github.PullRequest | None, issues: list[github.Issue]) -> tuple[bool, list[str]]:
    """Decide whether a change of `new` lines over the block is approved; explain why."""
    notes = []
    if pr is not None:
        if APPROVAL_LABEL in pr.labels:
            return True, [f"Approved by the `{APPROVAL_LABEL}` label on pull request #{pr.number}."]
        notes.append(f"Pull request #{pr.number} has no `{APPROVAL_LABEL}` label.")
    for issue in issues:
        if APPROVAL_LABEL not in issue.labels:
            notes.append(f"Issue #{issue.number} has no `{APPROVAL_LABEL}` label.")
            continue
        n = estimate(issue.body)
        if n is None:
            notes.append(f"Issue #{issue.number} has `{APPROVAL_LABEL}` but no `Size estimate: N` line.")
        elif new <= 2 * n:
            return True, [
                f"Approved by `{APPROVAL_LABEL}` on issue #{issue.number}: size estimate {n:,} "
                f"covers up to {2 * n:,} new lines."
            ]
        else:
            notes.append(
                f"Issue #{issue.number} has `{APPROVAL_LABEL}` with size estimate {n:,}, which "
                f"covers up to {2 * n:,} new lines; this change has {new:,}."
            )
    if pr is None and not issues:
        notes.append("No pull request or issue to check: pass --pr N, or --issue N before a pull request exists.")
    return False, notes


def approvers(pr_number: int | None, issue_number: int | None) -> tuple[github.PullRequest | None, list[github.Issue]]:
    """Read the pull request and the issues whose labels may approve the size."""
    if pr_number is None and issue_number is None:
        pr_number = github.current_branch_pr()
    pr = github.pull_request(pr_number) if pr_number is not None else None
    issues = list(pr.closing_issues) if pr else []
    if issue_number is not None and all(i.number != issue_number for i in issues):
        issues.append(github.issue(issue_number))
    return pr, issues


def run(base: str, head: str, config: Config, pr_number: int | None, issue_number: int | None) -> int:
    result = measure(gitio.merge_base(base, head), head)
    print(result.line(config))
    for c in result.production_files[:TOP_FILES]:
        print(f"  {c.new:>6,} new {c.moved:>6,} moved  {c.path}")
    if result.new > config.checkpoint:
        print(f"\nOver the checkpoint ({config.checkpoint:,}). {CHECKPOINT_QUESTION}")
    if result.new <= config.block:
        return 0

    try:
        approved, notes = approval(result.new, *approvers(pr_number, issue_number))
    except gitio.GateError as exc:
        # In a notice-only week a missing token scope must not block; report it and pass.
        if not config.notice_only:
            raise
        approved, notes = False, [f"Could not look up approval: {exc}"]
    print()
    print("\n".join(notes))
    if approved:
        return 0
    print(BLOCK_MESSAGE)
    if config.notice_only:
        print("\nsize.notice_only is true in .repo-gates.toml, so this run passes.")
        return 0
    return 1
