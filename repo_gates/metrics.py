"""The architecture-metrics ratchet, declared under [metrics] in .repo-gates.toml.

    measure [--out FILE]   print (or write) the current metrics as JSON
    check                  fail when a metric is worse than the baseline or an ignore list
                           has grown
    report                 check whether dated metrics and ignore lists are on pace
    tighten                rewrite the baseline with every metric that improved; a value
                           never moves away from its target
    record KEY=VALUE ...   store a metric measured outside CI (mutation scores); a value
                           worse than the baseline is refused

Each metric has a tool, a direction (lower or higher is better) and a target. The tools
run from the repository's own environment: Python tools through `uv run --quiet
--no-sync python` in the metric's cwd, Node tools from [metrics] node_bin. repo-gates installs
none of them.

The baseline is JSON at [metrics] baseline: the measured metrics, recorded metrics,
split groups (files split from one, whose co-change share over the last 400 commits must
not rise) and ignore-list sizes. `repo-gates guard` refuses a pull request that loosens
it without the `ratchet-loosen` label.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path

from . import classes, file_size, gitio, metrics_report
from .config import PATH as CONFIG_PATH
from .config import Config, IgnoreList, Metric, Metrics, first_symlink, regular_file
from .gitio import GateError

PYTHON = ("uv", "run", "--quiet", "--no-sync", "python")
COUPLING_COMMITS = 400
BYTE_BREAK = re.compile(rb"[\v\f\x1c-\x1e]|\r(?!\n)")
TEXT_BREAK = re.compile("[\x85\u2028\u2029]")

# The package's import graph, module -> the modules it imports, as JSON; repo-gates counts
# its cycles. It runs under -P, so the repository is not on sys.path while grimp loads; the
# measured package is then found through the cwd appended last, behind the installed and
# standard modules. grimp locates a top-level package with find_spec without running it
# and parses its files statically; cache_dir=None keeps it from reading a .grimp_cache in
# the tree.
GRIMP_SCRIPT = """\
import grimp, json, os, sys
sys.path.append(os.getcwd())
g = grimp.build_graph(sys.argv[1], include_external_packages=False, cache_dir=None)
print(json.dumps({m: sorted(g.find_modules_directly_imported_by(m)) for m in sorted(g.modules)}))
"""

# The annotated class-body names, as JSON [path, line, name], of each class under the
# vulture paths that inherits from a named base. A base is matched as written (Page[Item]
# as Page); one that is not named leads, by its last dotted part, to the classes of that
# name under the paths and their bases. A ClassVar is not a field. It runs in the
# repository's Python, which parses the syntax vulture parsed, and finds files as vulture
# 2.14 does.
FIELDS_SCRIPT = """\
import ast, json, pathlib, sys, tokenize
named, paths = json.loads(sys.argv[1])
def dotted(node):
    if isinstance(node, ast.Subscript):
        node = node.value
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None
def classvar(annotation):
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        name = annotation.value.split("[")[0].strip()
    else:
        name = dotted(annotation) or ""
    return name.rsplit(".", 1)[-1] == "ClassVar"
files = []
for path in map(pathlib.Path, paths):
    path = path.resolve()
    files += [path] if path.is_file() else sorted(path.rglob("*.py"))
classes, fields = {}, []
for file in files:
    with tokenize.open(file) as f:
        tree = ast.parse(f.read(), str(file))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            bases = [b for b in map(dotted, node.bases) if b]
            classes.setdefault(node.name, []).extend(bases)
            fields += [(bases, str(file.resolve()), s.lineno, s.target.id) for s in node.body
                       if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
                       and not classvar(s.annotation)]
def inherits(bases, seen):
    for base in bases:
        if base in named:
            return True
        local = base.rsplit(".", 1)[-1]
        if local not in seen:
            seen.add(local)
            if inherits(classes.get(local, ()), seen):
                return True
    return False
