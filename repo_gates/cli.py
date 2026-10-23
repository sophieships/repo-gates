"""repo-gates: the PR-size gate, the file-size cap and the guard over their config.

Exit status: 0 the gate passed, 1 the gate failed, 2 a usage or environment error.
"""

from __future__ import annotations

import argparse
import sys

from . import ceilings, config, file_size, gitio, guard, size
from .gitio import GateError


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="repo-gates", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("size", help="count new production lines between merge-base(base, head) and head")
    s.add_argument("--base", required=True, help="the branch the change merges into, e.g. origin/main")
    s.add_argument("--head", default="HEAD")
    s.add_argument("--pr", type=int, help="pull request whose labels and closing issues may approve the size")

    f = sub.add_parser("file-size", help="refuse files over the size cap")
    mode = f.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="check the index against HEAD (pre-commit hook)")
    mode.add_argument("--range", nargs=2, metavar=("BASE", "HEAD"), help="check merge-base(BASE, HEAD)..HEAD")
    mode.add_argument("--ceilings", action="store_true",
                      help=f"rewrite [file_size.ceilings] in {config.PATH} from the files at HEAD: lower each "
                           f"to size + {file_size.HEADROOM:,}, drop those no longer over the cap")
    f.add_argument("--init", action="store_true",
                   help="with --ceilings: also add a ceiling for every file over the cap without a limit")

    g = sub.add_parser("guard", help="refuse a change that loosens the gates without ratchet-loosen")
    g.add_argument("--base", required=True)
    g.add_argument("--head", default="HEAD")
    g.add_argument("--pr", type=int)
    return p


def run(args: argparse.Namespace) -> int:
    if args.command == "file-size":
        if args.ceilings:
            return ceilings.run(args.init)
        if args.init:
            raise GateError("--init works only with --ceilings")
        if args.staged:
            before = "HEAD" if gitio.has_head() else gitio.EMPTY_TREE
            return file_size.run(before, None, config.load(None))
        base, head = (gitio.resolve(r) for r in args.range)
        return file_size.run(gitio.merge_base(base, head), head, config.load(head))
    base, head = gitio.resolve(args.base), gitio.resolve(args.head)
    if args.command == "size":
        return size.run(base, head, config.load(head), args.pr)
    return guard.run(base, head, args.pr)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run(args)
    except GateError as exc:
        print(f"repo-gates: {exc}", file=sys.stderr)
        return 2
