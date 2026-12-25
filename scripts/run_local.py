"""Runs the task's verifier on this machine, without Docker.

    python scripts/run_local.py --oracle              # reference solution, expect reward 1
    python scripts/run_local.py --null                # no program, expect reward 0
    python scripts/run_local.py --wrong NAME          # reference with one mistake, expect reward 0
    python scripts/run_local.py --solution FILE       # any candidate program

    python scripts/run_local.py --matrix [NAME ...]   # which outage catches which wrong program
    python scripts/run_local.py --score FILE FOLDER   # any program on other outages, made by dev/random_outages.py

It mirrors the container layout in a scratch directory (APP_DIR, TESTS_DIR, LOGS_DIR). A run of the reference takes one or two
minutes, the matrix about twenty.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "validation"), str(ROOT / "tests")]
import wrong_solutions  # noqa: E402
from cases import answer  # noqa: E402
from test_outputs import HIDDEN, grade  # noqa: E402

REFERENCE = ROOT / "solution" / "find_causes.py"
JOBS = os.cpu_count() or 1


def reward(program: Path | None, oracle: bool = False) -> int:
    """The verifier's verdict on a program."""
    with tempfile.TemporaryDirectory(prefix="outage_task_") as tmp:
        tmp = Path(tmp)
        app, tests, logs = tmp / "app", tmp / "tests", tmp / "logs"
        shutil.copytree(ROOT / "environment" / "app", app)
        shutil.copytree(ROOT / "tests", tests)
        env = {
            **os.environ,
            "APP_DIR": str(app),
            "TESTS_DIR": str(tests),
            "LOGS_DIR": str(logs),
            "VERIFIER_JOBS": str(JOBS),
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        }
        if oracle:
            subprocess.run(["bash", str(ROOT / "solution" / "solve.sh")], env=env, check=True)
        elif program:
            shutil.copy(program, app / "find_causes.py")
        print(subprocess.run(["bash", str(tests / "test.sh")], env=env, capture_output=True, text=True).stdout[-6000:])
        return int((logs / "reward.txt").read_text().strip())


def matrix(names: list[str]) -> int:
    """Every wrong program on every outage: the reference has to be right everywhere, every other program wrong somewhere."""
    programs = {"reference": REFERENCE.read_text()} | {
        w.name: w.source(REFERENCE.read_text()) for w in wrong_solutions.WRONG if w.name in names or not names
    }
    print("| program | outages it gets wrong | which |\n|---|---|---|")
    problems = 0
    with tempfile.TemporaryDirectory(prefix="programs_") as tmp, ThreadPoolExecutor(JOBS) as pool:
        verdicts = {}
        for name, source in programs.items():
            file = Path(tmp) / f"{name}.py"
            file.write_text(source)
            verdicts[name] = [pool.submit(grade, outage, file) for outage in HIDDEN]
        for name, results in verdicts.items():
            wrong = [outage.split("_")[1] for outage, r in zip(HIDDEN, results) if r.result()]
            print(f"| `{name}` | {len(wrong)} of {len(HIDDEN)} | {' '.join(wrong)} |", flush=True)
            problems += bool(wrong) == (name == "reference")
    return problems


def score(program: Path, folder: Path) -> int:
    names, count = sorted(p.stem for p in folder.glob("*.zip")), {}
    with ThreadPoolExecutor(JOBS) as pool:
        for name, problem in zip(names, pool.map(lambda n: grade(n, program, folder), names)):
            size = len(answer(folder / f"{name}.zip")["causes"])
            count.setdefault(size, []).append(problem is None)
            print(f"{name}  {'right' if problem is None else problem}", flush=True)
    for size, right in sorted(count.items()):
        print(f"{size} causes: {sum(right)} of {len(right)} right")
    print(f"all: {sum(map(sum, count.values()))} of {len(names)} right")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    everything = [w.name for w in wrong_solutions.WRONG]
    g.add_argument("--oracle", action="store_true")
    g.add_argument("--null", action="store_true")
    g.add_argument("--wrong", choices=everything)
    g.add_argument("--solution", type=Path)
    g.add_argument("--matrix", nargs="*", metavar="NAME", choices=everything)
    g.add_argument("--score", nargs=2, type=Path, metavar=("FILE", "FOLDER"))
    a = p.parse_args()
    if a.matrix is not None:
        return matrix(a.matrix)
    if a.score:
        return score(*(x.resolve() for x in a.score))
    if a.wrong:
        with tempfile.TemporaryDirectory(prefix="wrong_") as tmp:
            file = Path(tmp) / "find_causes.py"
            file.write_text(next(w for w in wrong_solutions.WRONG if w.name == a.wrong).source(REFERENCE.read_text()))
            got, want = reward(file), 0
    else:
        got, want = reward(a.solution, a.oracle), None if a.solution else int(a.oracle)
    print(f"reward: {got}")
    return 0 if want is None or got == want else 1


if __name__ == "__main__":
    sys.exit(main())
