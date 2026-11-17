"""repo-gates public-text: fail text that names a private detail before it is published.

One source per run:

- tree: every tracked file under a directory of a git checkout, as it is on disk;
- range: what a git revision range adds to history, which stays readable once pushed:
  each commit's added lines, its message, and its author's and committer's names and
  emails. A merge commit's added lines are what its resolution adds to the automatic
  merge of its parents;
- file: one file or stdin, such as a pull request body.

Two kinds of rule judge each line:

- patterns: the built-in ones in BUILTIN, private on any machine, and the repo's own
  under [public_text.patterns] in .repo-gates.toml. A line matched by an entry of
  [public_text] allow is not judged by them.
- private terms: literal strings or regular expressions in a file outside every
  repository (TERMS_ENV, else DEFAULT_TERMS), because a list of private terms in a
  public repository would publish them. No allow entry applies to them, and a finding
  names a term only by its line number in that file.

A binary file is read as text, so a name in a recording's or an image's metadata is
found; text stored as UTF-16 is not.

A finding prints where the line is, the rules it broke, and the line with every match
replaced by [redacted]. A binary line is named but not printed, and a long line is cut
to the text around its first match.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import gitio
from .config import Allow, Config
from .diffcount import ISOLATED, path_field
from .gitio import GateError

TERMS_ENV = "REPO_GATES_PRIVATE_TERMS"
DEFAULT_TERMS = "~/.config/repo-gates/private-terms"
REGEX_PREFIX = "re:"
REDACTED = "[redacted]"
LONGEST_SHOWN = 300

# The name in a home path may not be a placeholder (<name>, $USER, {user}, %USERNAME%) or
# a directory that belongs to no person: macOS's Shared and a GitHub-hosted runner's home.
_HOME_NAME = r"(?![<{$%]|(?:Shared|runner|Public)\b)[^/\\\s\"'`]+"
BUILTIN = {
    "home-path": (rf"(?<![\w.-])(?:/Users|/home)/{_HOME_NAME}/"
                  rf"|\b[A-Za-z]:(?:\\+|/)Users(?:\\+|/){_HOME_NAME}(?:\\+|/)"),
    "agents-path": r"(?:~|\$HOME|\$\{HOME\})/agents\b",
    "tailscale-host": r"\b[\w-]+(?:\.[\w-]+)*\.ts\.net\b",
    "loopback-url": r"\bhttps?://(?:localhost|127(?:\.\d{1,3}){3}|\[::1\]|0\.0\.0\.0):\d+",
    "session-path": r"\.claude/projects/|\.codex/(?:archived_)?sessions\b|\bcodex://threads/",
    "session-id": (r"\bagent-[0-9a-f]{16,}\b"
                   r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl\b"
                   r"|\brollout-\d{4}-\d{2}-\d{2}T[\d-]+-[0-9a-f-]{36}\b"
                   r"|\bsession [0-9a-f]{8}\b"),
}
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Rule:
    name: str
    regex: re.Pattern
    allowable: bool


@dataclass(frozen=True)
class Line:
    where: str
    path: str | None  # the file path allow globs match; None for a commit message or identity
    text: str


@dataclass(frozen=True)
class Finding:
    where: str
    names: tuple[str, ...]
    text: str


def pattern_rules(config: Config) -> list[Rule]:
    clash = sorted(BUILTIN.keys() & config.public_text.patterns.keys())
    if clash:
        raise GateError(f"[public_text.patterns] redefines the built-in pattern {', '.join(clash)}; "
                        "give the repo's pattern another name")
    patterns = {**BUILTIN, **config.public_text.patterns}
    return [Rule(name, re.compile(pattern), allowable=True) for name, pattern in patterns.items()]


def terms_path() -> Path:
    return Path(os.environ.get(TERMS_ENV) or DEFAULT_TERMS).expanduser()


def term_rules(path: Path) -> list[Rule]:
    """One rule per term: a line is a literal, matched ignoring case, or, after `re:`, a
    regular expression. Blank lines and lines starting with # are skipped. An error
    names the line, never the term."""
    rules = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        term = raw.strip()
        if not term or term.startswith("#"):
            continue
        if term.startswith(REGEX_PREFIX):
            try:
                regex = re.compile(term[len(REGEX_PREFIX):])
            except re.error:
                raise GateError(f"{path}: line {number} is not a valid regular expression") from None
        else:
            regex = re.compile(re.escape(term), re.IGNORECASE)
        rules.append(Rule(f"private term #{number}", regex, allowable=False))
    return rules


def _allows(entry: Allow, line: Line) -> bool:
    if entry.path is not None and (line.path is None or not fnmatch.fnmatchcase(line.path, entry.path)):
        return False
    return entry.line is None or re.search(entry.line, line.text) is not None


def redact(text: str, spans: list[tuple[int, int]]) -> str:
    out, at = [], 0
    for start, end in sorted(spans):
        if end <= at:
            continue
        out.append(text[at:max(start, at)])
        out.append(REDACTED)
        at = end
    out.append(text[at:])
    return "".join(out)


def judge(line: Line, rules: list[Rule], allow: tuple[Allow, ...]) -> Finding | None:
    allowed = any(_allows(entry, line) for entry in allow)
    names, spans = [], []
    for rule in rules:
        if allowed and rule.allowable:
            continue
        hits = [m.span() for m in rule.regex.finditer(line.text) if m.end() > m.start()]
        if hits:
            names.append(rule.name)
            spans += hits
    return Finding(line.where, tuple(names), redact(line.text, spans)) if names else None


def _lines(text: str, where: str, path: str | None) -> list[Line]:
    return [Line(f"{where}:{n}", path, t.removesuffix("\r")) for n, t in enumerate(text.split("\n"), 1)]


def tree_lines(directory: str) -> tuple[list[Line], str]:
    """Every tracked file under directory as it is on disk; a symlink is its target's
    name, as git stores it. Paths are relative to the repository root."""
    root = Path(gitio.text("rev-parse", "--show-toplevel").strip())
    paths = [p for p in gitio.git("ls-files", "-z", "--full-name").decode(errors="surrogateescape").split("\0") if p]
    lines = []
    for path in paths:
        full = root / path
        if full.is_symlink():
            data = os.readlink(full).encode(errors="surrogateescape")
        elif full.is_file():
            data = full.read_bytes()
        else:
            continue
        lines += _lines(data.decode(errors="replace"), path, path)
    return lines, f"{len(paths)} tracked files under {directory}"


def range_lines(rev_range: str) -> tuple[list[Line], str]:
    """rev_range is one revision range (A..B, or B for all of B's history) or several
    revisions separated by spaces (B ^A1 ^A2), as `git log` takes them."""
    revs = rev_range.split()
    if not revs:
        raise GateError("--range is empty")
    log = ("-c", "safe.directory=*", "log")
    commits = [c for c in gitio.git(*log, "-z", "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B", "--end-of-options",
                                    *revs, env=ISOLATED).decode(errors="replace").split("\0") if c.strip()]
    lines = []
    for commit in commits:
        sha, author, committer, message = commit.lstrip("\n").split("\x1f", 3)
        lines += [Line(f"{sha[:12]} author", None, author), Line(f"{sha[:12]} committer", None, committer)]
        lines += _lines(message.rstrip("\n"), f"{sha[:12]} message", None)
    out = gitio.git(*log, "--format=%x00%H", "-p", "-U0", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--no-renames", "--text", "--diff-merges=remerge", "--src-prefix=a/", "--dst-prefix=b/",
                    "--end-of-options", *revs, env=ISOLATED)
    lines += _added_lines(out.decode(errors="replace"))
    return lines, f"{len(commits)} commits in {revs[0] if len(revs) == 1 else 'the range'}"


def _added_lines(log: str) -> list[Line]:
    """The added lines in `git log -p -U0 --format=%x00%H` output, numbered as in the new
    file. Every line of a diff body starts with +, - or a space, so a line that starts
    with NUL starts a commit even when a file holds NUL bytes."""
    lines, sha, path, number, in_header = [], "", None, 0, False
    for text in log.split("\n"):
        if text.startswith("\0"):
            sha, path, in_header = text[1:], None, False
        elif text.startswith("diff --git "):
            in_header, path = True, None
        elif in_header:
            if text.startswith("+++ "):
                path = path_field(text[4:], "b/")
            elif match := HUNK.match(text):
                in_header, number = False, int(match.group(1))
        elif text.startswith("@@"):
            number = int(HUNK.match(text).group(1))
        elif text.startswith("+") and path is not None:
            lines.append(Line(f"{sha[:12]} {path}:{number}", path, text[1:].removesuffix("\r")))
            number += 1
    return lines


def file_lines(source: str) -> tuple[list[Line], str]:
    if source == "-":
        return _lines(sys.stdin.read(), "stdin", None), "stdin"
    try:
        text = Path(source).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise GateError(f"cannot read {source}: {exc.strerror}") from exc
    return _lines(text, source, source), source


def _shown(text: str) -> str:
    text = text.strip()
    if any(ch == "\ufffd" or (ch != "\t" and not ch.isprintable()) for ch in text):
        return "(binary line not shown)"
    if len(text) <= LONGEST_SHOWN:
        return text
    start = max(text.find(REDACTED) - LONGEST_SHOWN // 2, 0)
    end = start + LONGEST_SHOWN
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def run(lines: list[Line], checked: str, config: Config, require_terms: bool) -> int:
    rules = pattern_rules(config)
    path = terms_path()
    if path.is_file():
        rules += term_rules(path)
    elif require_terms:
        raise GateError(f"--require-terms: no private-terms file at {path}; create it or set {TERMS_ENV}")
    else:
        print(f"repo-gates: private terms not checked: no file at {path} (set {TERMS_ENV}); "
              "only the patterns ran", file=sys.stderr)
    found = [f for line in lines if (f := judge(line, rules, config.public_text.allow))]
    if not found:
        print(f"No private details in {checked}.")
        return 0
    for f in found:
        print(f"{f.where}: {', '.join(f.names)}: {_shown(f.text)}")
    print(
        f"\n{len(found)} lines in {checked} name a private detail. Replace each with a placeholder "
        "or a plain description. A line a pattern fails that is right as written can be allowed "
        "under [public_text] allow in .repo-gates.toml; no entry allows a private term."
    )
    return 1
