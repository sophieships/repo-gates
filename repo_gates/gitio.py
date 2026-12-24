"""Git calls shared by the gates. Every command runs in the current directory."""

from __future__ import annotations

import os
import subprocess
import tempfile

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Attributes the gates read. size-class is ours; the rest are git's and GitHub Linguist's.
ATTRIBUTES = ("size-class", "binary", "diff", "linguist-generated", "linguist-vendored", "size-cap")


class GateError(Exception):
    """A usage or environment problem: the gate could not run. The CLI exits 2."""


def git(*args: str, env: dict[str, str] | None = None, input: bytes | None = None) -> bytes:
    """Run git and return stdout; a non-zero exit raises GateError with git's message.

    input goes to git through a temporary file, not a pipe. Fed through a pipe,
    communicate() can deadlock on macOS: once the system's pipe memory is used up, pipes
    stop growing and poll() reports a full pipe smaller than 16 KB as writable, so the
    blocking write of git's stdin waits while git waits on its full stdout pipe.
    """
    run = {"capture_output": True, "env": {**os.environ, **env} if env else None}
    if input is None:
        proc = subprocess.run(["git", *args], stdin=subprocess.DEVNULL, **run)
    else:
        with tempfile.TemporaryFile() as stdin:
            stdin.write(input)
            stdin.seek(0)
            proc = subprocess.run(["git", *args], stdin=stdin, **run)
    if proc.returncode:
        message = proc.stderr.decode(errors="replace").strip()
        raise GateError(f"git {' '.join(args[:3])} failed: {message}")
    return proc.stdout


def git_version() -> tuple[int, int]:
    """Return git's (major, minor) version, from `git version 2.43.0` or `git version 2.50.1 (Apple Git-155)`."""
    major, minor = text("version").split()[2].split(".")[:2]
    return int(major), int(minor)


def text(*args: str) -> str:
    return git(*args).decode(errors="replace")


def resolve(rev: str) -> str:
    proc = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{rev}^{{commit}}"], capture_output=True, text=True)
    if proc.returncode:
        raise GateError(f"{rev} is not a commit here; fetch it (in CI, check out with fetch-depth: 0)")
    return proc.stdout.strip()


def merge_base(base: str, head: str) -> str:
    proc = subprocess.run(["git", "merge-base", base, head], capture_output=True, text=True)
    if proc.returncode:
        raise GateError(f"no merge base for {base[:12]} and {head[:12]}; the history is shallow or unrelated "
                        "(in CI, check out with fetch-depth: 0)")
    return proc.stdout.strip()


def inside_work_tree() -> bool:
    proc = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def has_head() -> bool:
    return subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], capture_output=True).returncode == 0


def read_file(rev: str | None, path: str) -> bytes | None:
    """Return a file's bytes at rev, or in the index when rev is None; None if absent."""
    spec = f":{path}" if rev is None else f"{rev}:{path}"
    proc = subprocess.run(["git", "cat-file", "blob", spec], capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def mode(rev: str, path: str) -> str | None:
    """Return path's mode in the tree at rev: 100644 or 100755 for a file, 120000 for a
    symlink, 160000 for a submodule, 040000 for a directory; None if absent."""
    out = git("--literal-pathspecs", "ls-tree", "--full-tree", "-z", rev, "--", path)
    return out.split(b" ", 1)[0].decode() if out else None


def blob_size(rev: str | None, path: str) -> int | None:
    """Return the file's bytes at rev (None is the index), or None when path is not a file there."""
    spec = f":{path}" if rev is None else f"{rev}:{path}"
    kind = subprocess.run(["git", "cat-file", "-t", spec], capture_output=True, text=True)
    return int(text("cat-file", "-s", spec)) if kind.stdout.strip() == "blob" else None


def list_files(rev: str) -> list[str]:
    return [p for p in text("ls-tree", "-r", "-z", "--name-only", rev).split("\0") if p]


def blob_sizes(rev: str) -> dict[str, int]:
    """Return {path: bytes} for every file in the tree at rev; submodules are left out."""
    sizes = {}
    for entry in git("ls-tree", "-r", "-z", "--long", rev).decode(errors="surrogateescape").split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            _, kind, _, size = meta.split()
            if kind == "blob":
                sizes[path] = int(size)
    return sizes


def attributes(paths: list[str], rev: str | None) -> dict[str, dict[str, str]]:
    """Return {path: {attribute: value}} for ATTRIBUTES as the tree at rev defines them.

    rev None reads the index (the pre-commit hook). For a commit, the tree is loaded into
    a throwaway index and read with --cached, which gives the same answer as
    `check-attr --source` and also works on git older than 2.40. Values are git's:
    "set", "unset", "unspecified" or the assigned string.
    """
    if not paths:
        return {}
    if rev is None:
        return _attributes(paths, "--cached", *ATTRIBUTES)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git("read-tree", rev, env=env)
        return _attributes(paths, "--cached", *ATTRIBUTES, env=env)


def worktree_attributes(paths: list[str], *names: str) -> dict[str, dict[str, str]]:
    """Read the named attributes for repo-relative paths in the working tree."""
    return _attributes(paths, *names) if paths else {}


def _attributes(paths: list[str], *args: str, env: dict[str, str] | None = None) -> dict[str, dict[str, str]]:
    # core.attributesFile is set outside the repository, so it is ignored here as in the diff.
    stdin = "\0".join(paths).encode(errors="surrogateescape") + b"\0"
    out = git("-c", f"core.attributesFile={os.devnull}", "check-attr", "-z", "--stdin", *args, env=env, input=stdin)
    fields = out.decode(errors="surrogateescape").split("\0")
    result: dict[str, dict[str, str]] = {p: {} for p in paths}
    for i in range(0, len(fields) - 2, 3):
        path, attr, value = fields[i], fields[i + 1], fields[i + 2]
        result.setdefault(path, {})[attr] = value
    return result