print(json.dumps([field for bases, *field in fields if inherits(bases, set())]))
"""
VULTURE_VARIABLE = re.compile(r"^(.+):(\d+): unused variable '([^']+)' \(")


# madge reads imports through precinct and drops those of a file it cannot parse. precinct
# reports a .js file it cannot parse only under NODE_DEBUG=precinct; for .ts and .tsx the
# detective throws, and dependency-tree catches the error and logs it only under
# NODE_DEBUG=tree, which writes gigabytes. This preload names each file whose imports
# precinct.paperwork failed to read. It wraps precinct only when a require("precinct")
# passes through it, so it says when it has; madge loads precinct through dependency-tree
# at startup, so a run without that line read files the hook never saw.
MADGE_HOOK = """\
const Module = require("module"), load = Module._load;
Module._load = function (request) {
  const exported = load.apply(this, arguments);
  if (request === "precinct" && typeof exported.paperwork === "function" && !exported.paperwork.repoGates) {
    const paperwork = exported.paperwork;
    const wrapper = function (file) {
      try { return paperwork.apply(this, arguments); } catch (error) {
        process.stderr.write(`repo-gates: could not parse ${file}: ${error.message}\\n`);
        throw error;
      }
    };
    exported.paperwork = wrapper;
    if (exported.paperwork === wrapper) {
      wrapper.repoGates = true;
      process.stderr.write("\\nrepo-gates: precinct hooked\\n");
    }
  }
  return exported;
};
"""
MADGE_UNPARSED = re.compile(r"^(?:PRECINCT \d+: could not parse content: |repo-gates: could not parse ).*$", re.M)
MADGE_HOOKED = re.compile(r"^repo-gates: precinct hooked$", re.M)


def python(*args: str) -> list[str]:
    """The repository's Python in safe-path mode: a module in the measured tree, such as a
    pull request's own vulture.py, cannot replace the installed tool. -W ignore, which
    takes precedence over PYTHONWARNINGS, keeps a warning such as the SyntaxWarning for an
    invalid escape off stderr, where vulture reports a file it cannot parse."""
    return [*PYTHON, "-P", "-W", "ignore", *args]


def run_tool(tool: str, cmd: list[str], cwd: Path, ok_codes: tuple[int, ...] = (0,), silent: bool = False,
             env: dict[str, str] | None = None, unparsed: re.Pattern | None = None,
             hooked: re.Pattern | None = None) -> str:
    """Run a measuring tool and return its stdout, which must be UTF-8; any other exit code
    is an error, which shows the end of stderr and of stdout (where madge prints a crash),
    each under its name and left out when empty.
    When silent is set, anything the tool writes to stderr is an error too: vulture
    reports a file it cannot parse there, skips the file and exits as though it had read
    it. Each line of stderr that unparsed matches is a file the tool could not
    parse, which is an error as well, and so is a stderr that hooked does not match: the
    hook that reports those files did not attach.

    The tool writes to files, not pipes: Node writes to a pipe asynchronously on macOS,
    and a tool that calls process.exit right after printing, as madge does, loses all but
    the first 64 KB. Node writes to a file synchronously on every platform."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            returncode = subprocess.run(cmd, cwd=cwd, stdout=out, stderr=err, env=env).returncode
        except FileNotFoundError as exc:
            raise GateError(f"{cmd[0]} is not installed; install the repository's analysis tools first") from exc
        out.seek(0)
        err.seek(0)
        stdout, raw_stderr = out.read(), err.read()
    full = raw_stderr.decode(errors="replace")
    stderr = full[-4000:]
    if returncode not in ok_codes:
        printed = stdout.decode(errors="replace")[-4000:]
        tails = [name + ":\n" + tail.rstrip("\n") for name, tail in (("stderr", stderr), ("stdout", printed))
                 if tail]
        raise GateError(f"{tool} failed ({returncode}) in {cwd}:\n" + "\n".join(tails))
    if silent and raw_stderr:
        raise GateError(f"{tool} wrote to stderr in {cwd}; it skips a file it cannot parse, so its count "
                        f"would be low:\n{stderr}")
    if hooked and not hooked.search(full):
        raise GateError(f"{tool} loaded its parser where repo-gates' hook could not wrap it (through an ESM "
                        f"import or a require by path, for example), so a file it cannot parse would go "
                        f"unreported in {cwd}:\n{stderr}")
    failed = unparsed.findall(full) if unparsed else []
    if failed:
        raise GateError(f"{tool} could not parse {len(failed)} file(s) in {cwd} and dropped their imports, "
                        "so its count would be low:\n" + "\n".join(failed[:20]))
    return utf8(tool, stdout)


def utf8(tool: str, raw: bytes) -> str:
    try:
        return raw.decode()
    except UnicodeDecodeError as exc:
        raise GateError(f"could not read the output of {tool}: it is not UTF-8 ({exc})") from exc


def tool_json(tool: str, out: str):
    try:
        return json.loads(out)
    except ValueError as exc:
        raise GateError(f"could not read the output of {tool}: {exc}") from exc


