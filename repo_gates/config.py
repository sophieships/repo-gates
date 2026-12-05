"""The per-repo config, .repo-gates.toml at the repository root.

    version = "<40-character repo-gates commit SHA the workflow pins>"

    [size]
    notice_only = false    # true: report a block without failing (for a first week)

    [file_size.allowances]  # files judged to be one unit: path = bytes
    [file_size.ceilings]    # files already over the cap: path = bytes

    [metrics]               # the architecture-metrics ratchet; see metrics.py
    baseline = "scripts/metrics-baseline.json"
    node_bin = "node_modules/.bin"

    [metrics.metric."backend.import_cycles"]   # one table per metric
    tool = "grimp"          # what measures it, with that tool's keys (METRIC_TOOLS)
    direction = "lower"     # or "higher": which way is better
    target = 0              # where the metric should end up; omitted for none

    [metrics.ignore_list.knip_ignores]         # one table per ignore list
    kind = "json"           # lines, json or pattern, with that kind's keys (IGNORE_KINDS)
    removals_tighten = false  # lines or pattern; true: removing only entries needs no label

    [ci_budget]             # CI time budgets; see ci_audit.py
    min_runs = 10           # a job with fewer runs is not judged
    setup_patterns = []     # regexes matched at the start of a step name, besides ci_audit's
    include_hosted = false

    [ci_budget.jobs."ci.yml"]  # one table per workflow file: job name = seconds
    "lint-and-test (3.11)" = 420

    [ci_budget.slot_wait_p95]
    "ci.yml" = 30

    [public_text]           # the public-text check; see public_text.py
    allow = [{ path = "docs/*", line = 'localhost:8000' }]  # lines no pattern may fail

    [public_text.patterns]  # the repo's own patterns: name = regular expression

A missing file or key takes the default above. Unknown keys are an error, so a typo
cannot silently fall back to a default. The thresholds and the cap are the same in every
repo and are set in size.py and file_size.py, not here.
"""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
from pathlib import Path

from . import gitio
from .gitio import GateError

PATH = ".repo-gates.toml"
SHA = re.compile(r"^[0-9a-f]{40}$")


class UnknownKeyError(GateError):
    """A key this version of repo-gates does not read."""


# Each metric tool and ignore-list kind: (required keys, optional keys) besides the common ones.
METRIC_TOOLS = {
    "grimp": ({"package", "count"}, {"cwd"}),
    "vulture": ({"paths"}, {"cwd", "min_confidence", "whitelist", "ignore_decorators", "ignore_field_bases"}),
    "jscpd": ({"paths", "format"}, {"cwd", "ignore", "percent"}),
    "madge": ({"root"}, {"cwd", "extensions", "ts_config", "count"}),
    "knip": (set(), {"cwd"}),
    "over_cap": (set(), set()),
    "pattern": ({"pattern", "paths"}, {"cwd", "count"}),
    "recorded": (set(), set()),
}
IGNORE_KINDS = {
    "lines": ({"file"}, set()),
    "json": ({"file", "keys"}, set()),
    "pattern": ({"file", "pattern"}, set()),
}
OPTION_TYPES = {"paths": list, "keys": list, "ignore_decorators": list, "ignore_field_bases": list,
                "min_confidence": int}
CYCLE_COUNTS = ("cycles", "modules", "edges")
PATTERN_COUNTS = ("matches", "files")
DIRECTIONS = ("lower", "higher")


@dataclass(frozen=True)
class PaceStart:
    date: date
    value: Fraction


@dataclass(frozen=True)
class Metric:
    tool: str
    direction: str = "lower"
    target: float | None = None
    options: dict = field(default_factory=dict)
    due: date | None = None
    pace_start: PaceStart | None = None


@dataclass(frozen=True)
class IgnoreList:
    kind: str
    options: dict = field(default_factory=dict)
    removals_tighten: bool = False
    due: date | None = None
    pace_start: PaceStart | None = None


@dataclass(frozen=True)
class Metrics:
    baseline: str
    node_bin: str = "node_modules/.bin"
    metrics: dict[str, Metric] = field(default_factory=dict)
    ignore_lists: dict[str, IgnoreList] = field(default_factory=dict)


@dataclass(frozen=True)
class CiBudget:
    min_runs: int = 10
    setup_patterns: tuple[str, ...] = ()
    jobs: dict[str, dict[str, int]] = field(default_factory=dict)  # workflow file -> job name -> seconds
    slot_wait_p95: dict[str, int] = field(default_factory=dict)
    include_hosted: bool = False


