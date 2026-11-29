"""Rewrite tables of `key = integer` entries in .repo-gates.toml and keep every other byte.

The table's entries run from the first `key = value` line after its header to the last
one before the next line that starts with `[`; the values are integers, so no value
spans lines. Comments and blank lines before the first entry and after the last stay
where they are, and so does an entry's trailing comment while its key stays; comment
lines between entries are dropped. Without a header, the table is appended at the end
of the file. Each rewrite must parse to the previous contents with only its table
changed. The validated result replaces the old file in one rename.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from pathlib import Path

from . import config
from .gitio import GateError

BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _nested(parts: tuple[str, ...]) -> dict:
    """{"a": {"b": {}}} for ("a", "b"): what a header line for that table parses to."""
    table: dict = {}
    for part in reversed(parts):
        table = {part: table}
    return table


def _trailing_comment(line: str) -> tuple[str, str] | None:
    """Return (key, the comment with the spaces before it) for an entry line, or None.

    The comment starts at the first `#` before which the line parses to the same entry,
    so a `#` inside a quoted key is not taken for one.
    """
    text = line.rstrip("\r\n")
    entry = _toml(text)
    if not entry or len(entry) != 1:
        return None
    for i, char in enumerate(text):
        if char == "#" and _toml(text[:i]) == entry:
            return next(iter(entry)), text[len(text[:i].rstrip()):]
    return None


def key(name: str) -> str:
    # json.dumps leaves DEL unescaped, and TOML forbids it raw in a basic string.
    return json.dumps(name, ensure_ascii=False).replace("\x7f", "\\u007f")


def header(parts: tuple[str, ...]) -> str:
    return "[" + ".".join(p if BARE_KEY.match(p) else key(p) for p in parts) + "]"


def rewrite(source: str, parts: tuple[str, ...], entries: dict[str, int]) -> str:
    """Return source with the entries of the table at parts replaced by entries."""
    lines = [line for line in re.split(r"(?<=\n)", source) if line]
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    want = _nested(parts)
    start = next((i for i, line in enumerate(lines)
                  if line.lstrip().startswith("[") and _toml(line) == want), None)
    if start is None:
        new = [f"{key(name)} = {n}{newline}" for name, n in sorted(entries.items())]
        if not new:
            return source
        if source and not source.endswith("\n"):
            source += newline
        return source + (newline if source else "") + header(parts) + newline + "".join(new)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    body = [i for i in range(start + 1, end) if lines[i].strip() and not lines[i].lstrip().startswith("#")]
    first, last = (body[0], body[-1] + 1) if body else (start + 1, start + 1)
    comments = dict(found for i in body if (found := _trailing_comment(lines[i])))
    new = [f"{key(name)} = {n}{comments.get(name, '')}{newline}" for name, n in sorted(entries.items())]
    if new and not lines[first - 1].endswith("\n"):
        lines[first - 1] += newline
    return "".join(lines[:first] + new + lines[last:])


def _check(source: str, result: str, parts: tuple[str, ...], entries: dict[str, int]) -> None:
    expected = tomllib.loads(source)
    parent, present = expected, True
    for part in parts[:-1]:
        if part not in parent:
            present = False
            if not entries:
                break
            parent[part] = {}
        parent = parent[part]
    if entries or (present and parts[-1] in parent):
        parent[parts[-1]] = entries
    try:
        same = tomllib.loads(result) == expected
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        raise GateError(f"{config.PATH}: cannot find where {header(parts)} starts and ends; write it "
                        "as its own table, one key = value per line, and run this again")


def _replace(path: Path, data: bytes) -> None:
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


def read(path: Path) -> str:
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def write(path: Path, source: str, tables: dict[tuple[str, ...], dict[str, int]]) -> None:
    result = source
    for parts, entries in tables.items():
        rewritten = rewrite(result, parts, entries)
        _check(result, rewritten, parts, entries)
        result = rewritten
    if result != source:
        _replace(path, result.encode("utf-8"))
