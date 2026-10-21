"""repo-gates: the PR-size gate, the file-size cap and the guard over their config.

Exit status: 0 the gate passed, 1 the gate failed, 2 a usage or environment error.
"""

from __future__ import annotations

import argparse
import sys

from . import config, gitio, size
from .gitio import GateError


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="repo-gates", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("size", help="count new production lines between merge-base(base, head) and head")
    s.add_argument("--base", required=True, help="the branch the change merges into, e.g. origin/main")
    s.add_argument("--head", default="HEAD")
    s.add_argument("--pr", type=int, help="pull request whose labels and closing issues may approve the size")
    s.add_argument("--issue", type=int, help="issue whose size-ok label and size estimate may approve the size")
    return p


def run(args: argparse.Namespace) -> int:
    base, head = gitio.resolve(args.base), gitio.resolve(args.head)
    return size.run(base, head, config.load(head), args.pr, args.issue)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run(args)
    except GateError as exc:
        print(f"repo-gates: {exc}", file=sys.stderr)
        return 2
