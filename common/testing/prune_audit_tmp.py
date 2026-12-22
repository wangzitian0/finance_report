"""TEMPORARY (removed before review): does the pruned unit/API suite lose a catch of the full one?

``prepare``  per-test coverage of the FULL suite (tests of ``FULL_SHA``) on the product code of HEAD, the node ids
             of HEAD's suite, and the sites to judge.
``judge``    one shard. Each mutant: HEAD's covering tests up to the first failure; if they catch nothing, the other
             covering tests of the full suite, up to ten failures. A failure (body, setup, teardown or per-test
             timeout) counts only if the same tests, in the same order up to it, pass without the mutant.

Stage of a site: ``P`` HEAD's suite catches it, ``F`` only the full suite does, ``N`` neither, ``T`` no verdict
(a run exceeded its time limit with no failure).
"""

from __future__ import annotations

import argparse
import ast
import base64
import collections
import concurrent.futures
import gzip
import json
import os
import queue
import random
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from common.testing import mutation_report as mr

FULL_SHA = "4814985e"
ROOT = Path(__file__).resolve().parents[2]
BACKEND = mr.BACKEND
OTHER = ["audit", "counter", "llm", "platform", "runtime", "observability", "app"]
WHERE = "common/testing/prune_audit_tmp_{}.json"  # sites (verify mode) and test-order hint


def key(site: dict) -> str:
    return f"{site['path']}:{site['line']}:{site['col']}:{site['end_line']}:{site['end_col']}:{site['new']}"


def group_files(backend: Path, group: str) -> list[Path]:
    src = backend / "src"
    if group == "app":
        files = [*src.glob("*.py"), *(src / "routers").rglob("*.py"), *(src / "schemas").rglob("*.py")]
    else:
        files = list((src / group).rglob("*.py"))
    return sorted(p for p in files if p.name != "__init__.py")


def removal_sites(group: str, path: str, source: str) -> list[mr.Site]:
    """The operator not used for pruning: a statement deleted, or a returned value replaced by ``None``."""
    found = {}
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for statement in function.body:
            for node in ast.walk(statement):
                new = None
                if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Call, ast.Await)):
                    if "logger" not in ast.unparse(node.value):
                        new = "pass"
                elif isinstance(node, (ast.AugAssign, ast.Raise)):
                    new = "pass"
                elif isinstance(node, ast.Assign) and all(
                    isinstance(t, (ast.Attribute, ast.Subscript)) for t in node.targets
                ):
                    new = "pass"
                elif isinstance(node, ast.Return) and node.value is not None:
                    if not (isinstance(node.value, ast.Constant) and node.value.value is None):
                        new = "return None"
                if new:
                    found[(node.lineno, node.col_offset)] = mr.Site(
                        group,
                        path,
                        "removal",
                        node.lineno,
                        node.col_offset,
                        node.end_lineno,
                        node.end_col_offset,
                        ast.get_source_segment(source, node) or "",
                        new,
                    )
    return [found[k] for k in sorted(found)]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def full_tree(target: Path) -> None:
    mr.copy_checkout(ROOT, target)
    archive = subprocess.run(
        ["git", "archive", FULL_SHA, f"{BACKEND}/tests", "tests"], cwd=ROOT, check=True, capture_output=True
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)


