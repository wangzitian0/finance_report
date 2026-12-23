"""TEMPORARY (removed before review): does the pruned unit/API suite lose a catch of the full one?

``prepare``  per-test coverage of the FULL suite (tests of ``FULL_SHA``) on the product code of HEAD, the node ids
             of HEAD's suite, and the sites to judge.
``judge``    one shard. Each mutant: HEAD's covering tests up to the first failure; if they catch nothing, the other
             covering tests of the full suite, up to ten failures. A failure (body, setup, teardown or per-test
             timeout) counts only if the same tests, in the same order up to it, pass without the mutant.

The sites are the edits of ``prune_audit_tmp_ops``: a statement or guard deleted, an ownership condition made true,
a lock removed, a database constraint made to accept everything.

Stage of a site: ``P`` HEAD's suite catches it, ``F`` only the full suite does, ``N`` neither, ``T`` no verdict
(a run exceeded its time limit with no failure).
"""

from __future__ import annotations

import argparse
import base64
import collections
import concurrent.futures
import gzip
import json
import os
import queue
import random
import re
import warnings
import resource
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from common.testing import mutation_report as mr
from common.testing import prune_audit_tmp_ops as ops

FULL_SHA = "4814985e"
CONFIRMED = (
    "lock",
    "constraint",
)  # classes whose tests can fail by chance: a kill must repeat
ROOT = Path(__file__).resolve().parents[2]
BACKEND = mr.BACKEND
OTHER = ["audit", "counter", "llm", "platform", "runtime", "observability", "app"]
WHERE = (
    "common/testing/prune_audit_tmp_{}.json"  # sites (verify mode) and test-order hint
)


def key(site: dict) -> str:
    return "{cls}:{path}:{line}:{col}:{end_line}:{end_col}:{new}".format(**site)


def group_of(path: str, groups: list[str]) -> str:
    parts = Path(path).parts  # src/<group>/...
    return parts[1] if len(parts) > 2 and parts[1] in groups else "app"


warnings.simplefilter("ignore", SyntaxWarning)


def mutate(source: bytes, site: dict) -> bytes:
    return ops.apply(
        source, ops.Edit(**{name: site[name] for name in ops.Edit.__dataclass_fields__})
    )


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


