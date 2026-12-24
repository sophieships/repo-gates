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
  repository's own branches that carry either queue label and whose check passed on
  their head. A pull request based on another queued pull request rides after its
  ancestors. Cleared members ride together first, then a suspect rides with only its
  ancestors. Otherwise priority chains come first, with both groups in number order
  by their root, up to --max-batch. Create
  `train/<default branch sha>` and merge each head into it with the Merges API.
  Dispatch the workflow on the branch (workflow_dispatch) and exit. A pull request
  that this call removed from the queue stays out of the train even if GitHub still
  shows its labels.
- The branch exists and its run is queued or in progress: exit.
- The run succeeded: merge each member pull request, in the train's order. Before each
  merge the default branch's tree must equal the train's tree before that member, and
  after it the train's tree with that member, so what lands is what the run tested.
  Retarget stacked members to the default branch before merging them. Remove both
  queue labels from each landed pull request. The default branch's new
  head gets a `merge train` commit status that links the run.
- The run did not succeed but its check passed on the train's tip (a job after the
  check failed, such as the one that calls the train again): land as above.
- The run failed: a train of one loses its queue labels and gets a comment. With
  --targeted-input, an eligible batch that names its failing tests holds the slot while
  its members are probed separately on the original base. Passing probes clear members
  for another full run, failing probes eject them, and undecided members ride alone.
  Other red batches send each member to a solo ride. The train also comments on open
  issues that name the failing tests.
- The run was cancelled or failed only in jobs no runner picked up, the default branch
  moved, or a member changed: delete the branch and assemble again.

Merges made with the workflow's token start no push run, so the default branch gets no
second run of a tree that already passed. A merge that leaves it on a tree no run
tested (a later member was refused) dispatches the workflow on the default branch.
"""

from __future__ import annotations

import time
from dataclasses import replace

from . import train_common as common, train_search as search
from .github import ApiError, api


def _ready_chains(queued: dict[int, common.QueuedPull]) -> dict[int, tuple[int, ...]]:
    chains = {}
    for number, entry in queued.items():
        if entry.why:
            continue
        chain = [number]
        while (parent := queued[chain[-1]].parent) is not None:
            if queued[parent].why or parent in chain:
                break
            chain.append(parent)
        else:
            chains[number] = tuple(reversed(chain))
    return chains


def _batch(settings: common.Settings, queued: dict[int, common.QueuedPull],
           chains: dict[int, tuple[int, ...]]) -> list[int]:
    ordered = sorted(chains, key=chains.__getitem__)
    labels = {number: common.labels(queued[number].pull) for number in ordered}
    suspects = [number for number in ordered if common.SUSPECT in labels[number]]
    cleared = [number for number in ordered if settings.targeted_input and common.CLEARED in labels[number]
               and not any(ancestor in suspects for ancestor in chains[number][:-1])]
    priority = {chains[number][0] for number in ordered if settings.priority_label in labels[number]}
    selected = cleared or suspects[:1] or sorted(ordered, key=lambda number: chains[number][0] not in priority)
    return list(dict.fromkeys(ancestor for number in selected for ancestor in chains[number]))[:settings.max_batch]


def _assemble(settings: common.Settings, default: str) -> bool:
    """Build and dispatch the next train. Returns whether to look again: true when
    nothing was dispatched but the queue changed."""
    queued = common.queued(settings, default)
    chains = _ready_chains(queued)
    batch = _batch(settings, queued, chains)
    for number, entry in queued.items():
        if entry.why:
            print(f"#{number} waits: {entry.why}")
        elif entry.parent is not None and number not in chains:
            print(f"#{number} waits: parent #{entry.parent} is not aboard.")
        elif entry.parent is not None and number not in batch:
            print(f"#{number} waits for the next train with parent #{entry.parent}.")
    if not batch:
        print("No queued pull request is ready; nothing to assemble.")
        return False
    base = common.branch_head(default)
    branch = common.PREFIX + base
    common.create_branch(branch, base)
    tip, aboard = base, {}
    for number in batch:
        entry = queued[number]
        pull, parent = entry.pull, entry.parent
        if parent is not None and parent not in aboard:
            print(f"#{number} waits: parent #{parent} is not aboard.")
            continue
        try:
            merge = common.merge_into_train(branch, pull["head"]["sha"], number, parent)
        except ApiError as exc:
            answer = str(exc).splitlines()[0].split("failed: ", 1)[-1].removeprefix("gh: ")
            if exc.status == 409 and aboard:
                ahead = ", ".join(f"#{n}" for n in aboard)
                print(f"GitHub refused to merge #{number} after {ahead} ({answer}); it waits for the next train.")
            elif exc.status == 409:
                # GitHub also answers 409 when the token cannot create a merge that has no conflict.
                now = common.settled_pull(number)
                if now["head"]["sha"] != pull["head"]["sha"]:
                    print(f"#{number} changed while GitHub checked it; it waits for the next call.")
                    settings.passed_over.add(number)
                    continue
                mergeable = now["mergeable"]
                if mergeable is None:
                    why = (f"GitHub refused to merge it into the train (GitHub answered: {answer}) and did not "
                           f"report whether it conflicts with `{default}`.")
                elif mergeable:
                    why = (f"GitHub reports that it can merge into `{default}`, but the train's token could not "
                           f"create the merge (GitHub answered: {answer}).")
                else:
                    print(f"#{number} conflicts with {default} ({answer}).")
                    why = f"it conflicts with `{default}` (GitHub answered: {answer})."
                common.eject(pull, settings, why)
            else:
                common.eject(pull, settings, f"GitHub refused to merge it into the train: {exc}")
            continue
        if merge is None:
            common.eject(pull, settings, f"`{default}` already contains its head.")
            continue
        tip = merge["sha"]
        aboard[number] = pull
    if not aboard:
        common.delete_branch(branch)
        return True
    common.dispatch(settings, branch, tip, pulls=aboard.values())
    numbers = ", ".join(f"#{n}" for n in aboard)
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

    ahead = {}
    for member, pull in pulls:
        if not pull["merged"]:
            if member.number in settings.passed_over:
                return stop(f"#{member.number} already left the queue or changed.")
            if (pull["state"] != "open" or pull["head"]["sha"] != member.head
                    or common.labels(pull).isdisjoint(settings.queue_labels)):
                common.unlabel(pull, common.CLEARED)
                return stop(f"#{member.number} changed while the train ran.")
            if pull["base"]["ref"] != default:
                parent = ahead.get(member.parent)
                if parent is None or parent["head"]["ref"] != pull["base"]["ref"]:
                    return stop(f"#{member.number} changed its base while the train ran.")
        ahead[member.number] = pull
    while waiting:
        member, pull = waiting[0]
        if common.tree(default) != member.tree_before:
            return stop(f"`{default}` moved while the train ran.")
        base = default
        if pull["base"]["ref"] != default:
            base = common.get_pull(member.number)["base"]["ref"]
            if base not in (default, pull["base"]["ref"]):
                return stop(f"#{member.number} changed its base while landing.")
        try:
            refused = f"GitHub refused to change its base to `{default}`"
            if base != default:
                api(f"pulls/{member.number}", "PATCH", {"base": default})
            refused = "GitHub refused the merge"
            common.merge_pull(member, pull)
        except ApiError as exc:
            waiting.pop(0)
            common.eject(pull, settings, f"the train's run passed ({run['html_url']}) but {refused}: {exc}")
            return stop(f"#{member.number} could not be merged.")
        landed.append(waiting.pop(0))
        common.unlabel(pull, *settings.queue_labels)
        if common.tree(default) != member.tree:
            return stop(f"Merging #{member.number} gave `{default}` a tree the train did not test.")
    head = common.get_commit(default)
    if head["commit"]["tree"]["sha"] == members[-1].tree:
        common.set_landed_status(head["sha"], run["html_url"], members)
    print(f"Landed {common.numbers(members)} on {default}: the tree run {run['html_url']} tested.")


def _settle(settings: common.Settings, default: str, branch: str, tip: str,
            probes: dict[int, search.Probe]) -> bool:
    """Act on the train's run. Returns whether the train is finished and deleted."""
    if tip != branch[len(common.PREFIX):]:
        run = common.run_of(settings, branch, tip)
        if run is None and branch != common.PREFIX + common.branch_head(default):
            # An old workflow may lack the input that selects a hosted runner, so rebuild the train.
            # members() refuses a branch no train made, and a run can be listed late.
            aboard = common.members(branch, tip)
            run = common.run_of(settings, branch, tip)
            if common.branch_head(branch) != tip:
                return True  # Something was pushed to it; look again.
            if run is None:
                print(f"Train {branch} had no run and {default} moved; {common.numbers(aboard)} stays queued.")
                common.delete_branch(branch)
                return True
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
            elif not search.red(settings, branch, members, run, jobs, probes):
                return False
    common.delete_branch(branch)
    return True