def prepare(args: argparse.Namespace) -> None:
    work = args.work
    full = work / "full"
    full_tree(full)
    assert not git("diff", FULL_SHA, "HEAD", "--", f"{BACKEND}/src"), "product code differs from FULL_SHA"
    coverage, passing, flaky = mr.run_baseline(full, mr.SUITE_ARGS, "unit", "auditprep", 4, 2400)
    print("full suite", len(passing), "passing; failed once:", flaky, flush=True)
    listed = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", *mr.SUITE_ARGS],
        cwd=ROOT / BACKEND,
        env={**os.environ, "PYTHONPATH": f"{ROOT / BACKEND}{os.pathsep}{ROOT}"},
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    collected = {line for line in listed.splitlines() if "::" in line}
    head = collected & passing
    print("HEAD suite", len(head), "not passing in the full run:", sorted(collected - passing)[:20], flush=True)

    backend = full / BACKEND
    mutated, removal = [], []
    for group in mr.business_domains(full) + OTHER:
        mine = []
        for file in group_files(backend, group):
            path = file.relative_to(backend).as_posix()
            source = file.read_bytes()
            for kind, sites in (("op", mr.sites_in), ("removal", removal_sites)):
                for site in sites(group, path, source.decode()):
                    if not mr.covering_tests(site, coverage):
                        continue
                    try:
                        compile(mr.apply(source, site), path, "exec")
                    except SyntaxError:
                        continue
                    (mutated if kind == "op" else mine).append(site)
        random.Random(f"4444:{group}").shuffle(mine)
        removal += mine[:20]
    if args.mode == "all":
        sites = mutated
    else:
        wanted = json.loads((ROOT / WHERE.format("sites")).read_text())
        sites = [s for s in mutated if key(asdict(s)) in set(wanted)]
        missing = set(wanted) - {key(asdict(s)) for s in sites}
        print("verify:", len(sites), "of", len(wanted), "sites covered here; not found:", sorted(missing)[:20])
        sites += removal
    random.Random(1).shuffle(sites)
    tests = sorted(passing)
    number = {t: i for i, t in enumerate(tests)}
    plan = {
        "tests": tests,
        "head": sorted(number[t] for t in head),
        "sites": [asdict(s) for s in sites],
        "covering": [[number[t] for t in mr.covering_tests(s, coverage) if t in number] for s in sites],
    }
    (work / "out").mkdir(parents=True, exist_ok=True)
    with gzip.open(work / "out" / "plan.json.gz", "wt") as handle:
        json.dump(plan, handle)
    print("sites", len(sites), dict(collections.Counter(s.kind == "removal" for s in sites)), flush=True)


def precompile(copy: Path) -> None:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "compileall",
            "-q",
            "--invalidation-mode",
            "checked-hash",
            f"{BACKEND}/src",
            "common",
        ],
        cwd=copy,
        check=False,
        stdout=subprocess.DEVNULL,
    )
    env = {**os.environ, "PYTHONPATH": f"{copy / BACKEND}{os.pathsep}{copy}"}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider", "tests"],
        cwd=copy / BACKEND,
        env=env,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class Tree:
    def __init__(self, root: Path, namespace: str) -> None:
        self.root, self.namespace = root, namespace

    def run(self, ids: list[str], maxfail: int, limit: float) -> tuple[mr.Run, list[tuple[str, str]]]:
        """The run and its log in run order."""
        run = mr.run_pytest(
            self.root,
            [mr._argfile(self.root, ids), f"--maxfail={maxfail}", "--timeout-method=signal", "--tb=no"],
            namespace=self.namespace,
            timeout=limit,
            extra_env={"KEEP_TEST_DB": "1"},
        )
        log = self.root / ".mutation-probe.log"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return run, [tuple(line.split(" ", 1)) for line in lines]

    def kills(self, site: mr.Site, ids: list[str], maxfail: int, limit: float) -> tuple[list[str], bool]:
        """``(tests that fail only with the mutant, the run gave no verdict)``."""
        target = self.root / BACKEND / site.path
        original = target.read_bytes()
        try:
            target.write_bytes(mr.apply(original, site))
            run, log = self.run(ids, maxfail, limit)
        finally:
            target.write_bytes(original)
        bad = [t for outcome, t in log if outcome != "PASS"]
        if bad:
            order = list(dict.fromkeys(t for _, t in log))
            prefix = order[: max(order.index(t) for t in bad) + 1]
            control, _ = self.run(prefix, 0, limit)
            broken = {*control.failed, *control.errored}
            if control.code != 0 and not broken:
                return [], True
            return list(dict.fromkeys(t for t in bad if t not in broken)), False
        if run.code is None:
            return [], True
        if run.code != 0 and not log:  # the mutant stops the collection, so every run fails
            control, _ = self.run(ids, 1, limit)
            return (["<collection>"], False) if control.code == 0 else ([], True)
        return [], run.code != 0