class Measurer:
    """Runs the tools for one measurement; grimp and madge run once per graph for all of its counts."""

    def __init__(self, root: Path, config: Metrics):
        self.root, self.config = root, config
        self._cycles: dict[tuple, dict[str, int]] = {}
        self.detail: dict[str, float] = {}

    def _cwd(self, metric: Metric) -> Path:
        """The metric's cwd, checked first: subprocess raises the same FileNotFoundError for
        a missing cwd as for a missing tool."""
        cwd = metric.options.get("cwd", ".")
        if not (self.root / cwd).is_dir():
            raise GateError(f"{metric.tool}: its cwd {cwd} is not a directory")
        return self.root / cwd

    def _bin(self, tool: str) -> str:
        return str(self.root / self.config.node_bin / tool)

    def value(self, metric: Metric) -> int:
        tool, options, cwd = metric.tool, metric.options, self._cwd(metric)
        if tool in ("grimp", "madge"):
            key = (tool, cwd, *sorted((k, v) for k, v in options.items() if k != "count"))
            if key not in self._cycles:
                self._cycles[key] = cycle_counts(import_graph(tool, self._graph_json(metric, cwd)))
            return self._cycles[key][options["count"]]
        if tool == "vulture":
            out = run_tool("vulture", self._vulture_cmd(metric, cwd), cwd, ok_codes=(0, 3), silent=True)
            if "ignore_field_bases" in options:
                args = json.dumps([options["ignore_field_bases"], options["paths"]])
                fields = tool_json("ignore_field_bases",
                                   run_tool("ignore_field_bases", python("-c", FIELDS_SCRIPT, args), cwd, silent=True))
                out = without_fields(out, cwd, {tuple(field) for field in fields})
            return vulture_findings(out)
        if tool == "jscpd":
            tokens, percent = self._jscpd(metric, cwd)
            if "percent" in options:
                self.detail[options["percent"]] = percent
            return tokens
        if tool == "knip":
            return knip_findings(run_tool("knip", [self._bin("knip"), "--no-config-hints", "--reporter", "json"],
                                          cwd, ok_codes=(0, 1)))
        if tool == "over_cap":
            return over_cap_files(self.root)
        if tool == "pattern":
            return pattern_count(self.root, cwd, options)
        raise GateError(f"{tool} metrics are recorded with `repo-gates metrics record`, not measured")

    def _graph_json(self, metric: Metric, cwd: Path) -> str:
        """The import graph grimp or madge prints."""
        options = metric.options
        if metric.tool == "grimp":
            return run_tool("grimp", python("-c", GRIMP_SCRIPT, options["package"]), cwd)
        cmd = [self._bin("madge"), "--extensions", options.get("extensions", "ts,tsx")]
        if "ts_config" in options:
            cmd += ["--ts-config", options["ts_config"]]
        cmd += ["--json", options["root"]]
        with tempfile.TemporaryDirectory() as tmp:
            hook = Path(tmp) / "parse-hook.js"
            hook.write_text(MADGE_HOOK)
            # First, so that no inherited preload loads precinct before the hook; Node
            # reads a backslash inside a double-quoted NODE_OPTIONS value as an escape.
            quoted = str(hook).replace("\\", "\\\\").replace('"', '\\"')
            env = {**os.environ, "NODE_DEBUG": "precinct",
                   "NODE_OPTIONS": f'--require "{quoted}" {os.environ.get("NODE_OPTIONS", "")}'.strip()}
            # Without --circular, madge exits 1 only when it crashes.
            return run_tool("madge", cmd, cwd, env=env, unparsed=MADGE_UNPARSED,
                            hooked=MADGE_HOOKED)

    def _vulture_cmd(self, metric: Metric, cwd: Path) -> list[str]:
        # Every path goes before the options: vulture's parser rejects a path after one.
        cmd = [*python("-m", "vulture"), *metric.options["paths"]]
        whitelist = metric.options.get("whitelist")
        if whitelist and (cwd / whitelist).exists():
            cmd.append(str(cwd / whitelist))
        cmd += ["--min-confidence", str(metric.options.get("min_confidence", 60))]
        if "ignore_decorators" in metric.options:
            cmd += ["--ignore-decorators", ",".join(metric.options["ignore_decorators"])]
        return cmd

    def _jscpd(self, metric: Metric, cwd: Path) -> tuple[int, float]:
        options = metric.options
        # jscpd skips a file over 1,000 lines or 100 KB by default without a word, so the
        # limits are set high enough to count every file.
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [self._bin("jscpd"), "--mode", "strict", "--min-tokens", "50", "--min-lines", "5",
                   "--max-lines", "100000000", "--max-size", "10gb",
                   "--format", options["format"], "--reporters", "json", "--output", tmp]
            if "ignore" in options:
                cmd += ["--ignore", options["ignore"]]
            run_tool("jscpd", [*cmd, *options["paths"]], cwd)
            try:
                report = (Path(tmp) / "jscpd-report.json").read_bytes()
            except FileNotFoundError as exc:
                raise GateError(f"could not read the output of jscpd: {exc}") from exc
        return jscpd_totals(utf8("jscpd", report))


def vulture_findings(out: str) -> int:
    """vulture prints one finding per line."""
    return len([line for line in out.splitlines() if line.strip()])


