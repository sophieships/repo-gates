"""The file-size cap: refuse a change that makes a file too large to read whole.

A file at or under the cap passes. A file over it:

- with an allowance (a file judged to be one unit) passes up to the allowance, which
  counts at most allowance_max bytes;
- else with a ceiling (a file that was over the cap when ceilings began) passes up to
  the ceiling;
- else fails when it is new, crossed the cap in this change, or grew.

A renamed file is compared with its size under its old name, or is new if its old
path was skipped.

Limits come from the change's own .repo-gates.toml; `repo-gates guard` refuses a pull
request that loosens them. Paths marked binary, -diff, linguist-generated,
linguist-vendored or -size-cap are skipped.
"""

from __future__ import annotations

from . import classes, gitio
from .config import Config
from .messages import NO_SHRINK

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
at most {{allowance_max:,}} bytes. Say in the pull request why it is one unit. CI refuses
the pull request until Sophie applies the ratchet-loosen label. Never raise a ceiling."""


def changed_paths(before: str, after: str | None) -> list[tuple[str, str]]:
    """Return (path, path before the change) for each added, modified or renamed file."""
    args = ["diff", "--no-ext-diff", "--no-relative", "--name-status", "-z", "-M", "--diff-filter=AMR", before]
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
    """Return {path: (bytes, "allowance" or "ceiling")}; an allowance overrides a ceiling."""
    allowed = {p: (n, "ceiling") for p, n in config.ceilings.items()}
    allowed.update({p: (min(n, config.allowance_max), "allowance") for p, n in config.allowances.items()})
    return allowed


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
        if size is None or size <= config.cap:
            continue
        if path in allowed:
            limit, kind = allowed[path]
            if size > limit:
                found.append((path, size, f"{kind} {limit:,} bytes"))
            continue
        # A file renamed from an exempt path was never held to the cap: it is new to it.
        exempt_source = source != path and is_skipped(source_attrs.get(source, {}))
        old = None if exempt_source else gitio.blob_size(before, source)
        if old is None:
            found.append((path, size, "new file"))
        elif old <= config.cap or size > old:
            found.append((path, size, f"was {old:,} bytes"))
    return found


def run(before: str, after: str | None, config: Config) -> int:
    found = failures(before, after, config)
    if not found:
        print(f"No changed file is over its limit (cap {config.cap:,} bytes).")
        return 0
    print(f"File size cap: {config.cap:,} bytes, about {config.cap // 37:,} lines.\n")
    for path, size, why in found:
        lines = (gitio.read_file(after, path) or b"").count(b"\n")
        print(f"  {path}: {size:,} bytes, {lines:,} lines ({why})")
    print(ADVICE.format(allowance_max=config.allowance_max))
    return 1
