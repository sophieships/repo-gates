"""Find the members responsible for a red train with one targeted probe each."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import train_common as common
from .github import ApiError
from .train_failures import job_test_ids, read_failures, report_failed_tests, test_file

PROBE_PREFIX = common.PREFIX + "probe/"
PROBE_MESSAGE = re.compile(r"Probe pull request #(\d+) for the merge train\n\nRun: (\d+)\nTest files: (.+)")


@dataclass(frozen=True)
class Probe:
    branch: str
    tip: str
    files: tuple[str, ...] = ()


def _read_probe(branch: str, tip: str, number: int, run_id: int) -> Probe | None:
    message = common.get_commit(tip)["commit"]["message"]
    match = PROBE_MESSAGE.fullmatch(message.rstrip("\n"))
    if match and int(match[1]) == number and int(match[2]) == run_id:
        return Probe(branch, tip, tuple(json.loads(match[3])))
    return None


def find_probes(settings: common.Settings, trains: dict[str, str], refs: dict[str, str], *,
                dry_run: bool) -> dict[str, dict[int, Probe]]:
    """Find the current probes and discard refs left over from an earlier train."""
    found: dict[str, dict[int, Probe]] = {}
    runs = {}
    for branch, tip in refs.items():
        base, _, number = branch.removeprefix(PROBE_PREFIX).partition("/")
        train = common.PREFIX + base
        if number.isdecimal() and train in trains and trains[train] != base:
            if tip == base:
                found.setdefault(train, {})[int(number)] = Probe(branch, tip)
                continue
            if train not in runs:
                runs[train] = common.run_of(settings, train, trains[train])
            run = runs[train]
            if run and (probe := _read_probe(branch, tip, int(number), run["id"])):
                found.setdefault(train, {})[int(number)] = probe
                continue
        if not dry_run:
            common.delete_branch(branch)
    return found


def _make_probe(base: str, member: common.Member, run: dict, files: tuple[str, ...],
                probe: Probe | None) -> tuple[Probe | None, str]:
    branch = f"{PROBE_PREFIX}{base}/{member.number}"
    if probe is None:
        try:
            common.create_branch(branch, base)
        except ApiError as exc:
            if exc.status != 422 or "Reference already exists" not in str(exc):
                raise
            # A create can succeed before the new ref is visible in the listing.
            tip = common.branch_head(branch)
            if tip != base:
                if existing := _read_probe(branch, tip, member.number, run["id"]):
                    return existing, ""
                common.delete_branch(branch)
                common.create_branch(branch, base)
    message = (f"Probe pull request #{member.number} for the merge train\n\n"
               f"Run: {run['id']}\nTest files: {json.dumps(files)}")
    try:
        merge = common.merge_into_branch(branch, member.head, message)
    except ApiError as exc:
        if exc.status != 409:
            raise
        return None, "the pull request conflicts with the train's base"
    if merge is None:
        return None, "the train's base already contains the pull request's head"
    return Probe(branch, merge["sha"], files), ""


def _probe_verdict(settings: common.Settings, probe: Probe, run: dict) -> tuple[str, str]:
    run_id, url = run["id"], run["html_url"]
    jobs = list(common.all_jobs(run_id, common.run_jobs(run_id)))
    check = next((job for job in jobs if job["name"] == settings.check), None)
    if check is None or check["status"] != "completed":
        if run["status"] == "completed":
            return "retry", f"{url} completed without finishing `{settings.check}`"
        return "pending", f"{url} is {run['status']}"
    if check["conclusion"] == "success":
        return "pass", f"the probe passed ({url})"
    failed = [job for job in jobs if job["status"] == "completed"]
    for job in failed:
        if job["conclusion"] == "failure":
            tests = job_test_ids(job, raise_outage=True) or ()
            if any(test_file(test_id) in probe.files for test_id in tests):
                return "fail", f"the probe failed in a named file ({url})"
    if (run["conclusion"] == "cancelled" or any(job["conclusion"] == "cancelled" for job in failed)
            or common.no_runner(settings, failed)):
        return "retry", f"{url} was cancelled or no runner picked up its failed jobs"
    return "undecided", f"{url} did not establish a failure in a named file"


def _dispatch(settings: common.Settings, probe: Probe, pull: dict, after_id: int = 0) -> tuple[dict | None, str]:
    try:
        run = common.dispatch(settings, probe.branch, probe.tip, pulls=[pull],
                              inputs={settings.targeted_input: json.dumps(probe.files)}, after_id=after_id)
    except ApiError as exc:
        if exc.status != 422 or "Unexpected inputs provided" not in str(exc):
            raise
        return None, str(exc).splitlines()[0]
    return run, ""


def _advance_probe(settings: common.Settings, probe: Probe, pull: dict) -> tuple[str, str]:
    runs = common.runs_of(settings, probe.branch, probe.tip)
    if not runs:
        run, refused = _dispatch(settings, probe, pull)
        if refused:
            return "undecided", refused
        if run is None:
            return "pending", "dispatched; waiting for the run to be listed"
        runs = [run]
    run = runs[0]
    verdict, reason = _probe_verdict(settings, probe, run)
    if verdict != "retry":
        return verdict, reason
    if len(runs) >= 2:
        return "undecided", f"{reason}; the first attempt was {runs[1]['html_url']}"
    _, refused = _dispatch(settings, probe, pull, after_id=run["id"])
    if refused:
        return "undecided", f"{reason}; retry refused: {refused}"
    return "pending", f"{reason}; dispatched one retry"


def _aboard(settings: common.Settings, member: common.Member, pull: dict) -> bool:
    return (pull["state"] == "open" and not pull["merged"] and pull["head"]["sha"] == member.head
            and not common.labels(pull).isdisjoint(settings.queue_labels))


def _apply(settings: common.Settings, pull: dict, run: dict, marker: str, verdict: str, reason: str) -> None:
    if verdict == "fail":
        common.eject(pull, settings, f"{reason}. The batch run was {run['html_url']}.", marker=marker)
        return
    label = common.CLEARED if verdict == "pass" else common.SUSPECT
    if label not in common.labels(pull):
        common.add_label(pull["number"], label)
    next_ride = ("cleared this pull request for a full run" if verdict == "pass"
                 else "will retest this pull request")
    common.comment(pull["number"], f"The merge train {next_ride}: {reason}.\n\n{marker}")


def _fallback(settings: common.Settings, members: list[common.Member], pulls: list[dict], run: dict,
              marker: str) -> None:
    if len(members) == 1:
        if not marker or not common.labels(pulls[0]).isdisjoint(settings.queue_labels):
            common.eject(pulls[0], settings,
                         f"the full run failed with this pull request alone on the train: {run['html_url']}",
                         marker=marker)
        return
    batch = common.numbers(members)
    for pull in pulls:
        if common.SUSPECT not in common.labels(pull):
            common.add_label(pull["number"], common.SUSPECT)
        if settings.targeted_input:
            common.unlabel(pull, common.CLEARED)
        if not marker or not common.has_comment_marker(pull["number"], run["created_at"], marker):
            suffix = f"\n\n{marker}" if marker else ""
            common.comment(pull["number"], f"The merge train's run with {batch} failed: {run['html_url']}\n\n"
                           "Each of them is retested with only the ancestors it needs. A pull request "
                           "that fails on its own is removed "
                           f"from the queue.{suffix}")
    print(f"Run {run['html_url']} failed with {batch}; each is retested with only the ancestors it needs.")


def red(settings: common.Settings, branch: str, members: list[common.Member], run: dict, jobs: dict,
        probes: dict[int, Probe]) -> bool:
    """Settle a red train. Return false while any probe still needs a verdict."""
    pulls = [common.get_pull(member.number) for member in members]
    repo = pulls[0]["base"]["repo"]["full_name"]
    if not settings.targeted_input:
        _fallback(settings, members, pulls, run, "")
        report_failed_tests(repo, members, run, read_failures(run["id"], jobs).ids)
        return True

    start = f"<!-- repo-gates: train run {run['id']} -->"
    verdict_marker = f"<!-- repo-gates: probe for train run {run['id']} -->"
    fail_marker = f"<!-- repo-gates: failed probe -->\n{verdict_marker}"
    since = run["created_at"]
    aboard = set()
    for member, pull in zip(members, pulls):
        if _aboard(settings, member, pull):
            aboard.add(member.number)
        else:
            # A pass cleared the probed head only; a pushed or dequeued member rides as usual.
            common.unlabel(pull, common.CLEARED)
    files = next((probe.files for probe in probes.values() if probe.files), None)
    if files is None:
        failures = read_failures(run["id"], jobs, settings.check)
        files = failures.files
        if not probes:
            report_failed_tests(repo, members, run, failures.ids)
            labeled = any(common.labels(pull) & {common.CLEARED, common.SUSPECT} for pull in pulls)
            if not files or labeled or len(aboard) < 2:
                started = len(members) > 1 and any(
                    common.has_comment_marker(pull["number"], since, start) for pull in pulls)
                if not started:
                    _fallback(settings, members, pulls, run, f"<!-- repo-gates: solo for train run {run['id']} -->")
                    return True

    pending, blocked = set(), {}
    parents = {member.parent for member in members if member.parent is not None}
    base = branch.removeprefix(common.PREFIX)
    for member, pull in zip(members, pulls):
        number = member.number
        inherited = blocked.get(member.parent)
        if inherited:
            blocked[number] = inherited
        if number in parents and common.has_comment_marker(number, since, fail_marker):
            blocked[number] = f"ancestor #{number} failed its probe"
            continue
        if number not in aboard:
            blocked.setdefault(number, f"ancestor #{number} left the search")
            continue
        if common.has_comment_marker(number, since, verdict_marker):
            continue
        if inherited:
            verdict, reason = "undecided", f"{inherited}. It waits for its base to be settled"
        else:
            verdict = "undecided"
            probe = probes.get(number)
            if probe is None or not probe.files:
                if not common.has_comment_marker(number, since, start):
                    common.comment(number, f"The merge train is checking this pull request separately after "
                                   f"its batch failed ({run['html_url']}).\n\n{start}")
                reason = "the failing test files could not be recovered"
                if files:
                    probe, reason = _make_probe(base, member, run, files, probe)
            if probe is not None and probe.files:
                verdict, reason = _advance_probe(settings, probe, pull)
            if member.parent in pending:
                verdict, reason = "pending", f"waiting for ancestor #{member.parent}'s probe"
        print(f"Probe {PROBE_PREFIX}{base}/{number}: {verdict}; {reason}.")
        if verdict == "pending":
            pending.add(number)
        elif _aboard(settings, member, pull := common.get_pull(number)):
            if verdict == "fail":
                blocked[number] = f"ancestor #{number} failed its probe"
            _apply(settings, pull, run, fail_marker if verdict == "fail" else verdict_marker, verdict, reason)
        else:
            blocked.setdefault(number, f"ancestor #{number} left the search")
    return not pending


def describe(settings: common.Settings, probes: dict[int, Probe]) -> None:
    for probe in probes.values():
        run = common.run_of(settings, probe.branch, probe.tip) if probe.files else None
        state = "no run" if run is None else f"run {run['html_url']} {run['conclusion'] or run['status']}"
        print(f"Probe {probe.branch}: {state}.")