def without_fields(out: str, cwd: Path, fields: set[tuple[str, int, str]]) -> str:
    """vulture's report without each unused variable that is one of fields, given as
    (resolved path, line, name); vulture prints a path relative to its cwd."""
    return "\n".join(line for line in out.splitlines()
                     if not ((m := VULTURE_VARIABLE.match(line))
                             and (str((cwd / m[1]).resolve()), int(m[2]), m[3]) in fields))


def jscpd_totals(report: str) -> tuple[int, float]:
    """Return the duplicated token count and percentage from jscpd's JSON report."""
    total = tool_json("jscpd", report)["statistics"]["total"]
    return total["duplicatedTokens"], total["percentageTokens"]


def import_graph(tool: str, out: str) -> dict[str, list[str]]:
    """Read the import graph grimp's script or madge --json prints: an object mapping each
    module to the list of modules it imports."""
    graph = tool_json(tool, out)
    if not (isinstance(graph, dict) and all(isinstance(deps, list) and all(isinstance(d, str) for d in deps)
                                            for deps in graph.values())):
        raise GateError(f"could not read the output of {tool}: it is not an object of module -> imported modules")
    return graph


def cycle_counts(graph: dict[str, list[str]]) -> dict[str, int]:
    """Count the import cycles of graph as its strongly connected components with more than
    one module: "cycles" the components, "modules" the modules in them and "edges" the
    imports from one module of a component to another. A self-import is none of these.
    Tarjan's algorithm, iterative so that a long import chain needs no deep recursion."""
    nodes = sorted(set(graph) | {d for deps in graph.values() for d in deps})
    imports = {n: sorted(set(graph.get(n, [])) - {n}) for n in nodes}
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    component: dict[str, int] = {}
    sizes: list[int] = []
    for root in nodes:
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            v, i = work.pop()
            if i == 0:
                index[v] = low[v] = len(index)
                stack.append(v)
                on_stack.add(v)
            deps = imports[v]
            while i < len(deps) and deps[i] in index:
                if deps[i] in on_stack:
                    low[v] = min(low[v], index[deps[i]])
                i += 1
            if i < len(deps):
                work += [(v, i + 1), (deps[i], 0)]
                continue
            if low[v] == index[v]:
                size = 0
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    component[w] = len(sizes)
                    size += 1
                    if w == v:
                        break
                sizes.append(size)
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
    cyclic = {c for c, size in enumerate(sizes) if size > 1}
    return {
        "cycles": len(cyclic),
        "modules": sum(sizes[c] for c in cyclic),
        "edges": sum(1 for v in nodes if component[v] in cyclic for w in imports[v] if component[w] == component[v]),
    }


# The keys of a knip JSON row that describe the file rather than list its issues; the
# reporter adds owners when the repository has a CODEOWNERS file. Every other key is an
# issue type, so a type a later knip adds is counted. knip 6 lists an unused file under
# its own row's files; knip 5 lists unused files in a top-level files array instead, and
# groups enum and class members under the enum or class that declares them.
KNIP_ROW_METADATA = {"file", "owners"}


def knip_findings(out: str) -> int:
    """Count every unused file and every entry under each issue type knip 5 or 6 reports."""
    report = tool_json("knip", out)
    count = len(report.get("files", []))
    for issue in report.get("issues", []):
        for key, value in issue.items():
            if key in KNIP_ROW_METADATA:
                continue
            if isinstance(value, list):
                count += len(value)
            elif isinstance(value, dict):
                count += sum(len(members) for members in value.values())
    return count


def over_cap_files(root: Path) -> int:
    """Count tracked files over the file-size cap that the cap does not skip."""
    paths = [p for p in gitio.text("ls-files", "-z").split("\0") if p]
    attrs = gitio.attributes(paths, None)
    return sum(1 for p in paths if not file_size.is_skipped(attrs.get(p, {}))
               and (root / p).is_file() and (root / p).stat().st_size > file_size.CAP)


def pattern_count(root: Path, cwd: Path, options: dict) -> int:
    """Count the matches of a multiline regex, or the files holding one, in the tracked
    text files under paths. A pathspec that matches no tracked file is an error: a typo
    would otherwise record 0 and ratchet nothing."""
    if first_symlink(root, cwd.relative_to(root)):
        return 0
    listed = gitio.git("-C", str(cwd), "ls-files", "--stage", "--full-name", "-z", "--error-unmatch",
                       "--", *options["paths"]).decode(errors="surrogateescape")
    paths = {}
    for entry in filter(None, listed.split("\0")):
        info, rel = entry.split("\t", 1)
        mode, _, _ = info.split()
        if mode in ("100644", "100755"):
            paths[rel] = root / rel
    attributes = gitio.worktree_attributes(list(paths), "binary", "diff", "text")
    regex = re.compile(options["pattern"], re.MULTILINE)
    counts = []
    for rel, path in paths.items():
        attrs = attributes[rel]
        if classes.is_binary(attrs) or attrs["text"] == "unset":
            continue
        if first_symlink(root, Path(rel)) or not path.is_file():
            continue
        data = path.read_bytes()
        # git's own test for a binary file: a NUL in the first 8,000 bytes.
        if b"\0" not in data[:8000]:
            counts.append(len(regex.findall(data.decode(errors="replace"))))
    return sum(1 for n in counts if n) if options["count"] == "files" else sum(counts)


