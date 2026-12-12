"""The guard: refuse a change that loosens the gates without the `ratchet-loosen` label.

Compares head with merge-base(base, head). Loosening is any of:

- notice_only turned on in .repo-gates.toml;
- an allowance added or raised: above the old allowance, or above the cap when there
  was none, whatever the ceilings say;
- a ceiling added or raised: above the old ceiling, or, when there was none, above the
  larger of the cap and the file's size at the merge base, whatever the allowances say;
- a [public_text] allow entry added, or a [public_text.patterns] pattern changed or removed;
- a file renamed onto a path that has a ceiling, new or old;
- a file whose allowance was removed, or a renamed file, that may grow larger under
  head's limit for its head path than under the merge base's limit for its old path.
  A limit is the allowance (counted at most ALLOWANCE_MAX), else the cap when the
  file is held inside it, else the larger of the ceiling and the size the file is held
  to (the smaller of its sizes at the merge base and at head). This catches a removed allowance that leaves
  a higher ceiling or a size over the old allowance, and a rename onto a path with a
  higher allowance;
- a file at head that is production, or inside the file-size cap, under the merge
  base's attributes and is not under head's (a rule added, removed or reordered);
- a file inside the file-size cap at the merge base renamed onto a path head's
  attributes skip;
- a .gitattributes rule added that sets size-class (other than production), binary,
  -diff, linguist-generated, linguist-vendored or -size-cap, directly or through an
  [attr] macro, which also catches a rule written before the files it will cover;
- a change to `version` or to the workflow's `sophieships/repo-gates@<sha>` pin: a new
  pin is new rule code, and the guard does not check that the SHA is on repo-gates main;
- fewer repo-gates steps in .github/workflows than before, or any other edit inside a
  repo-gates step (an added `if:` or `continue-on-error:`, for example). A step runs
  from its `- ` line to the next line at the same indentation or less; blank and
  comment-only lines never end it;
- a metrics baseline value moved away from its target or dropped, a split group changed
  or dropped, an ignore list grown, any edit to an ignore list's file other than removing
  entries from one that sets removals_tighten, removals_tighten turned on, a metric or
  ignore list changed or removed, the [metrics] table added, changed or removed, or a
  config, baseline or ignore-list file that is not a regular file at head, or a metric
  cwd or node_bin that is not a plain directory there, or a path added or changed since
  the merge base that is under node_bin or is, or is inside, a node_modules or .venv
  directory; a change that adds [metrics] is judged by every such path at head
  (metrics.loosenings);
- a [ci_budget] job or slot wait budget raised or removed, min_runs raised, or the
  [ci_budget] table removed.

A pin that is not a full commit SHA, or that differs from `version`, fails whatever the
labels say.
"""

from __future__ import annotations

import re
from collections import Counter

from . import config as config_module
from . import classes, file_size, github, gitio, metrics
from .config import Config

LABEL = "ratchet-loosen"
ACTION = "sophieships/repo-gates"
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*[\"']?sophieships/repo-gates(?:/[\w.-]+)*@([^\s\"'#]+)", re.MULTILINE)
WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
LOOSE_STATES = {
    ("binary", "set"),
    ("diff", "unset"),
    ("linguist-generated", "set"),
    ("linguist-generated", "true"),
    ("linguist-vendored", "set"),
    ("linguist-vendored", "true"),
    ("size-cap", "unset"),
}


