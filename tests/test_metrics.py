"""repo-gates metrics: tool output parsing, measure, check, tighten and record."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from repo_gates import config, metrics
from repo_gates.gitio import GateError
from tests.helpers import RepoCase, git

# Recorded tool output, trimmed to a few entries.
VULTURE_OUT = """\
app/services/export.py:41: unused function 'legacy_export' (60% confidence)
app/models/run.py:12: unused import 'Optional' (90% confidence)

app/api/routes.py:88: unused variable 'request_id' (100% confidence)
"""
# As madge 8.0.0 --json: each file and the files it imports.
MADGE_OUT = """{
  "features/runs/api.ts": ["features/runs/store.ts", "lib/charts/axis.ts"],
  "features/runs/store.ts": ["features/runs/api.ts"],
  "lib/charts/axis.ts": ["lib/charts/scale.ts"],
  "lib/charts/scale.ts": ["lib/charts/ticks.ts"],
  "lib/charts/ticks.ts": ["lib/charts/axis.ts", "lib/charts/ticks.ts"],
  "main.ts": ["features/runs/api.ts"]
}
"""
# As knip 6.41.0 --reporter json without a CODEOWNERS file: one row per file, with every
# issue type knip reports, empty where the file has none. An unused file is a row whose
# own files array names it.
KNIP_TYPES = ("binaries", "catalog", "catalogReferences", "dependencies", "devDependencies", "duplicates",
              "enumMembers", "exports", "files", "namespaceMembers", "optionalPeerDependencies", "types",
              "unlisted", "unresolved")


def knip_row(file: str, **issues: list) -> dict:
    return {"file": file, **{t: [] for t in KNIP_TYPES}, **issues}


KNIP_OUT = json.dumps({"issues": [
    knip_row("src/old.ts", files=[{"name": "src/old.ts"}]),
    knip_row("src/unused.ts", files=[{"name": "src/unused.ts"}]),
    knip_row("package.json", dependencies=[{"name": "left-pad"}]),
    knip_row("src/a.ts", exports=[{"name": "unusedExport", "line": 1, "col": 34, "pos": 33},
                                  {"name": "padLeft", "line": 3, "col": 14, "pos": 102}],
             types=[{"name": "OldShape", "line": 2, "col": 13, "pos": 63}]),
]})
# As knip 5.61.3 --reporter json --include classMembers: unused files in a top-level
# files array, and enum and class members grouped under their enum or class.
KNIP5_OUT = (
    '{"files":["src/orphan.ts","src/stale.ts"],"issues":[{"file":"src/a.ts","dependencies":[],'
    '"devDependencies":[],"optionalPeerDependencies":[],"unlisted":[],"binaries":[],"unresolved":[],'
    '"exports":[{"name":"unusedExport","line":2,"col":14,"pos":33}],"types":[],'
    '"enumMembers":{"Colour":[{"name":"Green","line":3,"col":27,"pos":77},'
    '{"name":"Blue","line":3,"col":34,"pos":84}]},'
    '"classMembers":{"Shape":[{"name":"perimeter","line":6,"col":3,"pos":137},'
    '{"name":"scale","line":7,"col":3,"pos":165}]},"duplicates":[]}]}'
)
JSCPD_REPORT = json.dumps({"statistics": {
    "detectionDate": "2026-10-22T10:00:00.000Z",
    "formats": {"python": {"total": {"lines": 900, "tokens": 7000, "duplicatedTokens": 280}}},
    "total": {"lines": 900, "tokens": 7000, "sources": 12, "clones": 3, "duplicatedLines": 40,
              "duplicatedTokens": 280, "percentage": 4.44, "percentageTokens": 4}}})

LOWER = config.Metric(tool="over_cap", target=0)
HIGHER = config.Metric(tool="recorded", direction="higher")


def metrics_config(**named: config.Metric) -> config.Metrics:
    return config.Metrics(baseline="metrics.json", metrics=named)


class ToolOutput(unittest.TestCase):
    def test_vulture_counts_one_finding_per_line(self):
        self.assertEqual(metrics.vulture_findings(VULTURE_OUT), 3)

    def test_madge_json_is_read_as_an_import_graph(self):
        # api <-> store is one cycle and axis -> scale -> ticks -> axis another: 5 modules,
        # 2 + 3 imports inside them. api -> axis joins no cycle, main is in none and
        # ticks importing itself is not an import between two modules.
        graph = metrics.import_graph("madge", MADGE_OUT)

        self.assertEqual(metrics.cycle_counts(graph), {"cycles": 2, "modules": 5, "edges": 5})

    def test_output_that_is_not_an_import_graph_is_an_error(self):
        # The list of chains madge --circular --json prints.
        with self.assertRaisesRegex(GateError, "not an object of module -> imported modules"):
            metrics.import_graph("madge", '[["a.ts", "b.ts"]]')

    def test_knip_counts_unused_files_and_every_entry_under_each_issue(self):
        # 2 files, 1 dependency, 2 exports, 1 type.
        self.assertEqual(metrics.knip_findings(KNIP_OUT), 6)

    def test_knip_5_counts_its_unused_files_and_each_enum_and_class_member(self):
        # 2 files, 1 export, 2 members of Colour, 2 members of Shape.
        self.assertEqual(metrics.knip_findings(KNIP5_OUT), 7)

    def test_knip_5_counts_a_second_member_under_one_enum(self):
        report = json.loads(KNIP5_OUT)
        report["issues"][0]["enumMembers"] = {"Colour": [{"name": "Green", "line": 3, "col": 27, "pos": 77}]}
        one = metrics.knip_findings(json.dumps(report))
        report["issues"][0]["enumMembers"]["Colour"].append({"name": "Blue", "line": 3, "col": 34, "pos": 84})

        self.assertEqual((one, metrics.knip_findings(json.dumps(report))), (6, 7))

    def test_knip_leaves_the_owners_of_each_row_out(self):
        # As knip 6.41 with a CODEOWNERS file: each row names its owners.
        report = json.loads(KNIP_OUT)
        for row in report["issues"]:
            row["owners"] = [{"name": "@reviewer"}, {"name": "@maintainer"}]

        self.assertEqual(metrics.knip_findings(json.dumps(report)), 6)

    def test_knip_counts_an_issue_type_it_has_not_seen(self):
        report = json.loads(KNIP_OUT)
        report["issues"][0]["futureType"] = [{"name": "react"}]

        self.assertEqual(metrics.knip_findings(json.dumps(report)), 7)

    def test_jscpd_gives_the_duplicated_tokens_and_their_share(self):
        self.assertEqual(metrics.jscpd_totals(JSCPD_REPORT), (280, 4))

    def test_the_grimp_script_prints_the_import_graph_repo_gates_counts(self):
        fake = ("class G:\n"
                "    edges = {'a': {'b', 'c'}, 'b': {'a'}, 'c': set()}\n"
                "    modules = set(edges)\n"
                "    def find_modules_directly_imported_by(self, m): return self.edges[m]\n"
                "def build_graph(package, include_external_packages, cache_dir): return G()\n")
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "grimp.py"), "w") as f:
                f.write(fake)
            out = subprocess.run([sys.executable, "-c", metrics.GRIMP_SCRIPT, "app"], capture_output=True,
                                 text=True, check=True, env={**os.environ, "PYTHONPATH": tmp}).stdout

        # a <-> b is one cycle of 2 modules and 2 imports; a -> c leaves it.
        self.assertEqual(metrics.cycle_counts(metrics.import_graph("grimp", out)),
                         {"cycles": 1, "modules": 2, "edges": 2})

    def test_an_import_graph_with_an_import_that_is_not_a_string_is_an_error(self):
        with self.assertRaisesRegex(GateError, "not an object of module -> imported modules"):
            metrics.import_graph("grimp", '{"a": ["b", 1], "b": []}')


# a <-> b and c -> d -> e -> c; b -> c links them one way, and f imports a from outside.
TWO_CYCLES = {"a": ["b"], "b": ["a", "c"], "c": ["d"], "d": ["e"], "e": ["c"], "f": ["a"]}


class CycleCounts(unittest.TestCase):
    def counts(self, **extra: list[str]) -> dict[str, int]:
        return metrics.cycle_counts({m: TWO_CYCLES.get(m, []) + extra.get(m, []) for m in {*TWO_CYCLES, *extra}})

    def test_two_disjoint_cycles(self):
        # {a, b} with a -> b, b -> a; {c, d, e} with c -> d, d -> e, e -> c.
        self.assertEqual(self.counts(), {"cycles": 2, "modules": 5, "edges": 5})

    def test_an_import_that_merges_two_cycles_lowers_cycles_and_raises_edges(self):
        # e -> a closes a -> b -> c -> d -> e -> a: one component of 5 modules, whose
        # imports are the 5 above plus b -> c and e -> a.
        self.assertEqual(self.counts(e=["a"]), {"cycles": 1, "modules": 5, "edges": 7})

    def test_an_import_inside_a_cycle_raises_only_edges(self):
        self.assertEqual(self.counts(c=["e"]), {"cycles": 2, "modules": 5, "edges": 6})

    def test_a_self_import_is_not_a_cycle(self):
        # f imports itself outside any cycle, and c inside one.
        self.assertEqual(self.counts(f=["f"], c=["c"]), {"cycles": 2, "modules": 5, "edges": 5})

    def test_an_imported_module_the_graph_has_no_key_for_imports_nothing(self):
        # x is imported but not listed: a module with no imports, so in no cycle.
        self.assertEqual(metrics.cycle_counts({"a": ["b"], "b": ["a", "x"]}), {"cycles": 1, "modules": 2, "edges": 2})

    def test_a_cycle_longer_than_the_recursion_limit_is_counted(self):
        # m0 -> m1 -> ... -> m49999 -> m0.
        graph = {f"m{i}": [f"m{(i + 1) % 50_000}"] for i in range(50_000)}

        self.assertEqual(metrics.cycle_counts(graph), {"cycles": 1, "modules": 50_000, "edges": 50_000})


class Semantics(unittest.TestCase):
    def test_check_fails_a_metric_that_moved_away_from_its_target_in_either_direction(self):
        cfg = metrics_config(**{"repo.over_cap_files": LOWER, "frontend.coverage": config.Metric(
            tool="knip", direction="higher")})
        current = {"metrics": {"repo.over_cap_files": 5, "frontend.coverage": 0.70},
                   "split_file_coupling": {}, "ignore_lists": {}}
        baseline = {"metrics": {"repo.over_cap_files": 4, "frontend.coverage": 0.72}}

        self.assertEqual(metrics.check(cfg, current, baseline), [
            "repo.over_cap_files: 5 is worse than the baseline 4 (target 0)",
            "frontend.coverage: 0.7 is worse than the baseline 0.72 (target None)",
        ])

    def test_check_passes_improvements_and_skips_recorded_metrics(self):
        cfg = metrics_config(**{"repo.over_cap_files": LOWER, "backend.mutation_score": HIGHER})
        current = {"metrics": {"repo.over_cap_files": 3}, "split_file_coupling": {}, "ignore_lists": {}}
        baseline = {"metrics": {"repo.over_cap_files": 4, "backend.mutation_score": 0.72}}

        self.assertEqual(metrics.check(cfg, current, baseline), [])

    def test_check_fails_a_dropped_metric_a_grown_ignore_list_and_a_coupled_split(self):
        cfg = metrics_config()
        current = {"metrics": {}, "split_file_coupling": {"store": 0.4}, "ignore_lists": {"knip_ignores": 3}}
        baseline = {"metrics": {"frontend.knip_findings": 10}, "split_file_coupling": {"store": 0.25},
                    "ignore_lists": {"knip_ignores": 2}}

        self.assertEqual(metrics.check(cfg, current, baseline), [
            "frontend.knip_findings: not measured",
            "split group store: co-change coupling 0.4 is above the baseline 0.25",
            "ignore list knip_ignores: 3 entries, baseline 2; an ignore list never grows",
        ])

    def test_tighten_moves_only_toward_the_target(self):
        cfg = metrics_config(**{"a.lower": LOWER, "b.lower": LOWER, "c.higher": config.Metric(
            tool="knip", direction="higher"), "d.higher": config.Metric(tool="knip", direction="higher")})
        current = {"commit": "c" * 40, "metrics": {"a.lower": 3, "b.lower": 9, "c.higher": 0.8, "d.higher": 0.5,
                                                    "e.new": 7},
                   "detail": {"backend.clone_percent": 3.9}, "split_file_coupling": {"store": 0.5},
                   "ignore_lists": {"knip_ignores": 1, "vulture_whitelist": 4}}
        baseline = {"commit": "b" * 40, "measured": "2026-10-20",
                    "metrics": {"a.lower": 4, "b.lower": 8, "c.higher": 0.7, "d.higher": 0.6, "m.score": 0.72},
                    "split_file_coupling": {"store": 0.25}, "ignore_lists": {"knip_ignores": 2}}

        tightened = metrics.tighten(cfg, current, baseline)

        self.assertEqual(tightened, {
            "commit": "c" * 40, "measured": "2026-10-20",
            "metrics": {"a.lower": 3, "b.lower": 8, "c.higher": 0.8, "d.higher": 0.6, "m.score": 0.72, "e.new": 7},
            "detail": {"backend.clone_percent": 3.9},
            "split_file_coupling": {"store": 0.25},
            "ignore_lists": {"knip_ignores": 1, "vulture_whitelist": 4},
        })

    def test_record_accepts_progress_and_refuses_a_worse_value(self):
        cfg = metrics_config(**{"backend.mutation_score": HIGHER, "frontend.mutation_score": HIGHER})
        baseline = {"metrics": {"backend.mutation_score": 0.72, "frontend.mutation_score": 0.59}}

        refused = metrics.record(cfg, baseline, ["backend.mutation_score=0.75", "frontend.mutation_score=0.58"])

        self.assertEqual(refused, ["frontend.mutation_score: 0.58 is worse than the baseline 0.59; "
                                   "a baseline value only moves toward its target"])
        self.assertEqual(baseline["metrics"], {"backend.mutation_score": 0.75, "frontend.mutation_score": 0.59})

    def test_record_of_a_lower_is_better_metric_refuses_a_rise(self):
        cfg = metrics_config(**{"backend.flaky_tests": config.Metric(tool="recorded")})
        baseline = {"metrics": {"backend.flaky_tests": 5}}

        self.assertEqual(metrics.record(cfg, baseline, ["backend.flaky_tests=4"]), [])
        refused = metrics.record(cfg, baseline, ["backend.flaky_tests=6"])

        self.assertEqual(refused, ["backend.flaky_tests: 6.0 is worse than the baseline 4.0; "
                                   "a baseline value only moves toward its target"])
        self.assertEqual(baseline["metrics"], {"backend.flaky_tests": 4.0})

    def test_record_refuses_a_measured_metric_and_a_value_that_is_not_a_number(self):
        cfg = metrics_config(**{"repo.over_cap_files": LOWER, "backend.mutation_score": HIGHER})
        for pair, message in (("repo.over_cap_files=3", "repo.over_cap_files is not a recorded metric; "
                                                         "recorded: backend.mutation_score"),
                              ("backend.mutation_score=nan", "the value must be a finite number"),
                              ("backend.mutation_score=high", "the value must be a finite number")):
            with self.subTest(pair=pair):
                with self.assertRaises(metrics.GateError) as caught:
                    metrics.record(cfg, {"metrics": {}}, [pair])
                self.assertIn(message, str(caught.exception))


CONFIG = """\
[metrics]
baseline = "scripts/metrics-baseline.json"
node_bin = "tools"

