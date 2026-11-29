"""`repo-gates file-size --ceilings`: rewrite [file_size.ceilings] from the files at HEAD.

Each ceiling becomes min(ceiling, size + HEADROOM), HEADROOM being file_size.HEADROOM. A
ceiling is dropped when its file is deleted, at or under the cap, or skipped by its
attributes. With init, every other file over the cap that has neither an allowance nor
a ceiling gets size + HEADROOM.

The table is written sorted by path by tomltable, and the rest of .repo-gates.toml keeps
its bytes. A path that is not valid UTF-8 cannot be a TOML key, so it gets no ceiling
and stays held to its size.
"""

from __future__ import annotations

from . import config, file_size, gitio, guard, tomltable

TABLE = ("file_size", "ceilings")


def tightened(cfg: config.Config, init: bool) -> dict[str, int]:
    """Return the ceilings the files at HEAD allow, sorted by path."""
    over = {path: n for path, n in gitio.blob_sizes("HEAD").items() if n > file_size.CAP}
    attrs = gitio.attributes(sorted(over), "HEAD")
    governed = {path: n for path, n in over.items()
                if not file_size.is_skipped(attrs.get(path, {})) and _is_utf8(path)}
    ceilings = {path: min(n, governed[path] + file_size.HEADROOM) for path, n in cfg.ceilings.items() if path in governed}
    if init:
        for path, n in governed.items():
            if path not in cfg.allowances and path not in ceilings:
                ceilings[path] = n + file_size.HEADROOM
    return dict(sorted(ceilings.items()))


def _is_utf8(path: str) -> bool:
    """False for a path git gave as bytes that are not UTF-8 (decoded with surrogateescape)."""
    return not any("\udc80" <= c <= "\udcff" for c in path)


def run(init: bool) -> int:
    path = config.worktree_path()
    source = tomltable.read(path)
    cfg = config.parse(source, config.PATH)
    old, ceilings = cfg.ceilings, tightened(cfg, init)
    tomltable.write(path, source, {TABLE: ceilings})
    lowered = sum(1 for p, n in ceilings.items() if p in old and n < old[p])
    added = len(ceilings.keys() - old.keys())
    print(f"{config.PATH}: {len(ceilings):,} ceilings; {lowered:,} lowered, "
          f"{len(old.keys() - ceilings.keys()):,} dropped, {added:,} added.")
    if added:
        print(f"The guard counts each added ceiling as loosening the gates: the pull request needs the "
              f"`{guard.LABEL}` label; the repository's AGENTS.md says who applies it.")
    return 0