def split_file_coupling(groups: dict[str, list[str]]) -> dict[str, float]:
    """Per split group, the share of recent commits touching it that touch more than one of its files."""
    log = gitio.text("log", "--no-merges", f"-{COUPLING_COMMITS}", "--name-only", "--format=%x00")
    touched = [set(c.strip().splitlines()) for c in log.split("\0") if c.strip()]
    result = {}
    for name, files in groups.items():
        hits = [len(c & set(files)) for c in touched if c & set(files)]
        result[name] = round(sum(1 for h in hits if h > 1) / len(hits), 3) if hits else 0.0
    return result


def ignore_list_size(root: Path, kind: str, options: dict) -> int:
    """Count the entries of one ignore list; a missing file has none."""
    path = regular_file(root, options["file"])
    return count_entries(kind, options, path.read_text()) if path.exists() else 0


def count_entries(kind: str, options: dict, text: str) -> int:
    if kind == "lines":
        return sum(1 for line in text.splitlines() if line.strip() and not line.startswith("#"))
    if kind == "json":
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise GateError(f"{options['file']} is not JSON: {exc}") from exc
        return sum(len(data.get(key, [])) for key in options["keys"])
    return len(re.findall(options["pattern"], text, re.MULTILINE))


def _measure_metrics(root: Path, config: Metrics) -> tuple[dict[str, int], dict[str, float]]:
    measurer = Measurer(root, config)
    metrics = {name: measurer.value(m) for name, m in config.metrics.items() if m.tool != "recorded"}
    return metrics, measurer.detail


def measure(root: Path, config: Metrics, baseline: dict | None) -> dict:
    """Measure every metric that is not recorded; split groups come from the baseline."""
    metrics, detail = _measure_metrics(root, config)
    groups = (baseline or {}).get("split_groups", {})
    return {
        "commit": gitio.text("rev-parse", "HEAD").strip(),
        "metrics": metrics,
        "detail": detail,
        "split_groups": groups,
        "split_file_coupling": split_file_coupling(groups),
        "ignore_lists": ignore_list_sizes(root, config, baseline or {}),
    }


def ignore_list_sizes(root: Path, config: Metrics, baseline: dict) -> dict[str, int]:
    """Count every ignore list. A missing file counts 0 only when the baseline has no
    entries for it, so deleting a list cannot pass for emptying it."""
    counts = {}
    for name, il in config.ignore_lists.items():
        base = baseline.get("ignore_lists", {}).get(name)
        if base and not (root / il.options["file"]).exists():
            raise GateError(f"ignore list {name}: {il.options['file']} is missing, but the baseline counts "
                            f"{base} entries; restore it, or drop its count from the baseline, which "
                            "needs ratchet-loosen")
        counts[name] = ignore_list_size(root, il.kind, il.options)
    return counts


def worse(config: Metrics, key: str, value: float, base: float) -> bool:
    """Whether value moved away from the target compared with base."""
    metric = config.metrics.get(key)
    higher = metric is not None and metric.direction == "higher"
    return value < base if higher else value > base


def check(config: Metrics, current: dict, baseline: dict) -> list[str]:
    """Return one line per regression."""
    failures = []
    for key, base in baseline.get("metrics", {}).items():
        metric = config.metrics.get(key)
        if base is None or (metric is not None and metric.tool == "recorded"):
            continue
        value = current["metrics"].get(key)
        if value is None:
            failures.append(f"{key}: not measured")
        elif worse(config, key, value, base):
            failures.append(f"{key}: {value} is worse than the baseline {base} (target {_target(config, key)})")
    for name, base in baseline.get("split_file_coupling", {}).items():
        value = current["split_file_coupling"].get(name, 0.0)
        if value > base:
            failures.append(f"split group {name}: co-change coupling {value} is above the baseline {base}")
    for name, base in baseline.get("ignore_lists", {}).items():
        value = current["ignore_lists"].get(name, 0)
        if value > base:
            failures.append(f"ignore list {name}: {value} entries, baseline {base}; an ignore list never grows")
    return failures


def _target(config: Metrics, key: str) -> float | None:
    metric = config.metrics.get(key)
    return metric.target if metric else None