[metrics.metric."repo.over_cap_files"]
tool = "over_cap"
target = 0

[metrics.metric."frontend.knip_findings"]
tool = "knip"
target = 0

[metrics.metric."backend.mutation_score"]
tool = "recorded"
direction = "higher"

[metrics.ignore_list.vulture_whitelist]
kind = "lines"
file = "backend/vulture_whitelist.py"

[metrics.ignore_list.knip_ignores]
kind = "json"
file = "knip.json"
keys = ["ignore", "ignoreDependencies"]

[metrics.ignore_list.importlinter_ignores]
kind = "pattern"
file = "backend/.importlinter"
pattern = '^\\s+\\S+\\s*->\\s*\\S+'

[metrics.ignore_list.depcruise_ignores]
kind = "pattern"
file = "missing.cjs"
pattern = "pathNot"
"""

# A stand-in knip: prints the recorded report and exits 1, as knip does when it finds issues.
FAKE_KNIP = f"#!/bin/sh\ncat <<'EOF'\n{KNIP_OUT}\nEOF\nexit 1\n"


class Commands(RepoCase):
    def setUp(self):
        super().setUp()
        self.write(".repo-gates.toml", CONFIG)
        self.write("tools/knip", FAKE_KNIP)
        os.chmod(os.path.join(self.repo, "tools/knip"), stat.S_IRWXU)
        self.write(".gitattributes", "*.csv -size-cap\n")
        self.write_bytes("app/big.py", 20_001)
        self.write_bytes("app/cap.py", 20_000)
        self.write_bytes("data/rows.csv", 30_000)
        self.write("backend/vulture_whitelist.py", "# reviewed\n_.legacy\n\n_.hook\n")
        self.write("knip.json", '{"ignore": ["a.ts"], "ignoreDependencies": ["jscpd", "madge"], "entry": ["x"]}')
        self.write("backend/.importlinter", "[contract]\nignore_imports =\n    app.a -> app.b\n    app.c -> app.d\n")
        self.commit()

    def baseline(self) -> dict:
        with open(os.path.join(self.repo, "scripts/metrics-baseline.json")) as f:
            return json.load(f)

    def test_measure_prints_every_measured_metric_and_ignore_list(self):
        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        measured = json.loads(result.out)
        self.assertEqual(measured["metrics"], {"repo.over_cap_files": 1, "frontend.knip_findings": 6})
        self.assertEqual(measured["ignore_lists"], {"vulture_whitelist": 2, "knip_ignores": 3,
                                                    "importlinter_ignores": 2, "depcruise_ignores": 0})
        self.assertEqual(measured["commit"], git(self.repo, "rev-parse", "HEAD").strip())

    def test_measure_out_then_check_passes_and_a_regression_fails(self):
        self.assertEqual(self.cli("metrics", "measure", "--out", "scripts/metrics-baseline.json").code, 0)
        self.assertEqual(self.cli("metrics", "check").out.splitlines()[-1], "No metric regressed.")

        self.write_bytes("app/second.py", 25_000)
        self.write("knip.json", '{"ignore": ["a.ts", "b.ts"], "ignoreDependencies": ["jscpd", "madge"]}')
        self.commit()
        result = self.cli("metrics", "check")

        self.assertEqual(result.code, 1)
        self.assertIn("repo.over_cap_files: 2 (baseline 1, target 0)", result.out)
        self.assertIn("repo.over_cap_files: 2 is worse than the baseline 1 (target 0)", result.out)
        self.assertIn("ignore list knip_ignores: 4 entries, baseline 3; an ignore list never grows", result.out)

    def test_tighten_writes_the_improvement(self):
        self.cli("metrics", "measure", "--out", "scripts/metrics-baseline.json")
        self.remove("app/big.py")

        result = self.cli("metrics", "tighten")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(self.baseline()["metrics"]["repo.over_cap_files"], 0)

    def test_record_writes_progress_and_leaves_the_baseline_unchanged_on_a_refusal(self):
        self.write("scripts/metrics-baseline.json", '{"metrics": {"backend.mutation_score": 0.72}}\n')

        self.assertEqual(self.cli("metrics", "record", "backend.mutation_score=0.75").code, 0)
        refused = self.cli("metrics", "record", "backend.mutation_score=0.7")

        self.assertEqual(refused.code, 1)
        self.assertEqual(self.baseline()["metrics"], {"backend.mutation_score": 0.75})

    def test_a_missing_ignore_list_the_baseline_counts_is_an_error(self):
        self.write("scripts/metrics-baseline.json", '{"ignore_lists": {"vulture_whitelist": 2, "depcruise_ignores": 0}}')
        self.remove("backend/vulture_whitelist.py")

        result = self.cli("metrics", "check")

        self.assertEqual(result.code, 2)
        self.assertIn("ignore list vulture_whitelist: backend/vulture_whitelist.py is missing, but the baseline "
                      "counts 2 entries", result.err)

    def test_a_symlinked_baseline_or_ignore_list_is_an_error(self):
        # The guard judges what git stores at the path; a link would point check elsewhere.
        self.write("real/metrics-baseline.json", '{"metrics": {"repo.over_cap_files": 999}}\n')
        self.write("real/vulture_whitelist.py", "_.legacy\n")
        self.write("scripts/metrics-baseline.json", "{}\n")
        for link, target, named in (("backend/vulture_whitelist.py", "../real/vulture_whitelist.py",
                                     "backend/vulture_whitelist.py: backend/vulture_whitelist.py is a symlink"),
                                    ("scripts/metrics-baseline.json", "../real/metrics-baseline.json",
                                     "scripts/metrics-baseline.json: scripts/metrics-baseline.json is a symlink"),
                                    ("scripts", "real", "scripts/metrics-baseline.json: scripts is a symlink")):
            with self.subTest(link=link):
                path = os.path.join(self.repo, link)
                if os.path.isdir(path):
                    os.rmdir(path)
                else:
                    os.remove(path)
                os.symlink(target, path)
                try:
                    result = self.cli("metrics", "check")
                finally:
                    os.remove(path)

                self.assertEqual(result.code, 2)
                self.assertIn(named, result.err)

    def test_a_directory_at_the_baseline_or_an_ignore_list_path_is_an_error(self):
        for path in ("scripts/metrics-baseline.json", "knip.json"):
            with self.subTest(path=path):
                saved = os.path.join(self.repo, "saved")
                if os.path.exists(os.path.join(self.repo, path)):
                    os.rename(os.path.join(self.repo, path), saved)
                os.makedirs(os.path.join(self.repo, path, "inner"))
                try:
                    result = self.cli("metrics", "check")
                finally:
                    os.rmdir(os.path.join(self.repo, path, "inner"))
                    os.rmdir(os.path.join(self.repo, path))
                    if os.path.exists(saved):
                        os.rename(saved, os.path.join(self.repo, path))

                self.assertEqual(result.code, 2)
                self.assertIn(f"{path} is not a regular file", result.err)

    def test_a_symlinked_config_is_an_error(self):
        # The guard reads the blob git stores at .repo-gates.toml, the link's target name.
        self.write("real.toml", CONFIG)
        self.remove(".repo-gates.toml")
        os.symlink("real.toml", os.path.join(self.repo, ".repo-gates.toml"))

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn(".repo-gates.toml: .repo-gates.toml is a symlink", result.err)

    def test_a_json_ignore_list_that_does_not_parse_is_an_error(self):
        self.write("knip.json", '{"ignore": ["a.ts",')

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("knip.json is not JSON", result.err)

    def test_check_without_a_baseline_says_how_to_make_one(self):
        result = self.cli("metrics", "check")

        self.assertEqual(result.code, 2)
        self.assertIn("no baseline at scripts/metrics-baseline.json; run `repo-gates metrics measure --out "
                      "scripts/metrics-baseline.json` first", result.err)

    def test_a_failing_tool_is_an_error_with_its_message(self):
        self.write("tools/knip", "#!/bin/sh\necho 'knip: config error' >&2\nexit 2\n")

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        # knip printed nothing on stdout, so there is no stdout section.
        self.assertEqual(result.err, f"repo-gates: knip failed (2) in {os.path.realpath(self.repo)}:\n"
                                     "stderr:\nknip: config error\n")

    def test_knip_output_that_is_not_utf8_or_not_json_is_an_error(self):
        for script, message in (
                ("""printf '{"issues":[{"enumMembers":{"\\377":[],"\\376":[]}}]}'\nexit 1\n""",
                 "could not read the output of knip: it is not UTF-8"),
                ("echo 'Unable to find a config'\nexit 1\n",
                 "could not read the output of knip: Expecting value: line 1 column 1")):
            with self.subTest(script=script):
                self.write("tools/knip", f"#!/bin/sh\n{script}")

                result = self.cli("metrics", "measure")

                self.assertEqual(result.code, 2)
                self.assertIn(message, result.err)

    def test_a_jscpd_run_without_a_report_is_an_error(self):
        self.write(".repo-gates.toml", CONFIG + '[metrics.metric."web.clone_tokens"]\ntool = "jscpd"\n'
                                                'paths = ["src"]\nformat = "typescript"\n')
        self.write("tools/jscpd", "#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(self.repo, "tools/jscpd"), stat.S_IRWXU)

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("could not read the output of jscpd", result.err)

    def test_a_metric_cwd_absent_at_head_is_named(self):
        # tools/knip is installed; subprocess raises the same FileNotFoundError for a
        # missing cwd as for a missing program.
        self.write(".repo-gates.toml", CONFIG.replace('tool = "knip"', 'tool = "knip"\ncwd = "web"'))

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("knip: its cwd web is not a directory", result.err)

    def test_a_clone_in_a_file_over_a_thousand_lines_or_over_100_kb_is_counted(self):
        # jscpd 4.0.5 skips a file over --max-lines (default 1000) or --max-size (default
        # 100kb) without a word; with its defaults, the real jscpd counted 0 tokens for the
        # clone below and 299 with high limits. The stand-in applies the same rule and
        # reports 299 tokens per counted file that holds the clone.
        self.write(".repo-gates.toml", CONFIG + '[metrics.metric."web.clone_tokens"]\ntool = "jscpd"\n'
                                                'paths = ["src"]\nformat = "typescript"\n')
        self.write("tools/jscpd", f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
opt = lambda name, default: args[args.index(name) + 1] if name in args else default
units = {{"kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3}}
size = opt("--max-size", "100kb")
max_bytes = int(size[:-2]) * units[size[-2:]]
tokens = 0
for name in os.listdir("src"):
    text = open(os.path.join("src", name)).read()
    if len(text.splitlines()) <= int(opt("--max-lines", "1000")) and len(text) <= max_bytes and "CLONE" in text:
        tokens += 299
with open(os.path.join(opt("--output", "."), "jscpd-report.json"), "w") as f:
    json.dump({{"statistics": {{"total": {{"duplicatedTokens": tokens, "percentageTokens": 1}}}}}}, f)
""")
        os.chmod(os.path.join(self.repo, "tools/jscpd"), stat.S_IRWXU)
        self.write("src/long.ts", "".join(f"export const v{i} = {i};\n" for i in range(1100)) + "// CLONE\n")
        # 500 lines, 131,996 bytes.
        self.write("src/wide.ts", "".join(f"export const w{i:03d} = '{'x' * 240}';\n" for i in range(499))
                   + "// CLONE" + " " * 251 + "\n")

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"]["web.clone_tokens"], 598)

    def test_an_ignore_list_with_a_bad_kind_pattern_or_removals_tighten_is_a_config_error(self):
        for table, message in (('kind = "pattern"\nfile = "f"\npattern = "(app"\n',
                                "pattern is not a valid regular expression"),
                               ('kind = ["lines"]\nfile = "f"\n', "kind must be one of lines, json, pattern"),
                               ('kind = "lines"\nfile = "f"\nremovals_tighten = "yes"\n',
                                "removals_tighten must be true or false"),
                               ('kind = "json"\nfile = "f"\nkeys = ["ignore"]\nremovals_tighten = true\n',
                                "removals_tighten applies to lines and pattern lists")):
            with self.subTest(table=table):
                self.write(".repo-gates.toml", f'[metrics]\nbaseline = "b.json"\n[metrics.ignore_list.x]\n{table}')

                result = self.cli("metrics", "measure")

                self.assertEqual(result.code, 2)
                self.assertIn(message, result.err)

    def test_a_path_that_is_not_canonical_is_a_config_error(self):
        # git ls-tree lists a directory's children for "scripts/" and every root entry for
        # ".", so the guard would judge such a path by an unrelated entry.
        for table, message in (
                ('baseline = "./b.json"\n', 'baseline must be a relative path'),
                ('baseline = "/tmp/b.json"\n', 'baseline must be a relative path'),
                ('baseline = "scripts/../b.json"\n', 'baseline must be a relative path'),
                ('baseline = "b.json"\nnode_bin = "web/node_modules/.bin/"\n', 'node_bin must be a relative path'),
                ('baseline = "b.json"\nnode_bin = "."\n', 'node_bin must be a relative path'),
                ('baseline = "b.json"\n[metrics.metric."x"]\ntool = "knip"\ncwd = "scripts/"\n',
                 'cwd must be a relative path'),
                ('baseline = "b.json"\n[metrics.metric."x"]\ntool = "knip"\ncwd = "."\n',
                 'cwd must be a relative path'),
                ('baseline = "b.json"\n[metrics.ignore_list.x]\nkind = "lines"\nfile = "scripts//x.py"\n',
                 'file must be a relative path')):
            with self.subTest(table=table):
                self.write(".repo-gates.toml", f'[metrics]\n{table}')

                result = self.cli("metrics", "measure")

                self.assertEqual(result.code, 2)
                self.assertIn(message, result.err)

    def test_a_metric_with_an_unknown_tool_or_key_is_a_config_error(self):
        for table, message in (('tool = "pylint"\n', "tool must be one of grimp, vulture"),
                               ('tool = "grimp"\npackage = "app"\ncount = "chains"\n',
                                "count must be cycles, modules or edges"),
                               ('tool = "madge"\nroot = "src"\ncount = "chains"\n',
                                "count must be cycles, modules or edges"),
                               ('tool = "grimp"\npackage = "app"\n', "missing key count"),
                               ('tool = "grimp"\npackage = "app.core"\ncount = "cycles"\n',
                                "package must be a top-level package name"),
                               ('tool = "knip"\npaths = ["src"]\n', "unknown key paths"),
                               ('tool = "knip"\ndirection = "up"\n', "direction must be lower or higher"),
                               ('tool = ["knip"]\n', "tool must be one of grimp, vulture"),
                               ('tool = { name = "knip" }\n', "tool must be one of grimp, vulture"),
                               ('tool = "pattern"\npaths = ["src"]\n', "missing key pattern"),
                               ('tool = "pattern"\npattern = "x"\npaths = ["src"]\ncount = "lines"\n',
                                "count must be matches or files"),
                               ('tool = "pattern"\npattern = "(fog"\npaths = ["src"]\n',
                                "pattern is not a valid regular expression: missing ), unterminated subpattern"),
                               ('tool = "pattern"\npattern = "[[:digit:]]"\npaths = ["src"]\n',
                                "pattern uses a POSIX bracket class; use Python re syntax")):
            with self.subTest(table=table):
                self.write(".repo-gates.toml", f'[metrics]\nbaseline = "b.json"\n[metrics.metric."x"]\n{table}')

                result = self.cli("metrics", "measure")

                self.assertEqual(result.code, 2)
                self.assertIn(message, result.err)


