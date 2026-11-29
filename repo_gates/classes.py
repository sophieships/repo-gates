"""Which class a path belongs to, from .gitattributes and built-in path defaults.

Classes, in the order they are decided:

1. generated: git or Linguist marks the path binary, -diff, linguist-generated or
   linguist-vendored.
2. The `size-class` attribute, when set: test, docs, fixture or production.
3. Built-in defaults: lockfiles are generated; test, fixture and doc paths below.
4. Everything else is production.

The PR-size gate counts only production lines. Fixtures share the docs bucket in the
size line.
"""

from __future__ import annotations

import re

from .gitio import GateError

PRODUCTION, TESTS, DOCS, GENERATED = "production", "tests", "docs", "generated"

SIZE_CLASS_VALUES = {"test": TESTS, "docs": DOCS, "fixture": DOCS, "production": PRODUCTION}

LOCKFILES = re.compile(
    r"(^|/)(uv\.lock|poetry\.lock|Pipfile\.lock|Cargo\.lock|Gemfile\.lock|composer\.lock|"
    r"package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|"
    r"go\.sum|Package\.resolved)$"
)
FIXTURES = re.compile(r"(^|/)(fixtures|testdata)/")
TESTS_RE = re.compile(
    r"(^|/)(tests?|__tests__|__snapshots__|e2e)/"
    r"|(^|/)[^/]+\.(test|spec)\.[^/]+$"
    r"|(^|/)[^/]+_test\.[^/]+$"
    r"|(^|/)test_[^/]*\.py$"
    r"|(^|/)conftest\.py$"
    r"|\.snap$"
)
DOCS_RE = re.compile(r"(^|/)docs/|\.(md|mdx|rst)$", re.IGNORECASE)


def is_binary(attrs: dict[str, str]) -> bool:
    return attrs.get("binary") == "set" or attrs.get("diff") == "unset"


def is_generated(attrs: dict[str, str]) -> bool:
    return (
        is_binary(attrs)
        or attrs.get("linguist-generated") in ("set", "true")
        or attrs.get("linguist-vendored") in ("set", "true")
    )


def classify(path: str, attrs: dict[str, str]) -> str:
    """Return the class of path given its attributes (see the module docstring)."""
    if is_generated(attrs):
        return GENERATED
    value = attrs.get("size-class", "unspecified")
    if value not in ("unspecified", "unset"):
        if value not in SIZE_CLASS_VALUES:
            raise GateError(
                f"{path}: size-class={value} in .gitattributes; use test, docs, fixture or production"
            )
        return SIZE_CLASS_VALUES[value]
    if LOCKFILES.search(path):
        return GENERATED
    if FIXTURES.search(path):
        return DOCS
    if TESTS_RE.search(path):
        return TESTS
    if DOCS_RE.search(path):
        return DOCS
    return PRODUCTION
