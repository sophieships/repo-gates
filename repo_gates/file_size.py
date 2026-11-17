"""The file-size cap: refuse a change that makes a file too large to read whole.

A file at or under the cap passes. A file over it:

- with an allowance (a file judged to be one unit) passes up to the allowance, which
  counts at most ALLOWANCE_MAX bytes;
- else fails when it is new or crossed the cap in this change;
- else, with a ceiling, fails when it is over the ceiling and grew. A ceiling has no
  maximum, and a file already over a ceiling set too low is held to its size;
- else fails when it grew.

A renamed file is compared with its size under its old name, or is new if its old
path was skipped.

In CI (--range) a changed file over the cap with a ceiling and no allowance also fails
when the ceiling is more than 2 * HEADROOM above its size: a file that shrank must have
its ceiling lowered in the same change, or it could grow back without review.

Allowances and ceilings come from the change's own .repo-gates.toml; `repo-gates guard`
refuses a pull request that adds or raises one. `repo-gates file-size --ceilings` lowers
each ceiling to its file's size + HEADROOM (ceilings.py). Paths marked binary, -diff,
linguist-generated, linguist-vendored or -size-cap are skipped.
"""

from __future__ import annotations

from . import classes, gitio
from .config import Config
from .messages import NO_SHRINK

CAP = 20_000
ALLOWANCE_MAX = 37_000
HEADROOM = 4_000

ADVICE = f"""
Split each file before committing. {NO_SHRINK}

Find the seam: a group of functions, classes or tests that change together and share
little with the rest of the file. Move that group whole into a new module named after
what it is, and keep the old module's interface small.

- Python module: move one type with its functions, or one pipeline stage, into a
  sibling module.
- Web router: keep handlers thin. Move query and rule logic into a service module, or
  split the router by resource.
- Database models: one module per aggregate (a table and the tables that exist only
  under it). Keep whatever import registers it with the migration tool.
- UI component: move each sub-component, hook, schema and large data literal into its
  own file beside the parent.
- Test file: one file per behaviour under test. Move shared factories and fixtures to
  the existing test helper module.

Update every import in the same commit; do not add a re-export shim or barrel file. A
generated file takes linguist-generated in .gitattributes instead. Do not use
--no-verify: CI runs this check.

A file that is one unit, where every part changes for the same reason and a split would
scatter it, may instead get an entry under [file_size.allowances] in .repo-gates.toml of
at most {ALLOWANCE_MAX:,} bytes. Say in the pull request why it is one unit. CI refuses
the pull request until the repository owner applies the ratchet-loosen label."""


def changed_paths(before: str, after: str | None) -> list[tuple[str, str]]:
    """Return (path, path before the change) for each added, modified, renamed or
    type-changed file (a symlink replaced by a regular file, for example)."""
    args = ["diff", "--no-ext-diff", "--no-relative", "--name-status", "-z", "-M", "--diff-filter=AMRT", before]
    if after is None:
        args.insert(1, "--cached")
    else:
        args.append(after)
    fields = gitio.git("-c", "core.quotePath=false", *args).decode(errors="surrogateescape").split("\0")
    paths = []
    i = 0
    while i < len(fields) - 1:
        if fields[i].startswith("R"):
            paths.append((fields[i + 2], fields[i + 1]))
            i += 3
        else:
            paths.append((fields[i + 1], fields[i + 1]))
            i += 2
    return paths


def is_skipped(attrs: dict[str, str]) -> bool:
    return classes.is_generated(attrs) or attrs.get("size-cap") == "unset"


def limits(config: Config) -> dict[str, tuple[int, str]]:
    """Return {path: (bytes, kind)} for each file with a limit: its allowance, counted at
    most ALLOWANCE_MAX, else its ceiling."""
    found = {path: (n, "ceiling") for path, n in config.ceilings.items()}
    found.update((path, (min(n, ALLOWANCE_MAX), "allowance")) for path, n in config.allowances.items())
    return found


def failures(before: str, after: str | None, config: Config) -> list[tuple[str, int, str]]:
    """Return (path, size, reason) for each file over its limit; after None is the index."""
    changed = changed_paths(before, after)
    attrs = gitio.attributes([path for path, _ in changed], after)
    source_attrs = gitio.attributes([source for path, source in changed if source != path], before)
    allowed = limits(config)
    found = []
    for path, source in changed:
        if is_skipped(attrs.get(path, {})):
            continue
        size = gitio.blob_size(after, path)
        if size is None or size <= CAP:
            continue
        limit, kind = allowed.get(path, (None, None))
        if kind == "allowance":
            if size > limit:
                found.append((path, size, f"allowance {limit:,} bytes"))
            continue
        # A file renamed from an exempt path was never held to the cap: it is new to it.
        exempt_source = source != path and is_skipped(source_attrs.get(source, {}))
        old = None if exempt_source else gitio.blob_size(before, source)
        if old is None:
            found.append((path, size, "new file"))
        elif old <= CAP:
            found.append((path, size, f"was {old:,} bytes"))
        elif kind == "ceiling":
            if size > limit and size > old:
                found.append((path, size, f"ceiling {limit:,} bytes"))
        elif size > old:
            found.append((path, size, f"was {old:,} bytes"))
    return found


def stale_ceilings(before: str, after: str, config: Config) -> list[tuple[str, int, int]]:
    """Return (path, size, ceiling) for each changed file over the cap whose ceiling, with
    no allowance, is more than 2 * HEADROOM above its size."""
    paths = [path for path, _ in changed_paths(before, after)
             if path in config.ceilings and path not in config.allowances]
    attrs = gitio.attributes(paths, after)
    found = []
    for path in paths:
        size = gitio.blob_size(after, path)
        ceiling = config.ceilings[path]
        if (not is_skipped(attrs.get(path, {})) and size is not None and size > CAP
                and ceiling > size + 2 * HEADROOM):
            found.append((path, size, ceiling))
    return found


def run(before: str, after: str | None, config: Config) -> int:
    """Check the change; after None is the index, and only CI (after a commit) checks
    for stale ceilings, because `--ceilings` reads the committed files."""
    found = failures(before, after, config)
    stale = stale_ceilings(before, after, config) if after is not None else []
    if not found and not stale:
        print(f"No changed file is over its limit (cap {CAP:,} bytes).")
        return 0
    if found:
        print(f"File size cap: {CAP:,} bytes, about {CAP // 37:,} lines.\n")
        for path, size, why in found:
            lines = (gitio.read_file(after, path) or b"").count(b"\n")
            print(f"  {path}: {size:,} bytes, {lines:,} lines ({why})")
        print(ADVICE)
    if stale:
        if found:
            print()
        print(f"A ceiling more than {2 * HEADROOM:,} bytes above its file's size lets the file grow "
              "back without review. Lower each in [file_size.ceilings]:\n")
        for path, size, ceiling in stale:
            print(f"  {path}: {size:,} bytes, ceiling {ceiling:,}; set it to {size + HEADROOM:,}")
        print("\n`repo-gates file-size --ceilings` writes these values from the committed files. "
              "Lowering a ceiling needs no label.")
    return 1