# Recorded from vulture 2.14 on a package with one misplaced type comment: it reports the
# file on stderr, skips it and exits 3 for the findings left, so the count fell from 5 to 2.
FAKE_VULTURE = r'''import sys
print("app/a.py:1: unused import 'app' (90% confidence)")
print("app/a.py:2: unused function 'dead_a' (60% confidence)")
print('app/b.py:6: invalid syntax at "print(\"hi\")  # type: int"', file=sys.stderr)
sys.exit(3)
'''


class VultureSkips(RepoCase):
    def test_a_file_vulture_cannot_parse_is_an_error(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                                       '[metrics.metric."dead"]\ntool = "vulture"\npaths = ["app"]\n')
        self.commit()
        with tempfile.TemporaryDirectory() as site:
            os.makedirs(os.path.join(site, "vulture"))
            with open(os.path.join(site, "vulture", "__main__.py"), "w") as f:
                f.write(FAKE_VULTURE)
            with mock.patch.object(metrics, "PYTHON", (sys.executable,)), \
                    mock.patch.dict(os.environ, {"PYTHONPATH": site}):
                result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("vulture wrote to stderr", result.err)
        self.assertIn('app/b.py:6: invalid syntax at "print("hi")  # type: int"', result.err)


# Parses its arguments as vulture 2.16 does (argparse, paths with nargs="*"), so a path after
# an option is an error, and treats each name in a whitelist path as used.
WHITELIST_VULTURE = r'''import argparse, sys
parser = argparse.ArgumentParser(prog="vulture")
parser.add_argument("paths", nargs="*")
parser.add_argument("--min-confidence", type=int)
parser.add_argument("--ignore-decorators")
args = parser.parse_args()
used = {line.strip().lstrip("_.") for path in args.paths if path.endswith("whitelist.py")
        for line in open(path) if line.strip() and not line.startswith("#")}
dead = [name for name in ("dead_a", "dead_b") if name not in used]
for name in dead:
    print(f"app/a.py:1: unused function '{name}' (60% confidence)")
sys.exit(3 if dead else 0)
'''


