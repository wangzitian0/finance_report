"""Mutation sample of the business domains: which injected bugs do the tests catch?

A report, not a gate, and not part of pull-request CI. Usage (needs the backend
test services, PostgreSQL first of all)::

    apps/backend/.venv/bin/python -m common.testing.mutation_report \\
        --per-domain 10 --seed 20261222 --json F --markdown F

Method:

1. Copy the files of the checkout to scratch directories. Only copies are changed.
2. Run the backend unit/API suite once in a copy, with per-test coverage. A test
   that fails there and fails again alone stops the run.
3. A *site* is one small change inside a function of a module of a business
   domain (``layering.PACKAGE_LAYER`` class ``domain``; ``__init__.py`` is not
   read): a comparison, arithmetic or boolean operator swapped, ``not`` removed,
   a boolean flipped, an integer plus one. f-strings and logger calls are left
   alone. Only sites on a line some test runs are sampled.
4. The sites of each domain are put in an order drawn from ``seed:domain``; the
   first ``--per-domain`` covered ones are the sample.
5. Each mutant runs the tests that cover its lines, up to the first failure.
   *caught*: a test failed. *survived*: all passed. *unscored*: anything else
   (the suite did not start, a timeout), or the failing test also fails without
   the mutant. The catch rate is caught / (caught + survived).

The same commit and seed give the same mutants. Verdicts are as stable as the
tests are.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import copy
import json
import os
import queue
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from common.meta.base.layering import PACKAGE_LAYER
from common.testing import board_io, test_inventory

SCHEMA_VERSION = 1
BACKEND = "apps/backend"
BASELINE = "common/testing/data/mutation_baseline.json"
DEFAULT_SEED = 20261222
SUITE_ARGS = (
    "tests",
    "--ignore=tests/integration",
    "--ignore=tests/schema_migrations",
    "-m",
    "not e2e and not integration",
)
_PYTEST = (
    "-m",
    "pytest",
    "-o",
    "addopts=",
    "-p",
    "no:cacheprovider",
    "-p",
    "common.testing.mutation_probe",
    "-q",
)

_SWAP: Mapping[type, type] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Div,
    ast.Div: ast.Mult,
    ast.And: ast.Or,
    ast.Or: ast.And,
}


class MutationError(Exception):
    """The measurement can not be trusted."""


@dataclass(frozen=True)
class Site:
    domain: str
    path: str  # relative to the backend directory, e.g. src/ledger/x.py
    kind: str
    line: int
    col: int
    end_line: int
    end_col: int
    old: str
    new: str


@dataclass
class Verdict:
    site: Site
    outcome: str  # caught | survived | unscored
    covering: int
    reason: str = ""
    failed: list[str] = field(default_factory=list)


# --- sites ------------------------------------------------------------------


def business_domains(root: Path) -> list[str]:
    return sorted(
        name for name, layer in PACKAGE_LAYER.items() if layer == "domain" and (root / BACKEND / "src" / name).is_dir()
    )


def _mutation(node: ast.AST) -> tuple[str, ast.AST] | None:
    changed = copy.deepcopy(node)
    if isinstance(node, ast.Compare) and type(node.ops[0]) in _SWAP:
        changed.ops[0] = _SWAP[type(node.ops[0])]()
        return "compare", changed
    if isinstance(node, ast.BinOp) and type(node.op) in _SWAP:
        if any(isinstance(side, ast.Constant) and isinstance(side.value, str) for side in (node.left, node.right)):
            return None
        changed.op = _SWAP[type(node.op)]()
        return "arithmetic", changed
    if isinstance(node, ast.BoolOp):
        changed.op = _SWAP[type(node.op)]()
        return "and/or", changed
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return "drop not", changed.operand
    if isinstance(node, ast.Constant) and type(node.value) is bool:
        changed.value = not node.value
        return "bool flip", changed
    if isinstance(node, ast.Constant) and type(node.value) is int:
        changed.value = node.value + 1
        return "off by one", changed
    return None


def sites_in(domain: str, path: str, source: str) -> list[Site]:
    """Every mutation site of one module, in source order."""
    tree = ast.parse(source, filename=path)
    found: dict[tuple[int, int, str], Site] = {}
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        skipped: set[int] = set()
        for node in ast.walk(function):
            if isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Call) and "logger" in ast.unparse(node.func)):
                skipped.update(map(id, ast.walk(node)))
        for statement in function.body:
            for node in ast.walk(statement):
                if id(node) in skipped or not hasattr(node, "lineno"):
                    continue
                mutated = _mutation(node)
                if mutated is None:
                    continue
                key = (node.lineno, node.col_offset, type(node).__name__)
                found[key] = Site(
                    domain=domain,
                    path=path,
                    kind=mutated[0],
                    line=node.lineno,
                    col=node.col_offset,
                    end_line=node.end_lineno or node.lineno,
                    end_col=node.end_col_offset or 0,
                    old=ast.get_source_segment(source, node) or "",
                    new=f"({ast.unparse(mutated[1])})",
                )
    return [found[key] for key in sorted(found)]


def apply(source: bytes, site: Site) -> bytes:
    """``source`` with one site changed (``ast`` columns are byte offsets)."""
    lines = source.split(b"\n")
    start = sum(len(line) + 1 for line in lines[: site.line - 1]) + site.col
    end = sum(len(line) + 1 for line in lines[: site.end_line - 1]) + site.end_col
    return source[:start] + site.new.encode() + source[end:]


def covering_tests(site: Site, coverage: Mapping[str, Mapping[int, set[str]]]) -> list[str]:
    lines = coverage.get(site.path, {})
    found: set[str] = set()
    for line in range(site.line, site.end_line + 1):
        found |= lines.get(line, set())
    return sorted(found)


def sample(
    pool: Sequence[Site],
    count: int,
    seed: int,
    domain: str,
    source: Mapping[str, bytes],
    eligible: Callable[[Site], bool],
) -> list[Site]:
    """The first ``count`` eligible sites whose mutant compiles, in ``seed:domain`` order.

    The order is drawn over every site of ``pool``, so a line that one coverage run
    records and the next does not changes at most that one place of the sample.
    """
    shuffled = list(pool)
    random.Random(f"{seed}:{domain}").shuffle(shuffled)
    chosen: list[Site] = []
    for site in shuffled:
        if len(chosen) == count:
            break
        if not eligible(site):
            continue
        try:
            compile(apply(source[site.path], site), site.path, "exec")
        except SyntaxError:
            continue
        chosen.append(site)
    return chosen


def void_unreliable(verdicts: Sequence[Verdict], failed_without_mutant: Sequence[str]) -> None:
    """A catch whose failing tests all fail on unchanged code proves nothing."""
    unreliable = set(failed_without_mutant)
    for verdict in verdicts:
        if verdict.outcome == "caught" and set(verdict.failed) <= unreliable:
            verdict.outcome = "unscored"
            verdict.reason = "the failing test also fails without the mutant"


def classify(code: int | None, failed: Sequence[str], output: str = "") -> tuple[str, str]:
    """Outcome of one mutant run; ``code`` is ``None`` after a timeout."""
    if code is None:
        return "unscored", "the run exceeded --mutant-timeout"
    if code == 0 and not failed:
        return "survived", ""
    if code == 1 and failed:
        return "caught", ""
    if "+ Timeout +" in output:
        return "unscored", "a test hit its per-test timeout"
    error = next((line[1:].strip() for line in output.splitlines() if line.startswith("E ")), "")
    return "unscored", f"pytest exit {code} with {len(failed)} failed tests {error[:160]}".strip()


# --- running tests in a copy ------------------------------------------------


def copy_checkout(root: Path, target: Path) -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    for raw in listed:
        relative = raw.decode()
        source = root / relative
        if not relative or not (source.is_file() or source.is_symlink()):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)


def run_pytest(
    copy_root: Path,
    args: Sequence[str],
    *,
    namespace: str,
    timeout: float,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int | None, list[str], list[str], str]:
    """``(exit code or None on timeout, passed, failed, output tail)``."""
    log = copy_root / ".mutation-probe.log"
    log.unlink(missing_ok=True)
    backend = copy_root / BACKEND
    env = {
        **os.environ,
        **(extra_env or {}),
        "TEST_NAMESPACE": namespace,
        "PYTHONPATH": f"{backend}{os.pathsep}{copy_root}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MUTATION_PROBE_LOG": str(log),
        "MUTATION_SOURCE_ROOT": str(backend),
    }
    output = copy_root / ".mutation-output.log"
    with output.open("w") as sink:
        try:
            code: int | None = subprocess.run(
                [sys.executable, *_PYTEST, *args],
                cwd=backend,
                env=env,
                stdout=sink,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            ).returncode
        except subprocess.TimeoutExpired:
            code = None
    outcomes: dict[str, set[str]] = {"PASS": set(), "FAIL": set()}
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            outcome, _, nodeid = line.partition(" ")
            outcomes[outcome].add(nodeid)
    failed = sorted(outcomes["FAIL"])
    return (
        code,
        sorted(outcomes["PASS"] - outcomes["FAIL"]),
        failed,
        output.read_text(errors="replace")[-4000:],
    )


def _argfile(copy_root: Path, nodeids: Sequence[str]) -> str:
    path = copy_root / ".mutation-tests.txt"
    path.write_text("\n".join(nodeids) + "\n", encoding="utf-8")
    return f"@{path}"


def read_coverage(data_file: Path, backend: Path) -> dict[str, dict[int, set[str]]]:
    """``{src path: {line: {test nodeid}}}`` from a per-test coverage database."""
    from coverage import CoverageData

    data = CoverageData(basename=str(data_file))
    data.read()
    found: dict[str, dict[int, set[str]]] = {}
    for measured in data.measured_files():
        path = Path(measured)
        if not path.is_relative_to(backend):
            continue
        lines: dict[int, set[str]] = {}
        for line, contexts in data.contexts_by_lineno(measured).items():
            tests = {c.rsplit("|", 1)[0] for c in contexts if c}
            if tests:
                lines[line] = tests
        found[path.relative_to(backend).as_posix()] = lines
    return found


def run_baseline(
    copy_root: Path, namespace: str, workers: int, timeout: float
) -> tuple[dict[str, dict[int, set[str]]], set[str], list[str]]:
    """``(coverage, passing tests, tests that failed once but pass alone)``."""
    data_file = copy_root / ".mutation-coverage"
    code, passed, failed, tail = run_pytest(
        copy_root,
        [
            *SUITE_ARGS,
            "-n",
            str(workers),
            "--cov=src",
            "--cov-context=test",
            "--cov-report=",
            "--cov-fail-under=0",
        ],
        namespace=f"{namespace}base",
        timeout=timeout,
        extra_env={"COVERAGE_FILE": str(data_file)},
    )
    if code not in (0, 1) or not passed:
        raise MutationError(f"the suite did not run in the scratch copy (exit {code}):\n{tail}")
    if failed:
        again, _, still_failing, tail = run_pytest(
            copy_root,
            [_argfile(copy_root, failed)],
            namespace=f"{namespace}base",
            timeout=timeout,
        )
        if again != 0 or still_failing:
            raise MutationError(f"tests fail without any mutant (exit {again}): {still_failing or failed}\n{tail}")
    coverage = read_coverage(data_file, copy_root / BACKEND)
    if not coverage:
        raise MutationError("the coverage run recorded no line of src")
    return coverage, set(passed), failed


# --- measurement ------------------------------------------------------------


def measure(args: argparse.Namespace, work: Path) -> dict[str, Any]:
    root: Path = args.root
    started = time.monotonic()
    namespace = f"mut{os.getpid()}"
    domains = args.domains or business_domains(root)
    unknown = sorted(set(domains) - set(business_domains(root)))
    if unknown:
        raise MutationError(f"not a business domain: {unknown}")
    copies = [work / f"w{index}" for index in range(args.workers)]
    for target in copies:
        copy_checkout(root, target)

    print("baseline: running the unit/API suite with coverage", flush=True)
    coverage, passing, flaky = run_baseline(copies[0], namespace, args.workers, args.suite_timeout)
    coverage = {
        path: {line: tests & passing for line, tests in lines.items() if tests & passing}
        for path, lines in coverage.items()
    }
    baseline_seconds = time.monotonic() - started

    source: dict[str, bytes] = {}
    chosen: list[Site] = []
    per_domain: dict[str, dict[str, Any]] = {}
    for domain in domains:
        files = sorted(p for p in (copies[0] / BACKEND / "src" / domain).rglob("*.py") if p.name != "__init__.py")
        sites: list[Site] = []
        for file in files:
            path = file.relative_to(copies[0] / BACKEND).as_posix()
            source[path] = file.read_bytes()
            sites.extend(sites_in(domain, path, source[path].decode()))
        covered = [s for s in sites if covering_tests(s, coverage)]
        if not covered:
            raise MutationError(f"{domain}: no mutation site on a line any test runs")
        picked = sample(sites, args.per_domain, args.seed, domain, source, lambda s: bool(covering_tests(s, coverage)))
        chosen.extend(picked)
        per_domain[domain] = {
            "sites": len(sites),
            "covered_sites": len(covered),
            "sampled": len(picked),
        }
        print(f"{domain}: {len(covered)}/{len(sites)} sites covered", flush=True)

    free: queue.Queue[int] = queue.Queue()
    for index in range(args.workers):
        free.put(index)

    def one(site: Site) -> Verdict:
        index = free.get()
        target = copies[index] / BACKEND / site.path
        try:
            tests = covering_tests(site, coverage)
            target.write_bytes(apply(source[site.path], site))
            code, _, failed, output = run_pytest(
                copies[index],
                [_argfile(copies[index], tests), "-x"],
                namespace=f"{namespace}{index}",
                timeout=args.mutant_timeout,
            )
            outcome, reason = classify(code, failed, output)
            return Verdict(site, outcome, len(tests), reason, failed)
        finally:
            target.write_bytes(source[site.path])
            free.put(index)

    verdicts: list[Verdict] = []
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        for number, verdict in enumerate(pool.map(one, chosen), 1):
            verdicts.append(verdict)
            print(
                f"{number}/{len(chosen)} {verdict.outcome:8} "
                f"{verdict.site.path}:{verdict.site.line} {verdict.site.kind}",
                flush=True,
            )

    # Control: the tests that "caught" a mutant must pass without it.
    catching = sorted({nodeid for v in verdicts for nodeid in v.failed})
    if catching:
        control, ran, broken_anyway, tail = run_pytest(
            copies[0],
            [_argfile(copies[0], catching)],
            namespace=f"{namespace}ctl",
            timeout=args.suite_timeout,
        )
        if control not in (0, 1) or not (ran or broken_anyway):
            raise MutationError(f"the control run of the catching tests did not run (exit {control}):\n{tail}")
        void_unreliable(verdicts, broken_anyway)

    return build_report(
        verdicts,
        per_domain,
        seed=args.seed,
        requested=args.per_domain,
        suite_tests=len(passing),
        flaky=flaky,
        seconds={
            "baseline": round(baseline_seconds),
            "total": round(time.monotonic() - started),
        },
    )


def build_report(
    verdicts: Sequence[Verdict],
    per_domain: Mapping[str, Mapping[str, Any]],
    *,
    seed: int,
    requested: int,
    suite_tests: int,
    flaky: Sequence[str],
    seconds: Mapping[str, int],
) -> dict[str, Any]:
    if not any(v.outcome in ("caught", "survived") for v in verdicts):
        raise MutationError("no mutant could be scored")

    def counts(items: Sequence[Verdict]) -> dict[str, int]:
        tally = {name: sum(v.outcome == name for v in items) for name in ("caught", "survived", "unscored")}
        return {**tally, "scored": tally["caught"] + tally["survived"]}

    domains = {
        name: {**facts, **counts([v for v in verdicts if v.site.domain == name])} for name, facts in per_domain.items()
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "seed": seed,
        "per_domain": requested,
        "suite_tests": suite_tests,
        "flaky_in_baseline": list(flaky),
        "seconds": dict(seconds),
        "total": counts(verdicts),
        "domains": domains,
        "not_caught": [
            {
                **asdict(v.site),
                "outcome": v.outcome,
                "covering": v.covering,
                "reason": v.reason,
            }
            for v in verdicts
            if v.outcome != "caught"
        ],
    }


def _rate(row: Mapping[str, int]) -> str:
    if not row["scored"]:
        return "-"
    return f"{100 * row['caught'] / row['scored']:.0f}%"


def _cell(text: str) -> str:
    return "`" + " ".join(text.split()).replace("|", "\\|").replace("`", "'") + "`"


def render_markdown(
    report: dict[str, Any],
    recorded: Mapping[str, Any],
    previous: dict[str, Any] | None,
    note: str,
) -> str:
    total = report["total"]
    headers = ["domain", "caught", "scored", "rate", "survived", "unscored"]
    headers += ["sampled", "covered sites", "sites"]
    rows = [
        [
            name,
            row["caught"],
            row["scored"],
            _rate(row),
            row["survived"],
            row["unscored"],
            row["sampled"],
            row["covered_sites"],
            row["sites"],
        ]
        for name, row in report["domains"].items()
    ]
    out = [
        "# Mutation sample\n",
        f"Caught {total['caught']} of {total['scored']} scored mutants "
        f"({_rate(total)}); {total['unscored']} unscored. Seed {report['seed']}, "
        f"{report['per_domain']} per domain, {report['suite_tests']} passing tests in "
        f"the suite, {report['seconds']['total']} s "
        f"(coverage run {report['seconds']['baseline']} s).\n",
        board_io.table(headers, rows),
    ]
    if previous is None:
        out.append(f"{note}\n")
    else:
        was = previous["total"]
        out.append(f"Earlier run (seed {previous['seed']}): {was['caught']} of {was['scored']} ({_rate(was)}).\n")
    if report["flaky_in_baseline"]:
        out.append(
            "Failed once in the coverage run, passed alone: "
            + ", ".join(_cell(n) for n in report["flaky_in_baseline"])
            + "\n"
        )
    out.append("## Not caught\n")
    out.append(
        board_io.table(
            ["outcome", "place", "kind", "was", "mutant", "covering tests", "reason"],
            [
                [
                    item["outcome"],
                    f"{item['path']}:{item['line']}",
                    item["kind"],
                    _cell(item["old"]),
                    _cell(item["new"]),
                    item["covering"],
                    " ".join(item["reason"].split()).replace("|", "\\|") or "-",
                ]
                for item in report["not_caught"]
            ],
        )
    )
    old = recorded["total"]
    out.append(
        f"## Recorded baseline ({recorded['measured_on']})\n\n{recorded['note']}\n\n"
        f"Caught {old['caught']} of {old['scored']} scored mutants ({_rate(old)}), "
        f"{recorded['sampled']} sampled, suite of {recorded['suite_tests']} cases.\n\n"
        + board_io.table(
            ["domain", "caught", "scored", "rate"],
            [[name, row["caught"], row["scored"], _rate(row)] for name, row in recorded["domains"].items()],
        )
    )
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=test_inventory.REPO_ROOT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--per-domain", type=int, default=10)
    parser.add_argument("--domains", nargs="+", help="default: every business domain")
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1))
    parser.add_argument("--work-dir", type=Path, help="parent of the scratch copies")
    parser.add_argument("--mutant-timeout", type=float, default=240)
    parser.add_argument("--suite-timeout", type=float, default=1800)
    board_io.add_report_arguments(parser)
    args = parser.parse_args(argv)
    if args.per_domain < 1 or args.workers < 1:
        parser.error("--per-domain and --workers must be at least 1")
    recorded = json.loads((args.root / BASELINE).read_text(encoding="utf-8"))
    previous, note = board_io.load_previous(args.previous, SCHEMA_VERSION)
    if args.work_dir:
        args.work_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="mutation-", dir=args.work_dir) as work:
            report = measure(args, Path(work).resolve())
    except MutationError as error:
        print(f"mutation_report: {error}", file=sys.stderr)
        return 1
    board_io.emit(report, render_markdown(report, recorded, previous, note), args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
