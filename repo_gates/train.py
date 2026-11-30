"""`repo-gates train`: land queued pull requests in batches behind one full CI run.

A pull request's own check runs a selection of the tests; the whole suite then runs
once for a batch, on the exact tree that lands, before the default branch moves. One
call advances the train as far as it can and exits. A workflow calls it when a pull
request gets either queue label and when a CI run completes, so no runner waits for a run.
GitHub starts no workflow for the completion of a run the workflow's token dispatched,
so the train's run calls the train itself as its last job, and that call uses --wait
to see the run complete.

Everything it needs is read from GitHub on each call, so a call that crashed at any
step is finished by the next one:

- No branch `train/<sha>`: assemble. Take the open, non-draft pull requests from the
  repository's own branches into the default branch that carry either queue label and
  whose check passed on their head. Ready suspects ride alone. Otherwise priority pull
  requests come first, with both groups in number order, up to --max-batch. Create
  `train/<default branch sha>` and merge each head into it with the Merges API.
  Dispatch the workflow on the branch (workflow_dispatch) and exit.
- The branch exists and its run is queued or in progress: exit.
- The run succeeded: merge each member pull request, in the train's order. Before each
  merge the default branch's tree must equal the train's tree before that member, and
  after it the train's tree with that member, so what lands is what the run tested.
  Remove both queue labels from each landed pull request. The default branch's new
  head gets a `merge train` commit status that links the run.
- The run did not succeed but its check passed on the train's tip (a job after the
  check failed, such as the one that calls the train again): land as above.
- The run failed: a train of one loses its queue labels and gets a comment. A larger train
  gets `queue-suspect` on every member, and suspects then ride one per train, so the
  pull request that fails alone is the one removed. The train also comments on open
  issues that name the failing tests.
- The run was cancelled or failed only in jobs no runner picked up, the default branch
  moved, or a member changed: delete the branch and assemble again.

Merges made with the workflow's token start no push run, so the default branch gets no
second run of a tree that already passed. A merge that leaves it on a tree no run
tested (a later member was refused) dispatches the workflow on the default branch.
"""

from __future__ import annotations

import time

from . import train_common as common
from .github import ApiError
from .train_failures import report_failed_tests


def _assemble(settings: common.Settings, default: str) -> bool:
    """Build and dispatch the next train. Returns whether to look again: true when
    nothing was dispatched but the queue changed."""
    queued = common.queued(settings, default)
    for pull, why in queued:
        if why:
            print(f"#{pull['number']} waits: {why}")
    ready = [pull for pull, why in queued if not why]
    suspects = [pull for pull in ready if common.SUSPECT in common.labels(pull)]
    ready.sort(key=lambda pull: settings.priority_label not in common.labels(pull))
    batch = suspects[:1] or ready[:settings.max_batch]
    if not batch:
        print("No queued pull request is ready; nothing to assemble.")
        return False
    base = common.branch_head(default)
    branch = common.PREFIX + base
    common.create_branch(branch, base)
    tip, aboard = base, []
    for pull in batch:
        number = pull["number"]
        try:
            merge = common.merge_into_train(branch, pull["head"]["sha"], number)
        except ApiError as exc:
            if exc.status == 409 and aboard:
                ahead = ", ".join(f"#{p['number']}" for p in aboard)
                print(f"#{number} conflicts with {ahead} ahead of it; it waits for the next train.")
            elif exc.status == 409:
                common.eject(pull, settings, f"it conflicts with `{default}`.")
            else:
                common.eject(pull, settings, f"GitHub refused to merge it into the train: {exc}")
            continue
        if merge is None:
            common.eject(pull, settings, f"`{default}` already contains its head.")
            continue
        tip = merge["sha"]
        aboard.append(pull)
    if not aboard:
        common.delete_branch(branch)
        return True
    common.dispatch(settings, branch, tip, pulls=aboard)
    numbers = ", ".join(f"#{p['number']}" for p in aboard)
    print(f"Train {branch}: {numbers}; dispatched {settings.workflow} on it.")
    return False