class VultureWhitelist(RepoCase):
    def test_names_in_the_whitelist_are_not_counted_when_decorators_are_ignored_too(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                                       '[metrics.metric."dead"]\ntool = "vulture"\npaths = ["app"]\n'
                                       'whitelist = "vulture_whitelist.py"\nignore_decorators = ["@app.get"]\n')
        self.write("app/a.py", "def dead_a(): pass\ndef dead_b(): pass\n")
        self.write("vulture_whitelist.py", "# read by the framework\n_.dead_b\n")
        self.commit()
        with tempfile.TemporaryDirectory() as site:
            os.makedirs(os.path.join(site, "vulture"))
            with open(os.path.join(site, "vulture", "__main__.py"), "w") as f:
                f.write(WHITELIST_VULTURE)
            with mock.patch.object(metrics, "PYTHON", (sys.executable,)), \
                    mock.patch.dict(os.environ, {"PYTHONPATH": site}):
                result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"], {"dead": 1})


# Parses each file as vulture 2.14 does, reports a SyntaxError on stderr and skips the
# file, and prints one finding per file it read.
PARSING_VULTURE = r'''import ast, os, sys
found = 0
for top in sys.argv[1:sys.argv.index("--min-confidence")]:
    for name in sorted(os.listdir(top)):
        path = os.path.join(top, name)
        with open(path) as f:
            source = f.read()
        try:
            ast.parse(source, path, type_comments=True)
        except SyntaxError as exc:
            print(f"{path}:{exc.lineno}: {exc.msg}", file=sys.stderr)
            continue
        print(f"{path}:1: unused import 'os' (90% confidence)")
        found += 1
sys.exit(3 if found else 0)
'''


