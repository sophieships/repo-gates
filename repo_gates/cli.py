"""repo-gates: the PR-size gate, the file-size cap, the metrics ratchet, the CI time audit, the merge train,
the guard over their config and the public-text check.

Exit status: 0 the gate passed, 1 the gate failed, 2 a usage or environment error.
"""

from __future__ import annotations

import argparse
import os
import sys

from . import ceilings, ci_audit, config, file_size, gitio, guard, metrics, public_text, size, train
from .gitio import GateError
from .train_common import DEFAULT_PRIORITY_LABEL, Settings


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

    m = sub.add_parser("metrics", help="the architecture-metrics ratchet declared under [metrics]")
    msub = m.add_subparsers(dest="metrics_command", required=True)
    measure = msub.add_parser("measure", help="print the current metrics as JSON")
    measure.add_argument("--out", help="write the JSON to this file instead")
    msub.add_parser("check", help="fail when a metric is worse than the baseline or an ignore list grew")
    mreport = msub.add_parser("report", help="report whether metrics and ignore lists are on pace for their due dates")
    mreport.add_argument("--report-issue", metavar="TITLE",
                         help="when the gate fails, comment on the open issue with this title or open one")
    msub.add_parser("tighten", help="move the baseline to every metric that improved")
    rec = msub.add_parser("record", help="store metrics measured outside CI, such as mutation scores")
    rec.add_argument("pairs", nargs="+", metavar="KEY=VALUE")

    c = sub.add_parser("ci-audit", help="check median job work time and workflow p95 slot wait against [ci_budget]")
    c.add_argument("--workflow", required=True, help="workflow file name, e.g. ci.yml")
    c.add_argument("--runs", type=int, default=150, help="how many of the latest completed runs to read")
    c.add_argument("--event", help="only runs triggered by this event, e.g. pull_request")
    c.add_argument("--update", action="store_true",
                   help=f"rewrite the workflow's budgets in {config.PATH}: add missing ones, lower, never raise")
    c.add_argument("--report-issue", metavar="TITLE",
                   help="when the gate fails, comment on the open issue with this title or open one")

    t = sub.add_parser("train", help="land queued pull requests in batches behind one full CI run")
    t.add_argument("--workflow", required=True, help="workflow file the train dispatches on its branch, e.g. ci.yml")
    t.add_argument("--check", default="CI success", help="check that must have passed on a pull request's head")
    t.add_argument("--label", default="queue", help="label that puts a pull request in the queue")
    t.add_argument("--priority-label", default=DEFAULT_PRIORITY_LABEL,
                   help="label that puts a pull request at the front of the ready queue")
    t.add_argument("--max-batch", type=int, default=5, help="most pull requests in one train")
    t.add_argument("--wait", type=int, default=0, metavar="SECONDS",
                   help="wait this long for a train's run that is still in progress; "
                        "for the call the run starts as its last job")
    t.add_argument("--hosted-authors", default="", help="space-separated PR author logins that need hosted runners")
    t.add_argument("--hosted-input", default="", help="workflow_dispatch input for whether a batch needs hosted runners")
    t.add_argument("--targeted-input", default="", help="workflow_dispatch input for a probe's failing test files")
    t.add_argument("--stacked", action="store_true",
                   help="let a pull request based on another queued pull request's unprotected branch ride as its child")
    t.add_argument("--dry-run", action="store_true", help="print the train and the queue; change nothing")
    t = sub.add_parser("public-text", help="fail text that names a private detail: a home path, host name, "
                                           "session id or private term")
    source = t.add_mutually_exclusive_group(required=True)
    source.add_argument("--tree", metavar="DIR", help="every tracked file under DIR, a directory of a git checkout")
    source.add_argument("--range", metavar="RANGE",
                        help="added lines, messages, authors and committers of the commits in a git revision "
                             "range, e.g. origin/main..HEAD, or in revisions separated by spaces (B ^A1 ^A2)")
    source.add_argument("--file", metavar="PATH", help="one file, or - for stdin (a pull request body)")
    t.add_argument("--config-rev", metavar="REV",
                   help=f"read {config.PATH} as committed at REV, not from the working tree: a pull "
                        "request's base, so that the pull request cannot allow its own lines")
    t.add_argument("--require-terms", action="store_true",
                   help=f"fail when the private-terms file is missing (path from {public_text.TERMS_ENV}, "
                        f"default {public_text.DEFAULT_TERMS})")
    return p


def run_public_text(args: argparse.Namespace) -> int:
    if args.tree is not None:
        try:
            os.chdir(args.tree)
        except OSError as exc:
            raise GateError(f"--tree {args.tree}: {exc.strerror}") from exc
        if not gitio.inside_work_tree():
            raise GateError(f"--tree {args.tree} is not inside a git checkout")
        lines, checked = public_text.tree_lines(args.tree)
    elif args.range is not None:
        lines, checked = public_text.range_lines(args.range)
    else:
        lines, checked = public_text.file_lines(args.file)
    if args.config_rev is not None:
        cfg = config.load(gitio.text("rev-parse", "--verify", "--end-of-options",
                                     f"{args.config_rev}^{{commit}}").strip())
    else:
        cfg = config.load_worktree() if gitio.inside_work_tree() else config.Config()
    return public_text.run(lines, checked, cfg, args.require_terms)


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
    if args.command == "ci-audit":
        return ci_audit.run(args.workflow, args.runs, args.event, args.update, args.report_issue)
    if args.command == "train":
        if args.max_batch < 1:
            raise GateError("--max-batch must be at least 1")
        if args.targeted_input and args.targeted_input == args.hosted_input:
            raise GateError("--targeted-input and --hosted-input must name different inputs")
        return train.run(Settings(args.workflow, args.check, args.label, args.max_batch, args.wait,
                                  priority_label=args.priority_label,
                                  hosted_authors=tuple(args.hosted_authors.split()),
                                  hosted_input=args.hosted_input,
                                  targeted_input=args.targeted_input, stacked=args.stacked), args.dry_run)
    if args.command == "public-text":
        return run_public_text(args)
    if args.command == "metrics":
        return metrics.run(args.metrics_command, config.load_worktree(),
                           out=getattr(args, "out", None), pairs=getattr(args, "pairs", None),
                           issue_title=getattr(args, "report_issue", None))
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
