"""Report whether dated metrics and ignore lists are on pace for their targets."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from fractions import Fraction

from . import github, gitio
from .config import Metric, Metrics
from .gitio import GateError


def _start(baseline: dict, path: str, today: date) -> tuple[date, str]:
    if "date" in baseline:
        value = baseline["date"]
        try:
            start = date.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise GateError(f"{path}: baseline date must be in YYYY-MM-DD form, got {value!r}") from exc
        if start.isoformat() != value:
            raise GateError(f"{path}: baseline date must be in YYYY-MM-DD form, got {value!r}")
        return start, "baseline date"
    if baseline.get("commit"):
        commit = baseline["commit"]
        stamp = gitio.text("show", "-s", "--format=%ct", "--end-of-options", f"{commit}^{{commit}}", "--")
        return datetime.fromtimestamp(int(stamp), timezone.utc).date(), "baseline's recorded commit"
    stamp = gitio.text("--literal-pathspecs", "log", "-1", "--format=%ct", "HEAD", "--", path).strip()
    if stamp:
        return datetime.fromtimestamp(int(stamp), timezone.utc).date(), "last commit that changed the baseline file"
    return today, "baseline has no date or commit history"


def _progress(current: int | float, baseline: int | float, target: int | float,
              start: date, due: date, today: date, higher: bool) -> tuple[str, str]:
    base, goal, value = (Fraction(str(number)) for number in (baseline, target, current))
    if today >= due:
        pace = goal
    elif today <= start:
        pace = base
    else:
        pace = base + (goal - base) * Fraction((today - start).days, (due - start).days)

    direction = -1 if higher else 1
    if direction * (value - goal) <= 0:
        status = "done"
    elif today > due:
        status = "overdue"
    else:
        status = "behind" if direction * (value - pace) > 0 else "on pace"
    display = str(pace.numerator) if pace.denominator == 1 else f"{float(pace):g}"
    return display, status


def run(config: Metrics, current: dict, baseline: dict, issue_title: str | None,
        *, today: date | None = None) -> int:
    today = today if today is not None else datetime.now(timezone.utc).date()
    rows, undated = [], []
    start = None
    failures: dict[str, list[str]] = {"behind": [], "overdue": []}
    for section, definitions in (("metrics", config.metrics), ("ignore_lists", config.ignore_lists)):
        for name, definition in sorted(definitions.items()):
            due = definition.due
            if due is None:
                undated.append(name)
                continue
            label = name if section == "metrics" else f"ignore list {name}"
            base = baseline.get(section, {}).get(name)
            if type(base) not in (int, float) or isinstance(base, float) and not math.isfinite(base):
                raise GateError(f"{config.baseline}: {label} needs a finite baseline value to report its pace")
            if start is None:
                start, source = _start(baseline, config.baseline, today)
            metric = definition if isinstance(definition, Metric) else None
            target = metric.target if metric else 0
            value = base if metric and metric.tool == "recorded" else current[section][name]
            higher = bool(metric and metric.direction == "higher")
            pace, status = _progress(value, base, target, start, due, today, higher)
            rows.append((label, str(value), str(base), str(target), str(due), str((due - today).days), pace, status))
            if status in failures:
                failures[status].append(label)

    header = ("name", "current", "baseline", "target", "due", "days left", "pace", "status")
    table = [header, *sorted(rows)]
    widths = [max(map(len, column)) for column in zip(*table)]
    lines = [f"Metrics report as of {today} UTC"]
    if start is not None:
        lines.append(f"Pace from {start} ({source})")
    lines.append("")
    for name, *values, status in table:
        numbers = "  ".join(value.rjust(width) for value, width in zip(values, widths[1:-1]))
        lines.append(f"{name:<{widths[0]}}  {numbers}  {status}")
    if undated:
        lines.extend(["", "No due date:", *(f"  {name}" for name in sorted(undated))])
    for status, names in failures.items():
        if names:
            lines.extend(["", f"{status.capitalize()}:", *(f"  {name}" for name in sorted(names))])
    text = "\n".join(lines)
    print(text)
    failed = any(failures.values())
    if failed and issue_title:
        github.report_issue(issue_title, text)
    return int(failed)