class VultureWarnings(RepoCase):
    def setUp(self):
        super().setUp()
        self._site = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self._site.name, "vulture"))
        with open(os.path.join(self._site.name, "vulture", "__main__.py"), "w") as f:
            f.write(PARSING_VULTURE)
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                                       '[metrics.metric."dead"]\ntool = "vulture"\npaths = ["app"]\n')
        self.write("app/a.py", "import os\n")
        self.write("app/b.py", 'import re\nDIGITS = re.compile("\\d+")\n')

    def tearDown(self):
        self._site.cleanup()
        super().tearDown()

    def measure(self, warnings: str = ""):
        with mock.patch.object(metrics, "PYTHON", (sys.executable,)), \
                mock.patch.dict(os.environ, {"PYTHONPATH": self._site.name, "PYTHONWARNINGS": warnings}):
            return self.cli("metrics", "measure")

    def test_a_file_with_an_invalid_escape_is_counted(self):
        # Python writes a SyntaxWarning for "\d" to stderr and still parses the file;
        # PYTHONWARNINGS=error, as a CI job might set, makes the warning a SyntaxError.
        self.commit()
        for warnings in ("", "error"):
            with self.subTest(PYTHONWARNINGS=warnings):
                result = self.measure(warnings)

                self.assertEqual(result.code, 0, result.err)
                self.assertEqual(json.loads(result.out)["metrics"], {"dead": 2})

    def test_a_type_comment_vulture_cannot_parse_still_fails_the_run(self):
        self.write("app/c.py", 'print("hi")  # type: int\n')
        self.commit()

        result = self.measure()

        self.assertEqual(result.code, 2)
        self.assertIn("vulture wrote to stderr", result.err)
        self.assertIn("app/c.py:1:", result.err)


# Reports every top-level function except one whose decorator, on the line above, is
# named in --ignore-decorators, as vulture 2.14 does for a decorator named exactly.
DECORATOR_VULTURE = r"""import os, sys
args = sys.argv[1:]
ignored = args[args.index("--ignore-decorators") + 1].split(",") if "--ignore-decorators" in args else []
found = 0
for top in args[:args.index("--min-confidence")]:
    for name in sorted(os.listdir(top)):
        with open(os.path.join(top, name)) as f:
            lines = f.read().splitlines()
        for i, line in enumerate(lines):
            if line.startswith("def ") and not (i and lines[i - 1].split("(")[0] in ignored):
                print(f"{top}/{name}:{i + 1}: unused function (60% confidence)")
                found += 1
sys.exit(3 if found else 0)
"""


class VultureDecorators(RepoCase):
    def test_a_function_under_an_ignored_decorator_is_not_a_finding(self):
        self.write("app/cli.py", "@cli.command()\ndef seed():\n    pass\n\n\n@cli.group()\ndef db():\n    pass\n\n\n"
                                 "def helper():\n    pass\n")
        with tempfile.TemporaryDirectory() as site:
            os.makedirs(os.path.join(site, "vulture"))
            with open(os.path.join(site, "vulture", "__main__.py"), "w") as f:
                f.write(DECORATOR_VULTURE)
            for option, count in (("", 3), ('ignore_decorators = ["@cli.command"]\n', 2),
                                  ('ignore_decorators = ["@cli.command", "@cli.group"]\n', 1)):
                with self.subTest(option=option):
                    self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n[metrics.metric."dead"]\n'
                                                   f'tool = "vulture"\npaths = ["app"]\n{option}')
                    self.commit()
                    with mock.patch.object(metrics, "PYTHON", (sys.executable,)), \
                            mock.patch.dict(os.environ, {"PYTHONPATH": site}):
                        result = self.cli("metrics", "measure")

                    self.assertEqual(result.code, 0, result.err)
                    self.assertEqual(json.loads(result.out)["metrics"], {"dead": count})

    def test_ignore_decorators_given_as_one_string_is_a_config_error(self):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n[metrics.metric."dead"]\n'
                                       'tool = "vulture"\npaths = ["app"]\nignore_decorators = "@cli.command"\n')

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("ignore_decorators must be a list of strings", result.err)


