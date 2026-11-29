"""Report whether dated metrics and ignore lists are on pace for their targets."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from decimal import Decimal
from fractions import Fraction

from . import github
from .config import Metric, Metrics, PaceStart
from .gitio import GateError


def _number(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{Decimal(value.numerator) / value.denominator:.6g}"


def _progress(current: int | float, target: int | float, start: PaceStart | None,
              due: date, today: date, higher: bool) -> tuple[str, str, str]:
    value, goal = Fraction(str(current)), Fraction(str(target))
    direction = -1 if higher else 1
    remaining = direction * (value - goal)
    days = (due - today).days
    if remaining <= 0:
        status = "done"
    elif days < 0:
        status = "overdue"
    else:
        status = "open"

    display = str(target) if days <= 0 else "-"
    if start is None:
        weekly = _number(max(remaining, Fraction(0)) * 7 / days) if days > 0 else "-"
        return display, weekly, status

    pace = goal
    if days > 0:
        base = Fraction(str(start.value))
        elapsed = max(0, (today - start.date).days)
        pace = base + (goal - base) * Fraction(elapsed, elapsed + days)
        display = _number(pace)
    if status == "open":
        behind = direction * (value - pace) > 0
        status = "behind" if behind else "on pace"
        if behind != (direction * (value - Fraction(display)) > 0):
            display = str(pace)
    return display, "-", status


def run(config: Metrics, current: dict, baseline: dict, issue_title: str | None,
        *, today: date | None = None) -> int:
    today = today if today is not None else datetime.now(timezone.utc).date()
    rows, undated = [], []
    failures: dict[str, list[str]] = {"behind": [], "overdue": []}
    for section, definitions in (("metrics", config.metrics), ("ignore_lists", config.ignore_lists)):
        for name, definition in sorted(definitions.items()):
            due = definition.due
            if due is None:
                undated.append(name)
                continue
            label = name if section == "metrics" else f"ignore list {name}"
            metric = definition if isinstance(definition, Metric) else None
            target = metric.target if metric else 0
            base = baseline.get(section, {}).get(name)
            if metric and metric.tool == "recorded":
                if type(base) not in (int, float) or isinstance(base, float) and not math.isfinite(base):
                    raise GateError(f"{config.baseline}: {label} needs a finite recorded value")
                value = base
            else:
                value = current[section][name]
            higher = bool(metric and metric.direction == "higher")
            pace, weekly, status = _progress(value, target, definition.pace_start, due, today, higher)
            rows.append((label, str(value), "-" if base is None else str(base), str(target), str(due),
                         str((due - today).days), pace, weekly, status))
            if status in failures:
                failures[status].append(label)

    header = ("name", "current", "baseline", "target", "due", "days left", "pace", "per week", "status")
    table = [header, *sorted(rows)]
    widths = [max(map(len, column)) for column in zip(*table)]
    lines = [f"Metrics report as of {today} UTC", ""]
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