def config_loosenings(old: Config, new: Config, merge_base: str) -> list[str]:
    """Allowances and ceilings are compared each on its own, so swapping one for the
    other is judged by what the new one allows."""
    found = []
    if new.notice_only and not old.notice_only:
        found.append("size.notice_only turned on")
    for path, n in sorted(new.allowances.items()):
        after = min(n, file_size.ALLOWANCE_MAX)
        before = min(old.allowances[path], file_size.ALLOWANCE_MAX) if path in old.allowances else file_size.CAP
        if after > before:
            found.append(f"file limit raised: {path} {before:,} -> {after:,} bytes (allowance)")
    for path, after in sorted(new.ceilings.items()):
        # Without a ceiling, an over-cap file is held to its size, so a new ceiling below
        # that size tightens.
        before = (old.ceilings[path] if path in old.ceilings
                  else max(file_size.CAP, gitio.blob_size(merge_base, path) or 0))
        if after > before:
            found.append(f"file limit raised: {path} {before:,} -> {after:,} bytes (ceiling)")
    for entry in sorted(set(new.public_text.allow) - set(old.public_text.allow), key=repr):
        found.append(f"public-text allow added: path {entry.path or 'any'}, line {entry.line or 'any'}")
    for name, pattern in sorted(old.public_text.patterns.items()):
        if name not in new.public_text.patterns:
            found.append(f"public-text pattern removed: {name}")
        elif new.public_text.patterns[name] != pattern:
            found.append(f"public-text pattern changed: {name}")
    return found


def _ci_limits(budget: config_module.CiBudget) -> dict[tuple[str, str], int]:
    limits = {(workflow, repr(job)): n for workflow, jobs in budget.jobs.items() for job, n in jobs.items()}
    limits.update({(workflow, "slot wait p95"): n for workflow, n in budget.slot_wait_p95.items()})
    return limits


def ci_budget_loosenings(old: Config, new: Config) -> list[str]:
    """A CI budget raised or removed, min_runs raised (fewer jobs judged), or the
    [ci_budget] table removed. Adding a budget or lowering one tightens."""
    found = ["[ci_budget] removed"] if old.ci_budget is not None and new.ci_budget is None else []
    # Without the table the audit runs with the defaults, so a table added with a higher
    # min_runs judges fewer jobs than before.
    before_budget = old.ci_budget or config_module.CiBudget()
    after = new.ci_budget or config_module.CiBudget()
    if after.min_runs > before_budget.min_runs:
        found.append(f"ci_budget.min_runs raised: {before_budget.min_runs} -> {after.min_runs}")
    now = _ci_limits(after)
    for (workflow, name), before in sorted(_ci_limits(before_budget).items()):
        limit = now.get((workflow, name))
        if limit is None:
            found.append(f"CI budget removed: {workflow} {name} ({before:,} s)")
        elif limit > before:
            found.append(f"CI budget raised: {workflow} {name} {before:,} -> {limit:,} s")
    return found


def _split_rule(line: str) -> tuple[str, list[str]] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith('"'):
        end = line.find('"', 1)
        while end > 0 and line[end - 1] == "\\":
            end = line.find('"', end + 1)
        if end < 0:
            return None
        return line[: end + 1], line[end + 1:].split()
    pattern, *fields = line.split()
    return pattern, fields


def _state(field: str) -> tuple[str, str]:
    if field.startswith("-"):
        return field[1:], "unset"
    if field.startswith("!"):
        return field[1:], "unspecified"
    if "=" in field:
        name, value = field.split("=", 1)
        return name, value
    return field, "set"


def attribute_rules(rev: str) -> set[str]:
    """Return every .gitattributes rule at rev that takes paths out of a gate's count.

    This catches a rule added ahead of the files it will cover; path_class_changes
    catches what a rule does to the files that exist. size-class=production only ever
    puts a path back in the count, so it is not listed.
    """
    rules: list[tuple[str, str, list[str]]] = []
    for path in gitio.list_files(rev):
        if path.rsplit("/", 1)[-1] != ".gitattributes":
            continue
        for line in (gitio.read_file(rev, path) or b"").decode(errors="replace").splitlines():
            parsed = _split_rule(line)
            if parsed:
                rules.append((path, *parsed))

    macros = {pattern[len("[attr]"):]: fields for _, pattern, fields in rules if pattern.startswith("[attr]")}
    loose_macros = {"binary"}

    def loosens(fields: list[str]) -> bool:
        for field in fields:
            name, state = _state(field)
            if (name, state) in LOOSE_STATES or (name == "size-class" and state not in ("unspecified", "production")):
                return True
            if state == "set" and name in loose_macros:
                return True
        return False

    changed = True
    while changed:
        changed = False
        for name, fields in macros.items():
            if name not in loose_macros and loosens(fields):
                loose_macros.add(name)
                changed = True
    return {f"{path}: {pattern} {' '.join(fields)}" for path, pattern, fields in rules if loosens(fields)}