# Reports, in vulture 2.14's words, every indented def as an unused method and every
# indented name followed by ":" or "=" as an unused variable.
FIELD_VULTURE = r"""import os, re, sys
found = 0
for top in sys.argv[1:sys.argv.index("--min-confidence")]:
    for name in sorted(os.listdir(top)):
        path = os.path.join(top, name)
        with open(path) as f:
            lines = f.read().splitlines()
        for i, line in enumerate(lines, 1):
            method, variable = re.match(r"\s+def (\w+)", line), re.match(r"\s+(\w+) *[:=]", line)
            if method or variable:
                kind = "method" if method else "variable"
                print(f"{path}:{i}: unused {kind} '{(method or variable)[1]}' (60% confidence)")
                found += 1
sys.exit(3 if found else 0)
"""


class VultureFieldBases(RepoCase):
    def setUp(self):
        super().setUp()
        self._site = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self._site.name, "vulture"))
        with open(os.path.join(self._site.name, "vulture", "__main__.py"), "w") as f:
            f.write(FIELD_VULTURE)

    def tearDown(self):
        self._site.cleanup()
        super().tearDown()

    def measure(self, option: str):
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n[metrics.metric."dead"]\n'
                                       f'tool = "vulture"\npaths = ["app"]\n{option}')
        self.commit()
        with mock.patch.object(metrics, "PYTHON", (sys.executable,)), \
                mock.patch.dict(os.environ, {"PYTHONPATH": self._site.name}):
            return self.cli("metrics", "measure")

    def test_a_field_of_a_class_under_a_named_base_is_not_a_finding(self):
        self.write("app/base.py", "from pydantic import BaseModel\n\n\n"
                                  "class Page(BaseModel):\n    total: int\n\n\n"
                                  'class Closed(BaseModel):\n    model_config = {"extra": "forbid"}\n')
        self.write("app/runs.py", "from typing import ClassVar\n\nimport pydantic\n\nfrom app.base import Closed, Page\n\n\n"
                                  "class RunRead(Closed):\n    name: str\n    kinds: ClassVar[tuple[str, ...]] = ()\n\n"
                                  "    def label(self):\n        return self.name\n\n\n"
                                  "class RunPage(Page[RunRead]):\n    items: list[RunRead]\n\n\n"
                                  "class RunDetail(RunRead):\n    note: str\n\n\n"
                                  "class Legacy(pydantic.BaseModel):\n    code: int\n\n\n"
                                  "class Plain:\n    name: str\n")
        # Nine findings. The model_config assignment, the ClassVar, the method and the
        # name of Plain stay; "BaseModel" does not match a base written pydantic.BaseModel.
        for option, count in (("", 9),
                              ('ignore_field_bases = ["Closed"]\n', 7),
                              ('ignore_field_bases = ["BaseModel"]\n', 5),
                              ('ignore_field_bases = ["BaseModel", "pydantic.BaseModel"]\n', 4)):
            with self.subTest(option=option):
                result = self.measure(option)

                self.assertEqual(result.code, 0, result.err)
                self.assertEqual(json.loads(result.out)["metrics"], {"dead": count})

    def test_ignore_field_bases_given_as_one_string_is_a_config_error(self):
        result = self.measure('ignore_field_bases = "BaseModel"\n')

        self.assertEqual(result.code, 2)
        self.assertIn("ignore_field_bases must be a list of strings", result.err)


# As precinct 12.3.2: a .js file it cannot parse is logged under NODE_DEBUG=precinct and
# yields no imports; the detective of a .ts or .tsx file throws instead.
FAKE_PRECINCT = r"""const fs = require("fs"), debug = require("util").debuglog("precinct");
function imports(src) {
  if (src.includes("(;")) throw new Error("Expression expected.");
  return [...src.matchAll(/from '\.\/(\w+)'/g)].map((m) => m[1]);
}
function precinct(src) {
  try { return imports(src); } catch (error) { debug("could not parse content: %s", error.message); return []; }
}
precinct.paperwork = (file) => (file.endsWith(".js") ? precinct : imports)(fs.readFileSync(file, "utf8"));
module.exports = precinct;
"""
# As dependency-tree 11.5.0, which madge loads at startup and which loads precinct.
FAKE_DEPENDENCY_TREE = 'const precinct = require("precinct");\nmodule.exports = (file) => precinct.paperwork(file);\n'
# As madge 8.0.0 --json through dependency-tree, which catches the throw: a file whose
# imports cannot be read has none, so a cycle through it disappears. It reads the files in
# root with one of the --extensions, and fails under --circular, whose chains repo-gates
# does not read. Each run appends a line to madge.log beside it.
FAKE_MADGE = r"""#!/usr/bin/env node
const fs = require("fs"), path = require("path"), tree = require("dependency-tree");
const args = process.argv.slice(2);
fs.appendFileSync(path.join(__dirname, "madge.log"), args.join(" ") + "\n");
const extensions = args[args.indexOf("--extensions") + 1].split(",");
const root = args[args.length - 1], deps = {};
for (const name of fs.readdirSync(root).sort().filter((n) => extensions.includes(path.extname(n).slice(1)))) {
  try { deps[name.split(".")[0]] = tree(path.join(root, name)); } catch { deps[name.split(".")[0]] = []; }
}
if (args.includes("--circular")) {
  console.log("--circular prints chains, not the import graph");
  process.exit(1);
}
console.log(JSON.stringify(deps));
"""