def _land(settings: common.Settings, default: str, members: list[common.Member], run: dict) -> None:
    pulls = [(m, common.get_pull(m.number)) for m in members]
    landed = [(m, pull) for m, pull in pulls if pull["merged"]]
    waiting = [(m, pull) for m, pull in pulls if not pull["merged"]]

    for _, pull in landed:
        common.unlabel(pull, *settings.queue_labels)

    def stop(why: str) -> None:
        print(f"{why} {common.numbers([m for m, _ in waiting]) or 'No member'} stays queued for the next train.")
        if landed:
            common.dispatch(settings, default, pulls=(pull for _, pull in landed))
            print(f"{common.numbers([m for m, _ in landed])} landed without the rest of the train, a tree no run tested; "
                  f"dispatched {settings.workflow} on {default}.")

    for member, pull in waiting:
        if (pull["state"] != "open" or pull["head"]["sha"] != member.head
                or common.labels(pull).isdisjoint(settings.queue_labels)):
            return stop(f"#{member.number} changed while the train ran.")
    while waiting:
        member, pull = waiting[0]
        if common.tree(default) != member.tree_before:
            return stop(f"`{default}` moved while the train ran.")
        try:
            common.merge_pull(member)
        except ApiError as exc:
            waiting.pop(0)
            common.eject(pull, settings,
                         f"the train's run passed ({run['html_url']}) but GitHub refused the merge: {exc}")
            return stop(f"#{member.number} could not be merged.")
        landed.append(waiting.pop(0))
        common.unlabel(pull, *settings.queue_labels)
        if common.tree(default) != member.tree:
            return stop(f"Merging #{member.number} gave `{default}` a tree the train did not test.")
    head = common.get_commit(default)
    if head["commit"]["tree"]["sha"] == members[-1].tree:
        common.set_landed_status(head["sha"], run["html_url"], members)
    print(f"Landed {common.numbers(members)} on {default}: the tree run {run['html_url']} tested.")


def _red(settings: common.Settings, members: list[common.Member], run: dict, jobs: dict) -> None:
    pulls = [common.get_pull(m.number) for m in members]
    if len(members) == 1:
        common.eject(pulls[0], settings,
                     f"the full run failed with this pull request alone on the train: {run['html_url']}")
    else:
        batch = common.numbers(members)
        for pull in pulls:
            if common.SUSPECT not in common.labels(pull):
                common.add_label(pull["number"], common.SUSPECT)
            common.comment(pull["number"], f"The merge train's run with {batch} failed: {run['html_url']}\n\n"
                           "Each of them now rides a train alone; the one that fails alone is removed "
                           "from the queue.")
        print(f"Run {run['html_url']} failed with {batch}; each is retested alone.")
    report_failed_tests(pulls[0]["base"]["repo"]["full_name"], members, run, jobs)


def _settle(settings: common.Settings, default: str, branch: str, tip: str) -> bool:
    """Act on the train's run. Returns whether the train is finished and deleted."""
    if tip != branch[len(common.PREFIX):]:
        run = common.run_of(settings, branch, tip)
        if run is None:
            common.dispatch(settings, branch, tip)
            print(f"Train {branch} had no run; dispatched {settings.workflow} on it.")
            return False
        waited = 0
        while run["status"] != "completed" and waited < settings.wait:
            time.sleep(common.RUN_POLL_SECONDS)
            waited += common.RUN_POLL_SECONDS
            run = common.run_of(settings, branch, tip) or run
        if run["status"] != "completed":
            print(f"Train {branch}: run {run['html_url']} is {run['status']}.")
            return False
        members = common.members(branch, tip)
        if run["conclusion"] == "success":
            _land(settings, default, members, run)
        elif common.passed(tip, settings.check):
            print(f"Run {run['html_url']} is {run['conclusion']}, but `{settings.check}` passed on the train's tip.")
            _land(settings, default, members, run)
        elif run["conclusion"] in ("cancelled", "skipped"):
            print(f"Run {run['html_url']} was {run['conclusion']}; {common.numbers(members)} stays queued.")
        else:
            jobs = common.run_jobs(run["id"])
            if common.no_runner(settings, jobs["jobs"]):
                print(f"No runner picked up the failed jobs of {run['html_url']}; {common.numbers(members)} stays queued.")
            else:
                _red(settings, members, run, jobs)
    common.delete_branch(branch)
    return True


def _describe(settings: common.Settings, default: str, trains: list[dict]) -> None:
    for ref in trains:
        branch, tip = ref["ref"][len("refs/heads/"):], ref["object"]["sha"]
        run = common.run_of(settings, branch, tip)
        state = "no run" if run is None else f"run {run['html_url']} {run['conclusion'] or run['status']}"
        print(f"Train {branch}: {common.numbers(common.members(branch, tip)) or 'no member'}; {state}.")
    for pull, why in common.queued(settings, default):
        print(f"#{pull['number']} queued: {why or 'ready'}")


def run(settings: common.Settings, dry_run: bool) -> int:
    default = common.default_branch()
    while True:
        trains = common.train_refs()
        if dry_run:
            _describe(settings, default, trains)
            return 0
        if trains:
            again = _settle(settings, default, trains[0]["ref"][len("refs/heads/"):], trains[0]["object"]["sha"])
        else:
            again = _assemble(settings, default)
        if not again:
            return 0
