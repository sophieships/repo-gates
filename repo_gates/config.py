"""The per-repo config, .repo-gates.toml at the repository root.

    version = "<40-character repo-gates commit SHA the workflow pins>"

    [size]
    notice_only = false    # true: report a block without failing (for a first week)

    [file_size.allowances]  # files judged to be one unit: path = bytes
    [file_size.ceilings]    # files already over the cap: path = bytes

A missing file or key takes the default above. Unknown keys are an error, so a typo
cannot silently fall back to a default. The thresholds and the cap are the same in every
repo and are set in size.py and file_size.py, not here.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field

from . import gitio
from .gitio import GateError

PATH = ".repo-gates.toml"
SHA = re.compile(r"^[0-9a-f]{40}$")


class UnknownKeyError(GateError):
    """A key this version of repo-gates does not read."""


@dataclass(frozen=True)
class Config:
    version: str | None = None
    notice_only: bool = False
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
    _known(size, {"notice_only"}, f"{where} [size]")
    _known(file_size, {"allowances", "ceilings"}, f"{where} [file_size]")

    version = data.get("version")
    if version is not None and not (isinstance(version, str) and SHA.match(version)):
        raise GateError(f"{where}: version must be a full 40-character commit SHA, got {version!r}")
    notice_only = size.get("notice_only", False)
    if not isinstance(notice_only, bool):
        raise GateError(f"{where}: size.notice_only must be true or false")
    return Config(version=version, notice_only=notice_only, allowances=_byte_limits(file_size, "allowances", where),
                  ceilings=_byte_limits(file_size, "ceilings", where))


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
    limits = _table(file_size, key, f"{where} [file_size]")
    for path, value in limits.items():
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise GateError(f"{where} [file_size.{key}]: {path} must be a positive integer, got {value!r}")
    return dict(limits)