class MadgeParseFailures(RepoCase):
    def setUp(self):
        super().setUp()
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\nnode_bin = "tools"\n'
                                       '[metrics.metric."cycles"]\ntool = "madge"\nroot = "src"\ncount = "cycles"\n')
        self.write("tools/node_modules/precinct/index.js", FAKE_PRECINCT)
        self.write("tools/node_modules/dependency-tree/index.js", FAKE_DEPENDENCY_TREE)
        self.write("tools/madge", FAKE_MADGE)
        os.chmod(os.path.join(self.repo, "tools/madge"), stat.S_IRWXU)

    def cycle(self, b: str) -> None:
        self.write("src/a.ts", "import { b } from './b';\nexport const a = () => b;\n")
        self.write("src/b.ts", f"import {{ a }} from './a';\n{b}\n")
        self.commit()

    def test_a_cycle_through_files_madge_parses_is_counted(self):
        self.write("src/a.ts", "import { b } from './b';\nexport const a = () => b;\n")
        self.write("src/b.ts", "import { a } from './a';\nexport const b = () => a;\n")
        self.commit()

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"]["cycles"], 1)

    def test_each_count_comes_from_one_madge_run_over_the_import_graph(self):
        # a <-> b and b <-> c: one component of 3 modules with 4 imports inside it; d
        # imports a from outside.
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\nnode_bin = "tools"\n' + "".join(
            f'[metrics.metric."{count}"]\ntool = "madge"\nroot = "src"\ncount = "{count}"\n'
            for count in ("cycles", "modules", "edges")))
        self.write("src/a.ts", "import { b } from './b';\n")
        self.write("src/b.ts", "import { a } from './a';\nimport { c } from './c';\n")
        self.write("src/c.ts", "import { b } from './b';\n")
        self.write("src/d.ts", "import { a } from './a';\n")
        self.commit()

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"], {"cycles": 1, "modules": 3, "edges": 4})
        with open(os.path.join(self.repo, "tools/madge.log")) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_madge_metrics_that_differ_only_in_root_or_extensions_each_measure_their_own_graph(self):
        # src: a <-> b, 2 imports in the cycle; lib: a <-> b <-> c, 4 imports in the cycle;
        # c.js <-> d.js is a second cycle in src that only "ts,js" reads.
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\nnode_bin = "tools"\n' + "".join(
            f'[metrics.metric."{name}"]\ntool = "madge"\nroot = "{root}"\nextensions = "{ext}"\ncount = "{count}"\n'
            for name, root, ext, count in (("src.edges", "src", "ts", "edges"), ("lib.edges", "lib", "ts", "edges"),
                                           ("ts.cycles", "src", "ts", "cycles"),
                                           ("ts_js.cycles", "src", "ts,js", "cycles"))))
        for root in ("src", "lib"):
            self.write(f"{root}/a.ts", "import { b } from './b';\n")
        self.write("src/b.ts", "import { a } from './a';\n")
        self.write("lib/b.ts", "import { a } from './a';\nimport { c } from './c';\n")
        self.write("lib/c.ts", "import { b } from './b';\n")
        self.write("src/c.js", "import { d } from './d';\n")
        self.write("src/d.js", "import { c } from './c';\n")
        self.commit()

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"],
                         {"src.edges": 2, "lib.edges": 4, "ts.cycles": 1, "ts_js.cycles": 2})

    def test_a_madge_crash_fails_the_run_with_its_message(self):
        # As madge 8.0.0 without --circular: exit 1 means it crashed, and it prints the
        # stack to stdout.
        self.write("tools/madge", "#!/usr/bin/env node\n"
                                  'require("dependency-tree");\n'
                                  "console.log(\"\\n✖ Error: ENOENT: no such file or directory, stat 'src'\\n\");\n"
                                  "process.exit(1);\n")
        self.commit()

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("madge failed (1)", result.err)
        self.assertIn("stderr:\n\nrepo-gates: precinct hooked\n"
                      "stdout:\n\n✖ Error: ENOENT: no such file or directory, stat 'src'\n", result.err)

    def test_a_madge_metric_without_count_counts_the_cycles(self):
        # a <-> b and b <-> c are two chains and one component.
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\nnode_bin = "tools"\n'
                                       '[metrics.metric."cycles"]\ntool = "madge"\nroot = "src"\n')
        self.write("src/a.ts", "import { b } from './b';\n")
        self.write("src/b.ts", "import { a } from './a';\nimport { c } from './c';\n")
        self.write("src/c.ts", "import { b } from './b';\n")
        self.commit()

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"], {"cycles": 1})

    def test_a_graph_madge_prints_before_it_exits_is_read_whole(self):
        # As madge 8.0.0: console.log, then process.exit at once. On macOS a write to a
        # pipe is asynchronous, so the pipe kept the first 64 KB of 160 KB.
        self.write("tools/madge", "#!/usr/bin/env node\n"
                                  'require("dependency-tree");\n'
                                  'const deps = {"a.ts": ["b.ts"], "b.ts": ["a.ts"]};\n'
                                  'for (let i = 0; i < 2000; i++) deps[`leaf/${"x".repeat(70)}${i}.ts`] = ["a.ts"];\n'
                                  "console.log(JSON.stringify(deps));\n"
                                  "process.exit(0);\n")
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\nnode_bin = "tools"\n' + "".join(
            f'[metrics.metric."{count}"]\ntool = "madge"\nroot = "src"\ncount = "{count}"\n'
            for count in ("cycles", "modules", "edges")))
        self.write("src/a.ts", "")
        self.commit()

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"], {"cycles": 1, "modules": 2, "edges": 2})

    def test_a_cycle_through_a_file_madge_cannot_parse_fails_the_run(self):
        for ext, message in (("ts", "src/b.ts: Expression expected."),
                             ("js", "could not parse content: Expression expected.")):
            with self.subTest(ext=ext):
                self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\nnode_bin = "tools"\n'
                                               f'[metrics.metric."cycles"]\ntool = "madge"\nroot = "src"\n'
                                               f'extensions = "{ext}"\n')
                self.write(f"src/a.{ext}", "import { b } from './b';\nexport const a = () => b;\n")
                self.write(f"src/b.{ext}", "import { a } from './a';\nexport const b = (;\n")
                self.commit()

                result = self.cli("metrics", "measure")
                self.remove(f"src/a.{ext}")
                self.remove(f"src/b.{ext}")

                self.assertEqual(result.code, 2)
                self.assertIn("madge could not parse 1 file", result.err)
                self.assertIn(message, result.err)

    def test_a_temporary_directory_with_a_quote_and_a_backslash_in_its_name_works(self):
        self.cycle("export const b = () => a;")
        tmp = os.path.join(self.repo, 'tmp "quoted\\')
        os.mkdir(tmp)

        with mock.patch.object(tempfile, "tempdir", tmp):
            result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"]["cycles"], 1)

    def test_a_preload_that_loads_precinct_first_still_reports_a_file_madge_cannot_parse(self):
        # An inherited NODE_OPTIONS preload of dependency-tree loads precinct; madge's
        # require of dependency-tree then comes from the cache, so the hook must be first.
        self.cycle("export const b = (;")
        preload = os.path.join(self.repo, "tools/node_modules/dependency-tree/index.js")

        with mock.patch.dict(os.environ, {"NODE_OPTIONS": f"--require {preload}"}):
            result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("madge could not parse 1 file", result.err)
        self.assertIn("src/b.ts: Expression expected.", result.err)

    def test_a_precinct_the_hook_cannot_wrap_fails_the_run(self):
        self.write("tools/node_modules/dependency-tree/index.js",
                   FAKE_DEPENDENCY_TREE.replace('require("precinct")', 'require("../precinct/index.js")'))
        self.cycle("export const b = () => a;")

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("madge loaded its parser where repo-gates' hook could not wrap it", result.err)

    def test_a_preload_that_leaves_stderr_mid_line_does_not_hide_the_hook(self):
        self.write("tools/bootstrap.js", 'process.stderr.write("bootstrap: ");\n')
        self.cycle("export const b = () => a;")
        preload = os.path.join(self.repo, "tools/bootstrap.js")

        with mock.patch.dict(os.environ, {"NODE_OPTIONS": f"--require {preload}"}):
            result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"]["cycles"], 1)

    def test_a_precinct_whose_paperwork_cannot_be_replaced_fails_the_run(self):
        # As esbuild's CommonJS output: an export is a getter with no setter.
        self.write("tools/node_modules/precinct/index.js", FAKE_PRECINCT.replace(
            "module.exports = precinct;",
            'const paperwork = precinct.paperwork;\ndelete precinct.paperwork;\n'
            'Object.defineProperty(precinct, "paperwork", { get: () => paperwork, enumerable: true });\n'
            "module.exports = precinct;"))
        self.cycle("export const b = (;")

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("madge loaded its parser where repo-gates' hook could not wrap it", result.err)


