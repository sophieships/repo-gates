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

CHECKPOINT = 600
BLOCK = 1200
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
The orchestrator runs one reduction pass: a fresh size reviewer given
https://github.com/sophieships/repo-gates/blob/main/docs/size-review.md; you apply what it
returns and measure again.

{NO_SHRINK}

If it is still over the block after one pass, defer the ticket and report the size line
and, for each allowed move, why it does not apply. Only the repository owner approves: the
`{APPROVAL_LABEL}` label on the pull request, or on the issue it closes with a body line
`Size estimate: N` (that covers up to 2N new lines). Re-run this job once the label is on."""


@dataclass
class Measure:
    new: int = 0
    moved: int = 0
    deleted: int = 0
    tests: int = 0
    docs: int = 0
    generated: int = 0
    production_files: list[diffcount.FileCount] = field(default_factory=list)

    def line(self) -> str:
        return (
            f"new {self.new:,} · moved {self.moved:,} · deleted {self.deleted:,} · "
            f"tests {self.tests:,} · docs {self.docs:,} · generated {self.generated:,} "
            f"(checkpoint {CHECKPOINT:,}, block {BLOCK:,})"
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


def approval(new: int, pr: github.PullRequest | None) -> tuple[bool, list[str]]:
    """Decide whether a change of `new` lines over the block is approved; explain why."""
    if pr is None:
        return False, ["No pull request to check: open the draft pull request, or pass --pr N."]
    if APPROVAL_LABEL in pr.labels:
        return True, [f"Approved by the `{APPROVAL_LABEL}` label on pull request #{pr.number}."]
    notes = [f"Pull request #{pr.number} has no `{APPROVAL_LABEL}` label."]
    for issue in pr.closing_issues:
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
    return False, notes


def find_pr(pr_number: int | None) -> github.PullRequest | None:
    """Read the pull request whose labels and closing issues may approve the size."""
    if pr_number is None:
        pr_number = github.current_branch_pr()
    return github.pull_request(pr_number) if pr_number is not None else None


def run(base: str, head: str, config: Config, pr_number: int | None) -> int:
    result = measure(gitio.merge_base(base, head), head)
    print(result.line())
    for c in result.production_files[:TOP_FILES]:
        print(f"  {c.new:>6,} new {c.moved:>6,} moved  {c.path}")
    if result.new > CHECKPOINT:
        print(f"\nOver the checkpoint ({CHECKPOINT:,}). {CHECKPOINT_QUESTION}")
    if result.new <= BLOCK:
        return 0

    try:
        approved, notes = approval(result.new, find_pr(pr_number))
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