def tighten(config: Metrics, current: dict, baseline: dict) -> dict:
    """Move every baseline value to the current one where the current one is better."""
    out = json.loads(json.dumps(baseline))
    out.setdefault("metrics", {})
    for key, value in current["metrics"].items():
        base = out["metrics"].get(key)
        if base is None or not worse(config, key, value, base):
            out["metrics"][key] = value
    for section in ("split_file_coupling", "ignore_lists"):
        old = baseline.get(section, {})
        out[section] = {name: min(value, old.get(name, value)) for name, value in current[section].items()}
    out["detail"] = current["detail"]
    out["commit"] = current["commit"]
    return out


def record(config: Metrics, baseline: dict, pairs: list[str]) -> list[str]:
    """Store recorded metrics in baseline; return one line per value refused."""
    refused = []
    for pair in pairs:
        key, _, raw = pair.partition("=")
        metric = config.metrics.get(key)
        if metric is None or metric.tool != "recorded":
            recorded = sorted(k for k, m in config.metrics.items() if m.tool == "recorded")
            raise GateError(f"{key} is not a recorded metric; recorded: {', '.join(recorded) or 'none'}")
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if not math.isfinite(value):
            raise GateError(f"{pair}: the value must be a finite number")
        base = baseline.setdefault("metrics", {}).get(key)
        if base is not None and worse(config, key, value, base):
            refused.append(f"{key}: {value} is worse than the baseline {base}; "
                           "a baseline value only moves toward its target")
        else:
            baseline["metrics"][key] = value
    return refused


def _refuse_constant(name: str) -> float:
    """Refuse NaN and Infinity, which compare false with every number."""
    raise ValueError(f"{name} is not a number the ratchet can compare")


def parse_baseline(text: str, where: str) -> dict:
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except ValueError as exc:
        raise GateError(f"{where}: {exc}") from exc


def loosenings(old: Config, new: Config, merge_base: str, head: str) -> list[str]:
    """Return one line per way head's metrics config, baseline or ignore lists are looser
    than merge_base's.

    Directions come from the merge base's config, so a change cannot flip a metric's
    direction to make a regression look like progress. Adding a metric or an ignore list
    is not loosening; changing or removing one is, and so is defining a metric the merge
    base's baseline already holds, because the definition sets the direction check uses.
    Turning on an ignore list's removals_tighten, on a new list too, is loosening;
    turning it off is not.
    Moving a due date later or removing it, or changing or removing a pace start, is loosening.
    A merge base without [metrics] has nothing to judge the first baseline by, so adding
    [metrics] is loosening. A config, baseline or ignore-list file that is not a regular
    file at head (a symlink, whose blob is its target's name) is loosening too: the metrics
    commands read the working tree, which follows the link.
    """
    link = _link_at(head, CONFIG_PATH)
    found = [f"{CONFIG_PATH} is not a regular file at head: {link}"] if link else []
    if old.metrics is None:
        if new.metrics is None:
            return found
        # After this merges the base tracks every path at head, so they are judged now.
        return [*found, "[metrics] added to .repo-gates.toml; its first baseline needs the label",
                *_installed_tree_paths(gitio.list_files(head), [new.metrics.node_bin], "at head")]
    if new.metrics is None:
        return [*found, "[metrics] removed from .repo-gates.toml"]
    if new.metrics.baseline != old.metrics.baseline:
        found.append(f"metrics baseline moved: {old.metrics.baseline} -> {new.metrics.baseline}")
    if new.metrics.node_bin != old.metrics.node_bin:
        found.append(f"metrics node_bin changed: {old.metrics.node_bin} -> {new.metrics.node_bin}")
    for label, before, after in (("metric", old.metrics.metrics, new.metrics.metrics),
                                 ("ignore list", old.metrics.ignore_lists, new.metrics.ignore_lists)):
        for name in sorted(before):
            if name not in after:
                found.append(f"{label} definition removed: {name}")
                continue
            if _definition(after[name]) != _definition(before[name]):
                found.append(f"{label} definition changed: {name}")
            old_due, new_due = before[name].due, after[name].due
            if old_due is not None and (new_due is None or new_due > old_due):
                found.append(f"{label} {name}: due {old_due} -> {new_due or 'no due date'}")
            old_start, new_start = before[name].pace_start, after[name].pace_start
            if old_start is not None and old_start != new_start:
                change = "removed" if new_start is None else "changed"
                found.append(f"{label} {name}: pace_start {change}")
    for name, il in sorted(new.metrics.ignore_lists.items()):
        was = old.metrics.ignore_lists.get(name)
        if il.removals_tighten and not (was and was.removals_tighten):
            found.append(f"ignore list {name}: removals_tighten turned on")
    for name, il in sorted(old.metrics.ignore_lists.items()):
        now_il = new.metrics.ignore_lists.get(name)
        found += _ignore_file_loosenings(name, il, bool(now_il and now_il.removals_tighten), merge_base, head)
    files = {new.metrics.baseline} | {il.options["file"] for il in new.metrics.ignore_lists.values()}
    for path in sorted(files | {il.options["file"] for il in old.metrics.ignore_lists.values()}):
        link = _link_at(head, path)
        if link:
            found.append(f"{path} is not a regular file at head: {link}")
    # The tools run in each cwd and from node_bin; an installed node_modules is untracked,
    # so its .bin symlinks are not in the tree.
    dirs = {m.node_bin for m in (old.metrics, new.metrics)}
    dirs |= {metric.options["cwd"] for m in (old.metrics, new.metrics) for metric in m.metrics.values()
             if "cwd" in metric.options}
    for path in sorted(dirs):
        link = _link_at(head, path, directory=True)
        if link:
            found.append(f"{path} is not a plain directory at head: {link}")
    # Only paths added or changed since the merge base count, so a fixture the base
    # already tracks passes.
    changed = gitio.text("diff-tree", "-r", "--no-renames", "--diff-filter=AMT", "--name-only", "-z",
                         merge_base, head).split("\0")
    found += _installed_tree_paths(changed, sorted({old.metrics.node_bin, new.metrics.node_bin}),
                                   "added or changed")
    base = _baseline_at(merge_base, old.metrics.baseline)
    for name in sorted(new.metrics.metrics.keys() - old.metrics.metrics.keys()):
        if name in base.get("metrics", {}):
            found.append(f"metric definition added for a baselined key: {name}")
    now = _baseline_at(head, new.metrics.baseline)
    for key, value in base.get("metrics", {}).items():
        after = now.get("metrics", {}).get(key)
        if value is not None and (after is None or worse(old.metrics, key, after, value)):
            found.append(f"metric {key}: {value} -> {after}")
    for name, members in base.get("split_groups", {}).items():
        if now.get("split_groups", {}).get(name) != members:
            found.append(f"split_groups {name}: changed or dropped")
    for section in ("ignore_lists", "split_file_coupling"):
        for name, value in base.get(section, {}).items():
            after = now.get(section, {}).get(name)
            if after is None or after > value:
                found.append(f"{section} {name}: {value} -> {after}")
    return found


