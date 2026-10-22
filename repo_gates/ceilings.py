"""`repo-gates file-size --ceilings`: rewrite [file_size.ceilings] from the files at HEAD.

Each ceiling becomes min(ceiling, size + HEADROOM), HEADROOM being file_size.HEADROOM. A
ceiling is dropped when its file is deleted, at or under the cap, or skipped by its
attributes. With init, every other file over the cap that has neither an allowance nor
a ceiling gets size + HEADROOM.

The table is written sorted by path, and the rest of .repo-gates.toml keeps its bytes.
The table's entries run from the first `path = bytes` line after its header to the last
one before the next line that starts with `[`; ceilings are integers, so no value spans
lines. Comments and blank lines before the first entry and after the last stay where
they are, and so does an entry's trailing comment while its path keeps a ceiling;
comment lines between entries are dropped. Without a header, the table is appended at
the end of the file. A path that is not valid UTF-8 cannot be a TOML key, so it gets no
ceiling and stays held to its size. The rewritten file must parse to the old one with
only the ceilings changed, or nothing is written; it replaces the old file in one rename.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib

from . import config, file_size, gitio, guard
from .gitio import GateError

HEADER = re.compile(r'^\s*\[\s*"?file_size"?\s*\.\s*"?ceilings"?\s*\]\s*(#.*)?$')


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


def _toml(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _trailing_comment(line: str) -> tuple[str, str] | None:
    """Return (path, the comment with the spaces before it) for an entry line, or None.

    The comment starts at the first `#` before which the line parses to the same entry,
    so a `#` inside a quoted path is not taken for one.
    """
    text = line.rstrip("\r\n")
    entry = _toml(text)
    if not entry or len(entry) != 1:
        return None
    for i, char in enumerate(text):
        if char == "#" and _toml(text[:i]) == entry:
            return next(iter(entry)), text[len(text[:i].rstrip()):]
    return None


def _key(path: str) -> str:
    # json.dumps leaves DEL unescaped, and TOML forbids it raw in a basic string.
    return json.dumps(path, ensure_ascii=False).replace("\x7f", "\\u007f")


def rewrite(source: str, ceilings: dict[str, int]) -> str:
    """Return source with its [file_size.ceilings] entries replaced by ceilings."""
    lines = [line for line in re.split(r"(?<=\n)", source) if line]
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    header = next((i for i, line in enumerate(lines) if HEADER.match(line.rstrip("\r\n"))), None)
    if header is None:
        entries = [f"{_key(path)} = {n}{newline}" for path, n in sorted(ceilings.items())]
        if not entries:
            return source
        if source and not source.endswith("\n"):
            source += newline
        return source + (newline if source else "") + "[file_size.ceilings]" + newline + "".join(entries)
    end = next((i for i in range(header + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    body = [i for i in range(header + 1, end) if lines[i].strip() and not lines[i].lstrip().startswith("#")]
    first, last = (body[0], body[-1] + 1) if body else (header + 1, header + 1)
    comments = dict(found for i in body if (found := _trailing_comment(lines[i])))
    entries = [f"{_key(path)} = {n}{comments.get(path, '')}{newline}" for path, n in sorted(ceilings.items())]
    if entries and not lines[first - 1].endswith("\n"):
        lines[first - 1] += newline
    return "".join(lines[:first] + entries + lines[last:])


def _check(source: str, result: str, ceilings: dict[str, int]) -> None:
    expected = tomllib.loads(source)
    if ceilings or "ceilings" in expected.get("file_size", {}):
        expected.setdefault("file_size", {})["ceilings"] = ceilings
    try:
        same = tomllib.loads(result) == expected
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise GateError(f"{config.PATH}: cannot find where [file_size.ceilings] starts and ends; write it "
                        "as its own table, one \"path\" = bytes per line, and run this again")


def _replace(path: str, data: bytes) -> None:
    """Write data to a new file beside path and rename it over path, so a failure leaves
    path as it was."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def run(init: bool) -> int:
    path = os.path.join(gitio.text("rev-parse", "--show-toplevel").strip(), config.PATH)
    try:
        with open(path, encoding="utf-8", newline="") as f:
            source = f.read()
    except FileNotFoundError:
        source = ""
    cfg = config.parse(source, config.PATH)
    old, ceilings = cfg.ceilings, tightened(cfg, init)
    result = rewrite(source, ceilings)
    _check(source, result, ceilings)
    if result != source:
        _replace(path, result.encode("utf-8"))
    lowered = sum(1 for p, n in ceilings.items() if p in old and n < old[p])
    added = len(ceilings.keys() - old.keys())
    print(f"{config.PATH}: {len(ceilings):,} ceilings; {lowered:,} lowered, "
          f"{len(old.keys() - ceilings.keys()):,} dropped, {added:,} added.")
    if added:
        print(f"The guard counts each added ceiling as loosening the gates: the pull request needs the "
              f"`{guard.LABEL}` label, which only Sophie applies.")
    return 0