def full_tree(target: Path) -> None:
    mr.copy_checkout(ROOT, target)
    archive = subprocess.run(
        ["git", "archive", FULL_SHA, f"{BACKEND}/tests", "tests"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)


def prepare(args: argparse.Namespace) -> None:
    work = args.work
    full = work / "full"
    full_tree(full)
    assert not git("diff", FULL_SHA, "HEAD", "--", f"{BACKEND}/src"), (
        "product code differs from FULL_SHA"
    )
    coverage, passing, flaky = mr.run_baseline(
        full, mr.SUITE_ARGS, "unit", "auditprep", 4, 2400
    )
    print("full suite", len(passing), "passing; failed once:", flaky, flush=True)
    listed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-o",
            "addopts=",
            *mr.SUITE_ARGS,
        ],
        cwd=ROOT / BACKEND,
        env={**os.environ, "PYTHONPATH": f"{ROOT / BACKEND}{os.pathsep}{ROOT}"},
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    collected = {line for line in listed.splitlines() if "::" in line}
    head = collected & passing
    print(
        "HEAD suite",
        len(head),
        "not passing in the full run:",
        sorted(collected - passing)[:20],
        flush=True,
    )

    backend = full / BACKEND
    groups = mr.business_domains(full) + OTHER
    everything = sorted(passing)
    gone = passing - head
    files = sorted((backend / "src").rglob("*.py")) + sorted(
        (backend / "scripts").glob("*.py")
    )
    enums = ops.enum_members([f.read_text() for f in files])
    sites, covering, skipped = [], {}, collections.Counter()
    named: dict[str, set[str]] = collections.defaultdict(
        set
    )  # identifier -> tests of the lines that name it
    for file in files:
        path = file.relative_to(backend).as_posix()
        lines = file.read_text().splitlines()
        for line, tests_of_line in coverage.get(path, {}).items():
            for word in set(re.findall(r"[A-Za-z_]\w+", lines[line - 1])):
                named[word] |= tests_of_line
    by_module: dict[str, set[str]] = collections.defaultdict(set)
    for test in passing:
        by_module[test.split("::")[0]].add(test)
    for module, ids in by_module.items():
        for word in set(re.findall(r"[A-Za-z_]\w+", (backend / module).read_text())):
            named[word] |= ids
    for file in files:
        path = file.relative_to(backend).as_posix()
        source = file.read_bytes()
        by_line = coverage.get(path, {})
        for edit in ops.edits(
            source.decode(), enums, interface=file.name == "__init__.py"
        ):
            site = {**asdict(edit), "path": path, "domain": group_of(path, groups)}
            try:
                compile(mutate(source, site), path, "exec")
            except SyntaxError:
                skipped["syntax"] += 1
                continue
            if path.startswith("scripts/"):
                tests_of = set(everything)
            elif (
                edit.scope == "module"
            ):  # runs at import: the tests of the code and test files that name the symbol
                tests_of = (
                    set().union(*(named.get(word, set()) for word in edit.hint.split()))
                    & passing
                )
                body = range(edit.stmt_line, edit.stmt_end + 1)
                tests_of |= {
                    t for line in body for t in by_line.get(line, ())
                } & passing
                tests_of = tests_of or set(everything)
            else:
                tests_of = {
                    t
                    for line in range(edit.stmt_line, edit.stmt_end + 1)
                    for t in by_line.get(line, ())
                }
                tests_of &= passing
            if (
                not tests_of & gone
            ):  # a test that the pruned suite dropped must catch it for a loss
                skipped["no dropped test covers it"] += 1
                continue
            sites.append(site)
            covering[key(site)] = tests_of
    print("dropped tests", len(gone), "skipped:", dict(skipped), flush=True)
    if args.mode != "all":
        wanted = set(json.loads((ROOT / WHERE.format("sites")).read_text()))
        sites = [s for s in sites if key(s) in wanted]
        print(
            "verify:",
            len(sites),
            "of",
            len(wanted),
            "not found:",
            sorted(wanted - {key(s) for s in sites})[:20],
        )
    random.Random(1).shuffle(sites)
    tests = sorted(passing)
    number = {t: i for i, t in enumerate(tests)}
    plan = {
        "tests": tests,
        "head": sorted(number[t] for t in head),
        "sites": sites,
        "covering": [sorted(number[t] for t in covering[key(s)]) for s in sites],
    }
    (work / "out").mkdir(parents=True, exist_ok=True)
    with gzip.open(work / "out" / "plan.json.gz", "wt") as handle:
        json.dump(plan, handle)
    print(
        "sites",
        len(sites),
        dict(collections.Counter(s["cls"] for s in sites)),
        flush=True,
    )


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
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "tests",
        ],
        cwd=copy / BACKEND,
        env=env,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class Tree:
    def __init__(self, root: Path, namespace: str) -> None:
        self.root, self.namespace = root, namespace

    def run(
        self, ids: list[str], maxfail: int, limit: float
    ) -> tuple[mr.Run, list[tuple[str, str]]]:
        """The run and its log in run order."""
        run = mr.run_pytest(
            self.root,
            [
                mr._argfile(self.root, ids),
                f"--maxfail={maxfail}",
                "--timeout-method=signal",
                "--tb=no",
            ],
            namespace=self.namespace,
            timeout=limit,
            extra_env={"KEEP_TEST_DB": "1"},
        )
        log = self.root / ".mutation-probe.log"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return run, [tuple(line.split(" ", 1)) for line in lines]

    def kills(
        self, site: dict, ids: list[str], maxfail: int, limit: float
    ) -> tuple[list[str], bool]:
        """``(tests that fail only with the mutant, the run gave no verdict)``."""
        target = self.root / BACKEND / site["path"]
        original = target.read_bytes()
        try:
            target.write_bytes(mutate(original, site))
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
        if (
            run.code != 0 and not log
        ):  # the mutant stops the collection, so every run fails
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
    # a deleted statement can loop for ever and allocate: fail that test, keep the runner
    resource.setrlimit(resource.RLIMIT_DATA, (6 << 30, resource.RLIM_INFINITY))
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
        site = plan["sites"][index]
        row = {
            "i": index,
            "key": key(site),
            "group": site["domain"],
            "kind": site["cls"],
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

    def confirmed(tree: Tree, site: dict, killers: list[str]) -> list[str]:
        """The killers that fail with the mutant a second time."""
        if site["cls"] not in CONFIRMED or not killers or killers == ["<collection>"]:
            return killers
        again, _ = tree.kills(site, killers, 0, 1800)
        return [t for t in killers if t in again]

    def verdict(index: int) -> dict:
        site = plan["sites"][index]
        covering = [tests[i] for i in plan["covering"][index]]
        weight = hint.get(site["path"], {})

        def rank(test: str) -> tuple:
            return (-weight.get(test.split("[")[0], 0), test)

        started = time.monotonic()
        head, full = free.get()
        try:
            dropped = sorted((t for t in covering if t not in head_ids), key=rank)
            killers, no_verdict = full.kills(site, dropped, 10, 1200)
            if not killers:
                stage = (
                    "T" if no_verdict else "N"
                )  # N: no dropped test catches it, so nothing is lost
            elif killers == ["<collection>"]:
                stage = "P"  # any run of the pruned suite stops too
            else:
                files = {t.split("::")[0] for t in killers}
                kept = sorted(
                    (t for t in covering if t in head_ids),
                    key=lambda t: (t.split("::")[0] not in files, rank(t)),
                )
                caught, no_verdict = (
                    head.kills(site, kept, 1, 1500) if kept else ([], False)
                )
                stage = "P" if caught else ("T" if no_verdict else "F")
        finally:
            free.put([head, full])
        return {
            "stage": stage,
            "killers": killers[:10] if stage == "F" else [],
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
        counts.setdefault(f"{row['kind']}/{row['group']}", collections.Counter())[
            row["stage"]
        ] += 1
    compact = {
        "shard": args.shard,
        "judged": len(rows),
        "planned": len(mine),
        "counts": counts,
        "lost": [
            [r["key"], r["kind"], r["group"], r["killers"]]
            for r in rows
            if r["stage"] == "F"
        ],
        "noverdict": [
            [r["key"], r["kind"], r["group"], r["stage"]]
            for r in rows
            if r["stage"] in "TUEX"
        ],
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
    parser.add_argument(
        "--deadline",
        type=float,
        default=19000,
        help="seconds; later sites are not judged",
    )
    args = parser.parse_args()
    args.work = args.work.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    (prepare if args.command == "prepare" else judge)(args)


if __name__ == "__main__":
    main()