def _installed_tree_paths(paths: list[str], bins: list[str], which: str) -> list[str]:
    """One line per directory holding any of paths that is, or is inside, a directory named
    node_modules or .venv, or is under a node_bin. The tools and the Python they run in come
    from installed, untracked trees; a tracked entry there (a symlink or a submodule too)
    would run in their place."""
    counts: dict[str, int] = {}
    for path in paths:
        parts = path.split("/")
        hit = next((i for i, part in enumerate(parts) if part in ("node_modules", ".venv")), None)
        top = "/".join(parts[:hit + 1]) if hit is not None else next(
            (b for b in bins if path.startswith(f"{b}/")), None)
        if top:
            counts[top] = counts.get(top, 0) + 1
    return [f"tracked paths {which} under node_modules, .venv or node_bin: {top} ({n} path{'' if n == 1 else 's'})"
            for top, n in sorted(counts.items())]


def _link_at(rev: str, path: str, directory: bool = False) -> str | None:
    """Name the first part of path that is a symlink or a submodule at rev, or a leaf that
    is not a regular file (a directory when directory is set). A symlinked directory hides
    the path from git while check follows it, so every prefix is read; a path absent at
    rev ends the walk."""
    parts, leaf = path.split("/"), ("040000",) if directory else ("100644", "100755")
    for i in range(1, len(parts) + 1):
        prefix = "/".join(parts[:i])
        mode = gitio.mode(rev, prefix)
        if mode is None:
            return None
        if mode in ("120000", "160000") or (i == len(parts) and mode not in leaf):
            return f"{prefix} has mode {mode}"
    return None


def _definition(definition: Metric | IgnoreList) -> Metric | IgnoreList:
    if isinstance(definition, IgnoreList):
        return replace(definition, due=None, pace_start=None, removals_tighten=False)
    return replace(definition, due=None, pace_start=None)


def _ignore_file_loosenings(name: str, il: IgnoreList, tighten_at_head: bool, merge_base: str,
                            head: str) -> list[str]:
    """Any edit to an ignore list's file is loosening, deletions included. Deleting lines
    from a Python whitelist can turn the text that remains into live names, and a json or
    pattern file holds rules beside its counted entries. A list whose removals_tighten is
    on at the merge base and at head is the repo's statement that removing its entries
    tightens it, so an edit that only removes entries passes."""
    path = il.options["file"]
    before, after = gitio.read_file(merge_base, path), gitio.read_file(head, path)
    if before == after:
        return []
    if after is None:
        return [f"ignore list {name}: {path} removed"]
    if not (il.removals_tighten and tighten_at_head):
        return [f"ignore list {name}: {path} changed; any edit to an ignore list's file needs the label"]
    if before is not None and _only_removes_entries(il, before, after):
        return []
    return [f"ignore list {name}: {path} changed; only removing entries passes without the label"]