class ShadowedTools(RepoCase):
    """A module in the measured repository must not stand in for an installed tool."""

    def setUp(self):
        super().setUp()
        self._site = tempfile.TemporaryDirectory()
        site = self._site.name
        # The installed tools: vulture reports two findings; grimp imports the package it
        # measures, as the real one does, and reports one cycle.
        os.makedirs(os.path.join(site, "vulture"))
        with open(os.path.join(site, "vulture", "__main__.py"), "w") as f:
            f.write("print('app/a.py:1: unused function f (60% confidence)')\n"
                    "print('app/b.py:2: unused import os (90% confidence)')\n")
        # Like grimp 3.17, it locates the package with find_spec and reads a graph from
        # .grimp_cache in the cwd unless cache_dir is None; it also imports a helper lazily.
        with open(os.path.join(site, "grimp.py"), "w") as f:
            f.write("import importlib.util, os\n"
                    "class G:\n    modules = {'app.a', 'app.b'}\n"
                    "    def find_modules_directly_imported_by(self, m): return {'app.b': {'app.a'}, 'app.a': {'app.b'}}[m]\n"
                    "class Empty:\n    modules = set()\n"
                    "def build_graph(package, include_external_packages, cache_dir='default'):\n"
                    "    assert importlib.util.find_spec(package)\n"
                    "    if cache_dir is not None and os.path.exists('.grimp_cache'): return Empty()\n"
                    "    import grimp_scan\n    return grimp_scan.scan(G())\n")
        with open(os.path.join(site, "grimp_scan.py"), "w") as f:
            f.write("def scan(graph): return graph\n")
        # The pull request's stand-ins, at the repository root, report nothing.
        self.write("vulture.py", "")
        self.write("grimp.py", "class G:\n    modules = set()\n"
                               "def build_graph(package, include_external_packages, cache_dir): return G()\n")
        self.write("grimp_scan.py", "class Empty:\n    modules = set()\ndef scan(graph): return Empty()\n")
        self.write(".grimp_cache", "planted\n")
        self.write("app/__init__.py", "")
        self.write(".repo-gates.toml", '[metrics]\nbaseline = "b.json"\n'
                                       '[metrics.metric."dead"]\ntool = "vulture"\npaths = ["app"]\n'
                                       '[metrics.metric."cycles"]\ntool = "grimp"\npackage = "app"\ncount = "cycles"\n')
        self.commit()

    def tearDown(self):
        self._site.cleanup()
        super().tearDown()

    def test_vulture_and_grimp_run_the_installed_modules(self):
        with mock.patch.object(metrics, "PYTHON", (sys.executable,)), \
                mock.patch.dict(os.environ, {"PYTHONPATH": self._site.name}):
            result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["metrics"], {"dead": 2, "cycles": 1})


PATTERN_CONFIG = """\
[metrics]
baseline = "metrics.json"

[metrics.metric."web.old_token_reads"]
tool = "pattern"
pattern = 'var\\(--(fog|line-2)(?![\\w-])'
paths = ["ui"]
target = 0

[metrics.metric."web.old_token_files"]
tool = "pattern"
pattern = 'var\\(--(fog|line-2)(?![\\w-])'
paths = ["ui"]
count = "files"
target = 0
"""


class PatternMetric(RepoCase):
    def setUp(self):
        super().setUp()
        self.write(".repo-gates.toml", PATTERN_CONFIG)
        self.write("ui/idle.css", ".a { color: var(--fog); }\n.b { color: var(--fog-2); }\n"
                                  ".c { background: var(--line-2); }\n")
        self.write("ui/rows.css", ".d { color: var(--text-2); }\n")
        self.write("docs/notes.md", "var(--fog) outside the paths\n")
        self.commit()

    def measured(self) -> dict:
        result = self.cli("metrics", "measure")
        self.assertEqual(result.code, 0, result.err)
        return json.loads(result.out)["metrics"]

    def test_counts_each_match_or_each_file_holding_one(self):
        # --fog-2 is a different property, so a match may not end inside it.
        git(self.repo, "update-index", "--chmod=+x", "ui/idle.css")
        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

        self.write("ui/idle.css", ".a { color: var(--fog); }\n"
                                  ".c { background: var(--line-2); border: 1px solid var(--line-2); }\n")
        self.assertEqual(self.measured(), {"web.old_token_reads": 3, "web.old_token_files": 1})

    def test_untracked_ignored_binary_and_symlinked_files_do_not_count(self):
        self.write(".gitignore", "ui/build/\n")
        self.commit()
        self.write("ui/draft.css", ".e { color: var(--fog); }\n")
        self.write("ui/build/bundle.css", ".f { color: var(--fog); }\n")
        with open(os.path.join(self.repo, "ui/sprite.bin"), "wb") as f:
            f.write(b"\0var(--fog)\n")
        os.symlink("../docs/notes.md", os.path.join(self.repo, "ui/notes.md"))
        git(self.repo, "add", "ui/sprite.bin", "ui/notes.md")

        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

    def test_a_non_utf8_index_name_never_selects_an_untracked_name(self):
        blob = git(self.repo, "rev-parse", "HEAD:ui/idle.css").strip()
        git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},ui/\udcff.css")
        self.write("ui/\ufffd.css", ".e { color: var(--fog); }\n")

        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

    def test_a_tracked_symlink_checked_out_as_a_plain_file_does_not_count(self):
        self.write("docs/link-target", "../docs/var(--fog).md")
        blob = git(self.repo, "hash-object", "-w", "docs/link-target").strip()
        git(self.repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},ui/notes.md")
        git(self.repo, "-c", "core.symlinks=false", "checkout-index", "ui/notes.md")

        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

    def test_a_tracked_path_behind_a_worktree_symlink_does_not_count(self):
        blob = git(self.repo, "rev-parse", "HEAD:docs/notes.md").strip()
        git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},ui/nested/notes.md")
        os.symlink("../docs", os.path.join(self.repo, "ui/nested"))

        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

        self.write(".repo-gates.toml", PATTERN_CONFIG.replace('paths = ["ui"]', 'cwd = "ui/nested"\npaths = ["."]'))

        self.assertEqual(self.measured(), {"web.old_token_reads": 0, "web.old_token_files": 0})

    def test_an_unmerged_path_counts_once(self):
        blob = git(self.repo, "rev-parse", "HEAD:ui/idle.css").strip()
        stages = f"0 {'0' * len(blob)}\tui/idle.css\n"
        stages += "".join(f"100644 {blob} {stage}\tui/idle.css\n" for stage in (1, 2, 3))
        subprocess.run(["git", "update-index", "--index-info"], input=stages, text=True,
                       cwd=self.repo, check=True, capture_output=True)

        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

    def test_binary_attributes_skip_files_without_nuls_under_a_metric_cwd(self):
        self.write(".repo-gates.toml", PATTERN_CONFIG.replace('paths = ["ui"]', 'cwd = "ui"\npaths = ["."]'))
        for name in ("binary.css", "no-text.css", "no-diff.css"):
            self.write(f"ui/{name}", ".e { color: var(--fog); }\n")
        self.commit()
        self.write(".gitattributes", "ui/binary.css binary\nui/no-text.css -text\nui/no-diff.css -diff\n")

        self.assertEqual(self.measured(), {"web.old_token_reads": 2, "web.old_token_files": 1})

    def test_a_new_match_fails_check_and_a_removed_one_tightens_the_baseline(self):
        self.assertEqual(self.cli("metrics", "measure", "--out", "metrics.json").code, 0)
        self.write("ui/rows.css", ".d { color: var(--fog); }\n")
        self.commit()

        failed = self.cli("metrics", "check")

        self.assertEqual(failed.code, 1)
        self.assertIn("web.old_token_reads: 3 is worse than the baseline 2 (target 0)", failed.out)
        self.assertIn("web.old_token_files: 2 is worse than the baseline 1 (target 0)", failed.out)

        self.write("ui/rows.css", ".d { color: var(--text-2); }\n")
        self.write("ui/idle.css", ".a { color: var(--fog); }\n")
        self.commit()

        self.assertEqual(self.cli("metrics", "check").code, 0)
        self.assertEqual(self.cli("metrics", "tighten").code, 0)
        with open(os.path.join(self.repo, "metrics.json")) as f:
            baseline = json.load(f)["metrics"]
        self.assertEqual((baseline["web.old_token_reads"], baseline["web.old_token_files"]), (1, 1))

    def test_a_path_that_matches_no_tracked_file_is_an_error(self):
        self.write(".repo-gates.toml", PATTERN_CONFIG.replace('paths = ["ui"]', 'paths = ["iu"]', 1))

        result = self.cli("metrics", "measure")

        self.assertEqual(result.code, 2)
        self.assertIn("did not match any file", result.err)


if __name__ == "__main__":
    unittest.main()