def judge(args: argparse.Namespace) -> None:
    work = args.work
    with gzip.open(args.plan, "rt") as handle:
        plan = json.load(handle)
    tests = plan["tests"]
    head_ids = {tests[i] for i in plan["head"]}
    mine = list(range(len(plan["sites"])))[args.shard :: args.of]
    hint_file = ROOT / WHERE.format("hint")
    hint = json.loads(hint_file.read_text()) if hint_file.exists() else {}

    base_head, base_full = work / "base_head", work / "base_full"
    mr.copy_checkout(ROOT, base_head)
    full_tree(base_full)
    for base in (base_head, base_full):
        precompile(base)
    free: queue.Queue = queue.Queue()
    for worker in range(args.workers):
        trees = []
        for name, base in (("head", base_head), ("full", base_full)):
            copy = work / f"{name}{worker}"
            shutil.copytree(base, copy, symlinks=True)
            trees.append(Tree(copy, f"audit{args.shard}{name}{worker}"))
        free.put(trees)

    begun = time.monotonic()

    def one(index: int) -> dict:
        row = {
            "i": index,
            "key": key(plan["sites"][index]),
            "group": plan["sites"][index]["domain"],
            "kind": "removal" if plan["sites"][index]["kind"] == "removal" else "op",
            "stage": "U",  # not judged: past the deadline
            "killers": [],
        }
        if time.monotonic() - begun > args.deadline:
            return row
        try:
            return {**row, **verdict(index)}
        except Exception as error:  # keep the other results of the shard
            print("error", row["key"], repr(error), flush=True)
            return {**row, "stage": "E"}

    def verdict(index: int) -> dict:
        site = mr.Site(**plan["sites"][index])
        covering = [tests[i] for i in plan["covering"][index]]
        weight = hint.get(site.path, {})
        head_covering = sorted(
            (t for t in covering if t in head_ids), key=lambda t: (-weight.get(t.split("[")[0], 0), t)
        )
        started = time.monotonic()
        head, full = free.get()
        try:
            stage, killers, no_verdict = "N", [], False
            if head_covering:
                killers, no_verdict = head.kills(site, head_covering, 1, 1200)
            if killers:
                stage = "P"
            else:
                rest = [t for t in covering if t not in head_ids] if not no_verdict else list(covering)
                modules: dict[str, list[str]] = {}
                for test in rest:
                    modules.setdefault(test.split("::")[0], []).append(test)
                order = sorted(modules)
                random.Random(key(plan["sites"][index])).shuffle(order)
                rest = [t for module in order for t in modules[module]]
                if rest:
                    killers, full_no_verdict = full.kills(site, rest, 10, 1800)
                    no_verdict = no_verdict or full_no_verdict
                stage = "F" if killers else ("T" if no_verdict else "N")
        finally:
            free.put([head, full])
        return {
            "stage": stage,
            "killers": killers[:10],
            "covering": len(covering),
            "seconds": round(time.monotonic() - started, 1),
        }

    rows = []
    out = work / "out"
    out.mkdir(parents=True, exist_ok=True)
    with (out / f"shard{args.shard}.jsonl").open("w") as sink:
        with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
            for row in pool.map(one, mine):
                rows.append(row)
                sink.write(json.dumps(row) + "\n")
                sink.flush()
                if len(rows) % 50 == 0:
                    tally = dict(collections.Counter(r["stage"] for r in rows))
                    print(f"{len(rows)}/{len(mine)} {tally}", flush=True)
    counts: dict = {}
    for row in rows:
        counts.setdefault(f"{row['kind']}/{row['group']}", collections.Counter())[row["stage"]] += 1
    compact = {
        "shard": args.shard,
        "judged": len(rows),
        "planned": len(mine),
        "counts": counts,
        "lost": [[r["key"], r["kind"], r["group"], r["killers"]] for r in rows if r["stage"] == "F"],
        "noverdict": [[r["key"], r["kind"], r["group"], r["stage"]] for r in rows if r["stage"] in "TUE"],
    }
    text = base64.b64encode(gzip.compress(json.dumps(compact).encode())).decode()
    print("COUNTS", json.dumps(counts))
    for start in range(0, len(text), 3000):
        print(f"RB64 {args.shard} {start // 3000} {text[start : start + 3000]}")
    print(f"RB64END {args.shard} {(len(text) + 2999) // 3000}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "judge"])
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--mode", choices=["all", "verify"], default="all")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--of", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--deadline", type=float, default=19000, help="seconds; later sites are not judged")
    args = parser.parse_args()
    args.work = args.work.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    (prepare if args.command == "prepare" else judge)(args)


if __name__ == "__main__":
    main()