def path_class_changes(merge_base: str, head: str, renames: list[tuple[str, str]]) -> list[str]:
    """Classify every file at head under merge_base's attributes and under head's, and
    return each one that left production or left the file-size cap. Each (path, source)
    rename is also judged by its source under merge_base's attributes, because a path
    exempt under both would hide a governed file moved onto it."""
    paths = gitio.list_files(head)
    old_attrs, new_attrs = gitio.attributes(paths, merge_base), gitio.attributes(paths, head)
    found = []
    for path in paths:
        old, new = old_attrs.get(path, {}), new_attrs.get(path, {})
        old_class, new_class = classes.classify(path, old), classes.classify(path, new)
        if old_class == classes.PRODUCTION and new_class != classes.PRODUCTION:
            found.append(f"path class changed: {path} {old_class} -> {new_class}")
        if not file_size.is_skipped(old) and file_size.is_skipped(new):
            found.append(f"left the file-size cap: {path}")
    source_attrs = gitio.attributes([source for _, source in renames], merge_base)
    for path, source in renames:
        if not file_size.is_skipped(source_attrs.get(source, {})) and file_size.is_skipped(new_attrs.get(path, {})):
            found.append(f"renamed out of the file-size cap: {source} -> {path}")
    return found


def _is_content(line: str) -> bool:
    """False for a blank or comment-only line, which YAML ignores whatever its indentation."""
    return bool(line.strip()) and not line.lstrip().startswith("#")


def _step_blocks(source: str) -> list[str]:
    """Return the text of each workflow step that uses the repo-gates action, pin masked.

    A step runs from its `- ` line to the next line at the same indentation or less;
    blank and comment-only lines never end it, and trailing ones are not part of it.
    """
    lines = source.splitlines()
    blocks = []
    for i, line in enumerate(lines):
        if not USES.match(line):
            continue
        uses_indent = len(line) - len(line.lstrip())
        start = i
        if not line.lstrip().startswith("- "):
            start = next((j for j in range(i - 1, -1, -1)
                          if lines[j].lstrip().startswith("- ")
                          and len(lines[j]) - len(lines[j].lstrip()) < uses_indent), i)
        dash = len(lines[start]) - len(lines[start].lstrip())
        end = start + 1
        while end < len(lines):
            text = lines[end]
            if _is_content(text) and len(text) - len(text.lstrip()) <= dash:
                break
            end += 1
        while not _is_content(lines[end - 1]):
            end -= 1
        block = "\n".join(l.rstrip() for l in lines[start:end]).rstrip()
        blocks.append(re.sub(r"(sophieships/repo-gates@)[^\s\"'#]+", r"\1<pin>", block))
    return blocks


def workflow_steps(rev: str) -> list[tuple[str, str, str]]:
    """Return (workflow path, pinned ref, masked step text) for each repo-gates step at rev."""
    steps = []
    for path in gitio.list_files(rev):
        if WORKFLOW.match(path):
            source = (gitio.read_file(rev, path) or b"").decode(errors="replace")
            refs = [m.group(1) for line in source.splitlines() if (m := USES.match(line))]
            steps.extend((path, ref, block) for ref, block in zip(refs, _step_blocks(source)))
    return steps


def pin_errors(new: Config, steps: list[tuple[str, str, str]]) -> list[str]:
    """Pins that are wrong whatever the labels: not a full SHA, or not the config's version."""
    errors = []
    for path, ref, _ in steps:
        if not config_module.SHA.match(ref):
            errors.append(f"{path} pins {ACTION}@{ref}; pin a full 40-character commit SHA")
        elif ref != new.version:
            errors.append(f"{path} pins {ACTION}@{ref} but {config_module.PATH} has version = {new.version!r}")
    return errors