@dataclass(frozen=True)
class Allow:
    """A line the public-text patterns may not fail: path is an fnmatch glob, line a
    regular expression searched in the line; None matches anything."""
    path: str | None = None
    line: str | None = None


@dataclass(frozen=True)
class PublicText:
    patterns: dict[str, str] = field(default_factory=dict)
    allow: tuple[Allow, ...] = ()


@dataclass(frozen=True)
class Config:
    version: str | None = None
    notice_only: bool = False
    allowances: dict[str, int] = field(default_factory=dict)
    ceilings: dict[str, int] = field(default_factory=dict)
    metrics: Metrics | None = None
    ci_budget: CiBudget | None = None
    public_text: PublicText = PublicText()


def load(rev: str | None) -> Config:
    """Read the config committed at rev, or staged in the index when rev is None."""
    raw = gitio.read_file(rev, PATH)
    where = f"{PATH} at {rev[:12]}" if rev else f"{PATH} in the index"
    return parse(raw.decode() if raw is not None else "", where)


def worktree_path() -> Path:
    """The config file in the working tree at the repository root, as regular_file checks it."""
    return regular_file(Path(gitio.text("rev-parse", "--show-toplevel").strip()), PATH)


def load_worktree() -> Config:
    """Read the config in the working tree at the repository root, as the metrics commands do."""
    path = worktree_path()
    return parse(path.read_text() if path.exists() else "", PATH)


def regular_file(root: Path, rel: str) -> Path:
    """root / rel, refused when it or a directory on the way to it is a symlink, or when it
    exists and is not a regular file: the guard judges the blob git stores at rel, which
    for a symlink is only the target's name."""
    if link := first_symlink(root, Path(rel)):
        raise GateError(f"{rel}: {link.relative_to(root)} is a symlink; the guard reads the blob git "
                        "stores there, so it must be a regular file")
    path = root / rel
    if path.exists() and not path.is_file():
        raise GateError(f"{rel} is not a regular file")
    return path


def first_symlink(root: Path, rel: Path) -> Path | None:
    path = root
    for part in rel.parts:
        path = path / part
        if path.is_symlink():
            return path
    return None


def parse(source: str, where: str = PATH) -> Config:
    try:
        data = tomllib.loads(source)
    except tomllib.TOMLDecodeError as exc:
        raise GateError(f"{where}: {exc}") from exc
    size = _table(data, "size", where)
    file_size = _table(data, "file_size", where)
    _known(data, {"version", "size", "file_size", "metrics", "ci_budget", "public_text"}, where)
    _known(size, {"notice_only"}, f"{where} [size]")
    _known(file_size, {"allowances", "ceilings"}, f"{where} [file_size]")

    version = data.get("version")
    if version is not None and not (isinstance(version, str) and SHA.match(version)):
        raise GateError(f"{where}: version must be a full 40-character commit SHA, got {version!r}")
    notice_only = size.get("notice_only", False)
    if not isinstance(notice_only, bool):
        raise GateError(f"{where}: size.notice_only must be true or false")
    return Config(version=version, notice_only=notice_only, allowances=_byte_limits(file_size, "allowances", where),
                  ceilings=_byte_limits(file_size, "ceilings", where), metrics=_metrics(data, where),
                  ci_budget=_ci_budget(data, where), public_text=_public_text(data, where))


def _table(data: dict, key: str, where: str) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise GateError(f"{where}: {key} must be a table")
    return value


def _known(table: dict, keys: set[str], where: str) -> None:
    unknown = sorted(set(table) - keys)
    if unknown:
        raise UnknownKeyError(f"{where}: unknown key {', '.join(unknown)}; known: {', '.join(sorted(keys))}")


def _byte_limits(file_size: dict, key: str, where: str) -> dict[str, int]:
    return _integer_limits(_table(file_size, key, f"{where} [file_size]"), f"{where} [file_size.{key}]")


def _integer_limits(table: dict, where: str, *, allow_zero: bool = False) -> dict[str, int]:
    minimum = 0 if allow_zero else 1
    for name, value in table.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            kind = "nonnegative" if allow_zero else "positive"
            raise GateError(f"{where}: {name} must be a {kind} integer, got {value!r}")
    return dict(table)