def _only_removes_entries(il: IgnoreList, before: bytes, after: bytes) -> bool:
    r"""True when after is before with at least one line removed, each one a counted entry,
    and the count falls by exactly the number of lines removed. Lines end at b"\n" and are
    compared as bytes. A file that holds any other character a reader may take for a line
    break (a bare \r, \v, \f, \x1c-\x1e, \x85, U+2028, U+2029) is refused, because one
    such line can hold an entry and a rule."""
    if BYTE_BREAK.search(before) or BYTE_BREAK.search(after):
        return False
    old, new = _lines(before), _lines(after)
    remaining = iter(old)
    if not all(line in remaining for line in new):
        return False
    removed = list((Counter(old) - Counter(new)).elements())
    try:
        texts, before_text, after_text = [line.decode() for line in removed], before.decode(), after.decode()
    except UnicodeDecodeError:
        return False
    if TEXT_BREAK.search(before_text) or TEXT_BREAK.search(after_text):
        return False
    dropped = count_entries(il.kind, il.options, before_text) - count_entries(il.kind, il.options, after_text)
    if il.kind == "lines":
        entries = all(text.strip() and not text.startswith("#") for text in texts)
    else:
        entries = all(re.search(il.options["pattern"], text, re.MULTILINE) for text in texts)
    return bool(removed) and entries and dropped == len(removed)


def _lines(data: bytes) -> list[bytes]:
    return [line for line in re.split(rb"(?<=\n)", data) if line]


def _baseline_at(rev: str, path: str) -> dict:
    """The baseline committed at rev; a commit without one has an empty baseline."""
    raw = gitio.read_file(rev, path)
    return parse_baseline(raw.decode(), f"{path} at {rev[:12]}") if raw is not None else {}


def run(command: str, config: Config, out: str | None = None, pairs: list[str] | None = None,
        issue_title: str | None = None) -> int:
    if config.metrics is None:
        raise GateError("the [metrics] table is missing from .repo-gates.toml")
    metrics = config.metrics
    out_path = Path(out).absolute() if out else None
    # Every path in the config, and every path git prints, is relative to the root.
    root = Path(gitio.text("rev-parse", "--show-toplevel").strip())
    os.chdir(root)
    path = regular_file(root, metrics.baseline)
    baseline = parse_baseline(path.read_text(), metrics.baseline) if path.exists() else None
    if command == "record":
        if baseline is None:
            raise GateError(f"no baseline at {metrics.baseline}; run `repo-gates metrics measure --out` first")
        refused = record(metrics, baseline, pairs or [])
        if refused:
            print("Not recorded:\n  " + "\n  ".join(refused))
            return 1
        path.write_text(json.dumps(baseline, indent=1) + "\n")
        print(f"Recorded in {metrics.baseline}: {', '.join(pairs or [])}")
        return 0

    if command == "report":
        dated = replace(metrics, metrics={name: metric for name, metric in metrics.metrics.items() if metric.due},
                        ignore_lists={name: il for name, il in metrics.ignore_lists.items() if il.due})
        values, _ = _measure_metrics(root, dated)
        current = {"metrics": values, "ignore_lists": ignore_list_sizes(root, dated, baseline or {})}
        return metrics_report.run(metrics, current, baseline or {}, issue_title)
    current = measure(root, metrics, baseline)
    if command == "measure":
        text = json.dumps(current, indent=1) + "\n"
        if out_path:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(text)
        else:
            print(text, end="")
        return 0
    if baseline is None:
        raise GateError(f"no baseline at {metrics.baseline}; run `repo-gates metrics measure --out "
                        f"{metrics.baseline}` first")
    if command == "tighten":
        path.write_text(json.dumps(tighten(metrics, current, baseline), indent=1) + "\n")
        print(f"Baseline tightened at {current['commit'][:10]}.")
        return 0
    failures = check(metrics, current, baseline)
    for key, value in current["metrics"].items():
        print(f"{key}: {value} (baseline {baseline.get('metrics', {}).get(key)}, target {_target(metrics, key)})")
    for name, value in current["ignore_lists"].items():
        print(f"ignore list {name}: {value}")
    if failures:
        print("\nA metric regressed:\n  " + "\n  ".join(failures))
        return 1
    print("No metric regressed.")
    return 0