def _describe(settings: common.Settings, default: str, trains: dict[str, str],
              probes: dict[str, dict[int, search.Probe]]) -> None:
    for branch, tip in trains.items():
        run = common.run_of(settings, branch, tip)
        state = "no run" if run is None else f"run {run['html_url']} {run['conclusion'] or run['status']}"
        print(f"Train {branch}: {common.numbers(common.members(branch, tip)) or 'no member'}; {state}.")
        search.describe(settings, probes.get(branch, {}))
    queued = common.queued(settings, default)
    chains = _ready_chains(queued)
    for number, entry in queued.items():
        parent = f" (stacked on #{entry.parent})" if entry.parent is not None else ""
        why = entry.why or ("ready" if number in chains else "waiting for its parent")
        print(f"#{number} queued: {why}{parent}")


def run(settings: common.Settings, dry_run: bool) -> int:
    settings = replace(settings)  # Each run starts with an empty set of ejections.
    default = common.default_branch()
    while True:
        trains, probe_refs = {}, {}
        for ref in common.train_refs():
            branch = ref["ref"].removeprefix("refs/heads/")
            refs = probe_refs if branch.startswith(search.PROBE_PREFIX) else trains
            refs[branch] = ref["object"]["sha"]
        probes = search.find_probes(settings, trains, probe_refs, dry_run=dry_run)
        if dry_run:
            _describe(settings, default, trains, probes)
            return 0
        if trains:
            branch = next(iter(trains))
            again = _settle(settings, default, branch, trains[branch], probes.get(branch, {}))
        else:
            again = _assemble(settings, default)
        if not again:
            return 0
