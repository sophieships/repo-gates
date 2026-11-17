"""Count added, moved and removed lines per file with git's moved-line detection.

git colours a diff with --color-moved=blocks: a block of at least 20 alphanumeric
characters that is removed in one place and added in another gets the "moved" colours,
and --color-moved-ws=allow-indentation-change still matches it when its indentation
changed. The diff runs without the global and system git config, and every colour and
setting that could change the output is fixed on the command line over the repository's
own config, so a user's git config cannot change the count. It reads .gitattributes
from the `after` commit (git 2.41 or newer) and ignores core.attributesFile, so an
uncommitted `* -diff` cannot hide lines. (git before 2.40 turns off
moved-line detection whenever diff.external is set, even with --no-ext-diff; skipping
the global config covers the usual place it is set.)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from . import gitio

GREEN, MAGENTA, RED = "32", "35", "31"
CONFIG = {
    "color.diff.new": "green",
    "color.diff.newMoved": "magenta",
    "color.diff.newMovedAlternative": "magenta",
    "color.diff.newMovedDimmed": "magenta",
    "color.diff.newMovedAlternativeDimmed": "magenta",
    "color.diff.old": "red",
    "color.diff.oldMoved": "blue",
    "color.diff.oldMovedAlternative": "blue",
    "color.diff.oldMovedDimmed": "blue",
    "color.diff.oldMovedAlternativeDimmed": "blue",
    "color.diff.meta": "bold",
    "color.diff.frag": "yellow",
    "color.diff.func": "normal",
    "color.diff.context": "normal",
    "color.diff.whitespace": "normal",
    "core.quotePath": "false",
    "diff.noprefix": "false",
    "diff.mnemonicPrefix": "false",
    "diff.relative": "false",
    "diff.algorithm": "myers",
    "diff.indentHeuristic": "true",
    "diff.suppressBlankEmpty": "false",
    "safe.directory": "*",
    "core.attributesFile": os.devnull,
}
# Without the global config, actions/checkout's safe.directory entry is gone too; the
# command-line scope restores it for this read-only call.
ISOLATED = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
ARGS = (
    "diff",
    "--no-ext-diff",
    "--no-textconv",
    "--color=always",
    "--color-moved=blocks",
    "--color-moved-ws=allow-indentation-change",
    "--ws-error-highlight=none",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "-M",
)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
LINE = re.compile(r"^\x1b\[([0-9;]+)m([+-])")


@dataclass
class FileCount:
    path: str
    new: int = 0
    moved: int = 0
    removed: int = 0


def count(before: str, after: str) -> list[FileCount]:
    """Count lines per file between two commits. The path is the file's path after the
    change, or before it for a deleted file."""
    config = [arg for key, value in CONFIG.items() for arg in ("-c", f"{key}={value}")]
    # Read .gitattributes from `after`, as classification does, not from the working
    # tree. git before 2.41 has no --attr-source and reads the working tree.
    attr_source = [f"--attr-source={after}"] if gitio.git_version() >= (2, 41) else []
    out = gitio.git(*config, *attr_source, *ARGS, before, after, env=ISOLATED).decode(errors="surrogateescape")
    return parse(out)


def parse(out: str) -> list[FileCount]:
    files: list[FileCount] = []
    current: FileCount | None = None
    in_header = False
    old_path = new_path = None
    for line in out.splitlines():
        plain = ANSI.sub("", line)
        if plain.startswith("diff --git "):
            in_header, old_path, new_path, current = True, None, None, None
            continue
        if in_header:
            if plain.startswith("--- "):
                old_path = path_field(plain[4:], "a/")
            elif plain.startswith("+++ "):
                new_path = path_field(plain[4:], "b/")
            elif plain.startswith("@@"):
                in_header = False
                current = FileCount(new_path or old_path or "")
                files.append(current)
            continue
        match = LINE.match(line)
        if current is None or match is None:
            continue
        colour, sign = match.group(1), match.group(2)
        if sign == "+":
            if colour == GREEN:
                current.new += 1
            elif colour == MAGENTA:
                current.moved += 1
        elif colour == RED:
            current.removed += 1
    return files


def path_field(field: str, prefix: str) -> str | None:
    """The path in a `--- a/...` or `+++ b/...` diff header field; None for /dev/null."""
    field = field.rstrip("\t")
    if field == "/dev/null":
        return None
    if field.startswith('"'):
        field = _unquote(field)
    return field[len(prefix):] if field.startswith(prefix) else field


def _unquote(quoted: str) -> str:
    """Undo git's C-style quoting of a path with special characters."""
    body = quoted[1:-1]
    raw = bytearray()
    i = 0
    escapes = {"n": 10, "t": 9, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "r": 13, "v": 11}
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in escapes:
                raw.append(escapes[nxt])
                i += 2
                continue
            if nxt.isdigit():
                raw.append(int(body[i + 1:i + 4], 8))
                i += 4
                continue
        raw.extend(ch.encode(errors="surrogateescape"))
        i += 1
    return raw.decode(errors="surrogateescape")
