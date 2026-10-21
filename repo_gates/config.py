"""The per-repo config, .repo-gates.toml at the repository root.

    version = "<40-character repo-gates commit SHA the workflow pins>"

    [size]
    checkpoint = 600       # new production lines above which the checkpoint question prints
    block = 1200           # new production lines above which the gate fails without approval
    notice_only = false    # true: report a block without failing (for a first week)

    [file_size]
    cap = 20000            # bytes
    allowance_max = 37000  # bytes; no allowance counts above this

    [file_size.allowances]  # files judged to be one unit: path = bytes
    [file_size.ceilings]    # files that were over the cap when ceilings began: path = bytes

A missing file or key takes the default above. Unknown keys are an error, so a typo
cannot silently fall back to a default.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field

from . import gitio
from .gitio import GateError

PATH = ".repo-gates.toml"
SHA = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class Config:
    version: str | None = None
    checkpoint: int = 600
    block: int = 1200
    notice_only: bool = False
    cap: int = 20_000
    allowance_max: int = 37_000
    allowances: dict[str, int] = field(default_factory=dict)
    ceilings: dict[str, int] = field(default_factory=dict)


def load(rev: str | None) -> Config:
    """Read the config committed at rev, or staged in the index when rev is None."""
    raw = gitio.read_file(rev, PATH)
    where = f"{PATH} at {rev[:12]}" if rev else f"{PATH} in the index"
    return parse(raw.decode() if raw is not None else "", where)


def parse(source: str, where: str = PATH) -> Config:
    try:
        data = tomllib.loads(source)
    except tomllib.TOMLDecodeError as exc:
        raise GateError(f"{where}: {exc}") from exc
    size = _table(data, "size", where)
    file_size = _table(data, "file_size", where)
    _known(data, {"version", "size", "file_size"}, where)
    _known(size, {"checkpoint", "block", "notice_only"}, f"{where} [size]")
    _known(file_size, {"cap", "allowance_max", "allowances", "ceilings"}, f"{where} [file_size]")

    version = data.get("version")
    if version is not None and not (isinstance(version, str) and SHA.match(version)):
        raise GateError(f"{where}: version must be a full 40-character commit SHA, got {version!r}")
    notice_only = size.get("notice_only", False)
    if not isinstance(notice_only, bool):
        raise GateError(f"{where}: size.notice_only must be true or false")
    defaults = Config()
    return Config(
        version=version,
        checkpoint=_positive_int(size, "checkpoint", defaults.checkpoint, where),
        block=_positive_int(size, "block", defaults.block, where),
        notice_only=notice_only,
        cap=_positive_int(file_size, "cap", defaults.cap, where),
        allowance_max=_positive_int(file_size, "allowance_max", defaults.allowance_max, where),
        allowances=_limits(file_size, "allowances", where),
        ceilings=_limits(file_size, "ceilings", where),
    )


def _table(data: dict, key: str, where: str) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise GateError(f"{where}: {key} must be a table")
    return value


def _known(table: dict, keys: set[str], where: str) -> None:
    unknown = sorted(set(table) - keys)
    if unknown:
        raise GateError(f"{where}: unknown key {', '.join(unknown)}; known: {', '.join(sorted(keys))}")


def _positive_int(table: dict, key: str, default: int, where: str) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GateError(f"{where}: {key} must be a positive integer, got {value!r}")
    return value


def _limits(table: dict, key: str, where: str) -> dict[str, int]:
    limits = _table(table, key, f"{where} [file_size]")
    for path in limits:
        _positive_int(limits, path, 0, f"{where} [file_size.{key}]")
    return dict(limits)