def _ci_budget(data: dict, where: str) -> CiBudget | None:
    if "ci_budget" not in data:
        return None
    table = _table(data, "ci_budget", where)
    file, where = where, f"{where} [ci_budget]"
    _known(table, {"min_runs", "setup_patterns", "jobs", "slot_wait_p95", "include_hosted"}, where)
    min_runs = _integer_limits({"min_runs": table.get("min_runs", 10)}, where)["min_runs"]
    include_hosted = table.get("include_hosted", False)
    if not isinstance(include_hosted, bool):
        raise GateError(f"{where}: include_hosted must be true or false, got {include_hosted!r}")
    patterns = table.get("setup_patterns", [])
    if not isinstance(patterns, list) or not all(isinstance(p, str) and p for p in patterns):
        raise GateError(f"{where}: setup_patterns must be a list of regular expressions")
    for pattern in patterns:
        _regex(pattern, f"{where}: setup pattern {pattern!r}")
    workflows = _table(table, "jobs", where)
    jobs = {workflow: _integer_limits(_table(workflows, workflow, f"{where} jobs"),
                                      f'{file} [ci_budget.jobs."{workflow}"]') for workflow in workflows}
    slot_wait_p95 = _integer_limits(_table(table, "slot_wait_p95", where),
                                    f"{file} [ci_budget.slot_wait_p95]", allow_zero=True)
    return CiBudget(min_runs=min_runs, setup_patterns=tuple(patterns), jobs=jobs, slot_wait_p95=slot_wait_p95,
                    include_hosted=include_hosted)


def _metrics(data: dict, where: str) -> Metrics | None:
    if "metrics" not in data:
        return None
    table = _table(data, "metrics", where)
    file, where = where, f"{where} [metrics]"
    _known(table, {"baseline", "node_bin", "metric", "ignore_list"}, where)
    baseline, node_bin = table.get("baseline"), table.get("node_bin", "node_modules/.bin")
    if not isinstance(baseline, str) or not baseline:
        raise GateError(f"{where}: baseline must be the path of the baseline JSON file")
    if not isinstance(node_bin, str):
        raise GateError(f"{where}: node_bin must be a path")
    _repo_path(baseline, "baseline", where)
    _repo_path(node_bin, "node_bin", where)
    metrics = {}
    for name, spec in _table(table, "metric", where).items():
        at = f'{file} [metrics.metric."{name}"]'
        tool = _kind(spec, "tool", METRIC_TOOLS, at)
        options = _options(spec, METRIC_TOOLS[tool], {"tool", "direction", "target", "due", "pace_start"}, at)
        direction, target = spec.get("direction", "lower"), spec.get("target")
        due = _calendar_date(spec["due"], "due", at) if "due" in spec else None
        if direction not in DIRECTIONS:
            raise GateError(f"{at}: direction must be lower or higher, got {direction!r}")
        if target is not None and (isinstance(target, bool) or not isinstance(target, (int, float))):
            raise GateError(f"{at}: target must be a number, got {target!r}")
        if due is not None and (target is None or isinstance(target, float) and not math.isfinite(target)):
            raise GateError(f"{at}: due requires a finite numeric target")
        # find_spec on a dotted name imports, and so runs, its parent packages.
        if tool == "grimp" and not options["package"].isidentifier():
            raise GateError(f"{at}: package must be a top-level package name, got {options['package']!r}")
        # A madge metric written before count existed counted --circular's chains; each
        # component holds at least one of them, so its baseline still holds for cycles.
        if tool == "madge":
            options.setdefault("count", "cycles")
        if tool in ("grimp", "madge") and options["count"] not in CYCLE_COUNTS:
            raise GateError(f"{at}: count must be cycles, modules or edges, got {options['count']!r}")
        if tool == "pattern":
            options.setdefault("count", "matches")
            if options["count"] not in PATTERN_COUNTS:
                raise GateError(f"{at}: count must be matches or files, got {options['count']!r}")
            pattern = options["pattern"]
            if "[[:" in pattern:
                raise GateError(f"{at}: pattern uses a POSIX bracket class; use Python re syntax")
            _regex(pattern, f"{at}: pattern")
        if "cwd" in options:
            _repo_path(options["cwd"], "cwd", at)
        metrics[name] = Metric(tool=tool, direction=direction, target=target, options=options, due=due,
                               pace_start=_pace_start(spec, due, at))
    ignore_lists = {}
    for name, spec in _table(table, "ignore_list", where).items():
        at = f'{file} [metrics.ignore_list."{name}"]'
        kind = _kind(spec, "kind", IGNORE_KINDS, at)
        options = _options(spec, IGNORE_KINDS[kind], {"kind", "removals_tighten", "due", "pace_start"}, at)
        removals_tighten = spec.get("removals_tighten", False)
        if not isinstance(removals_tighten, bool):
            raise GateError(f"{at}: removals_tighten must be true or false")
        if removals_tighten and kind == "json":
            raise GateError(f"{at}: removals_tighten applies to lines and pattern lists; removing an entry "
                            "from a json list also edits the lines around it")
        if kind == "pattern":
            _regex(options["pattern"], f"{at}: pattern")
        _repo_path(options["file"], "file", at)
        due = _calendar_date(spec["due"], "due", at) if "due" in spec else None
        ignore_lists[name] = IgnoreList(kind=kind, options=options, removals_tighten=removals_tighten,
                                       due=due, pace_start=_pace_start(spec, due, at))
    return Metrics(baseline=baseline, node_bin=node_bin, metrics=metrics, ignore_lists=ignore_lists)