def _limit(config: Config, path: str, held: int) -> int:
    """Bytes a file at path may reach under config: its allowance (counted at most
    ALLOWANCE_MAX), else the cap for a file held inside it, else the larger of its
    ceiling and the size it is held to. As in file_size.failures, a ceiling never lets
    a file cross the cap."""
    if path in config.allowances:
        return max(min(config.allowances[path], file_size.ALLOWANCE_MAX), file_size.CAP)
    if held <= file_size.CAP:
        return file_size.CAP
    return max(config.ceilings.get(path, 0), held)


def loosenings(old: Config, new: Config, merge_base: str, head: str,
               old_steps: list, new_steps: list) -> list[str]:
    found = config_loosenings(old, new, merge_base)
    renames = [(path, source) for path, source in file_size.changed_paths(merge_base, head) if source != path]
    found += [f"renamed onto a ceiling: {source} -> {path}" for path, source in renames if path in new.ceilings]
    # A ceiling never forces a shrink, so removing one never loosens.
    moved = {source: path for path, source in renames}
    removed = old.allowances.keys() - new.allowances.keys()
    for source in sorted(removed | moved.keys()):
        path = moved.get(source, source)
        before, after = gitio.blob_size(merge_base, source), gitio.blob_size(head, path)
        if before is None or after is None:
            continue
        old_limit = _limit(old, source, before)
        new_limit = _limit(new, path, min(before, after))
        if new_limit > old_limit:
            where = path if path == source else f"{source} -> {path}"
            found.append(f"file limit loosened: {where} {old_limit:,} -> {new_limit:,} bytes")
    found += [f".gitattributes rule added: {rule}" for rule in sorted(attribute_rules(head) - attribute_rules(merge_base))]
    found += path_class_changes(merge_base, head, renames)
    if new.version != old.version:
        found.append(f"repo-gates version changed: {old.version} -> {new.version}")
    old_refs, new_refs = sorted({r for _, r, _ in old_steps}), sorted({r for _, r, _ in new_steps})
    if new_steps and new_refs != old_refs:
        found.append(f"{ACTION} workflow pin changed: {', '.join(old_refs) or 'none'} -> {', '.join(new_refs)}")
    # A step that is only added adds a check, so only the old steps that are gone count.
    gone = Counter((p, b) for p, _, b in old_steps) - Counter((p, b) for p, _, b in new_steps)
    if len(new_steps) < len(old_steps):
        found.append(f"{ACTION} steps in .github/workflows: {len(old_steps)} -> {len(new_steps)}")
    elif gone:
        found.append(f"{ACTION} step changed in {', '.join(sorted({p for p, _ in gone}))}")
    return found + metrics.loosenings(old, new, merge_base, head) + ci_budget_loosenings(old, new)


def run(base: str, head: str, pr_number: int | None) -> int:
    merge_base = gitio.merge_base(base, head)
    try:
        old = config_module.load(merge_base)
    except config_module.UnknownKeyError as exc:
        raise gitio.GateError(f"{exc}\nThat is the base branch's config. Delete each key this "
                              "repo-gates version does not accept in a pull request of its own, "
                              "under the pin main has now, then move the pin.") from exc
    new = config_module.load(head)
    old_steps, new_steps = workflow_steps(merge_base), workflow_steps(head)
    errors = pin_errors(new, new_steps)
    found = loosenings(old, new, merge_base, head, old_steps, new_steps)
    if errors:
        print("The repo-gates pins are wrong; no label allows this:\n  " + "\n  ".join(errors))
    if not found:
        if not errors:
            print("The gates did not loosen.")
        return 1 if errors else 0
    listing = "\n  ".join(found)
    if pr_number is None:
        pr_number = github.current_branch_pr()
    labels = github.pull_request(pr_number).labels if pr_number is not None else frozenset()
    if LABEL in labels:
        print(f"The gates loosened, allowed by the `{LABEL}` label:\n  {listing}")
        return 1 if errors else 0
    print(
        f"This change loosens the gates:\n  {listing}\n\n"
        f"The `{LABEL}` label allows it; the repository's AGENTS.md says who applies it. Undo "
        f"the loosening, or say in the pull request what it loosens and why and re-run this job "
        f"once the label is on."
    )
    return 1