def _calendar_date(value: object, key: str, where: str) -> date:
    if type(value) is not date:
        raise GateError(f"{where}: {key} must be an unquoted date in YYYY-MM-DD form, got {value!r}")
    return value


def _pace_start(spec: dict, due: date | None, where: str) -> PaceStart | None:
    if "pace_start" not in spec:
        return None
    if due is None:
        raise GateError(f"{where}: pace_start requires due on the same table")
    table = _table(spec, "pace_start", where)
    _known(table, {"date", "value"}, f"{where} pace_start")
    start = _calendar_date(table.get("date"), "pace_start.date", where)
    if start >= due:
        raise GateError(f"{where}: pace_start.date must be earlier than due ({start} >= {due})")
    value = table.get("value")
    if type(value) not in (int, float) or isinstance(value, float) and not math.isfinite(value):
        raise GateError(f"{where}: pace_start.value must be a finite number, got {value!r}")
    return PaceStart(start, Fraction(str(value)))


def _public_text(data: dict, where: str) -> PublicText:
    table = _table(data, "public_text", where)
    where = f"{where} [public_text]"
    _known(table, {"patterns", "allow"}, where)
    patterns = _table(table, "patterns", where)
    for name, pattern in patterns.items():
        if not isinstance(pattern, str):
            raise GateError(f"{where}: pattern {name} must be a regular expression string, got {pattern!r}")
        _regex(pattern, f"{where}: pattern {name}")
    entries = table.get("allow", [])
    if not isinstance(entries, list):
        raise GateError(f"{where}: allow must be a list of tables with path, line or both")
    allow = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry:
            raise GateError(f"{where}: each allow entry must be a table with path, line or both, got {entry!r}")
        _known(entry, {"path", "line"}, f"{where} allow entry")
        for key, value in entry.items():
            if not isinstance(value, str) or not value:
                raise GateError(f"{where}: allow {key} must be a non-empty string, got {value!r}")
        if "line" in entry:
            _regex(entry["line"], f"{where}: allow line")
        allow.append(Allow(path=entry.get("path"), line=entry.get("line")))
    return PublicText(patterns=dict(patterns), allow=tuple(allow))


def _regex(pattern: str, where: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise GateError(f"{where} is not a valid regular expression: {exc}") from exc


def _repo_path(value: str, key: str, where: str) -> None:
    """Refuse a path the guard cannot read with git ls-tree: for "scripts/" it lists the
    directory's children and for "." every root entry, so an unrelated entry would answer."""
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise GateError(f"{where}: {key} must be a relative path inside the repository with no empty, "
                        f"'.' or '..' part and no trailing slash, got {value!r}")


def _kind(spec: object, key: str, kinds: dict, where: str) -> str:
    if not isinstance(spec, dict):
        raise GateError(f"{where}: must be a table")
    value = spec.get(key)
    if not isinstance(value, str) or value not in kinds:
        raise GateError(f"{where}: {key} must be one of {', '.join(kinds)}, got {value!r}")
    return value


def _options(spec: dict, keys: tuple[set[str], set[str]], common: set[str], where: str) -> dict:
    required, optional = keys
    _known(spec, required | optional | common, where)
    missing = sorted(required - set(spec))
    if missing:
        raise GateError(f"{where}: missing key {', '.join(missing)}")
    options = {key: value for key, value in spec.items() if key not in common}
    for key, value in options.items():
        kind = OPTION_TYPES.get(key, str)
        if kind is list:
            ok = isinstance(value, list) and value and all(isinstance(v, str) for v in value)
        else:
            ok = isinstance(value, kind) and not isinstance(value, bool)
        if not ok:
            want = {list: "a list of strings", int: "an integer", str: "a string"}[kind]
            raise GateError(f"{where}: {key} must be {want}, got {value!r}")
    return options
