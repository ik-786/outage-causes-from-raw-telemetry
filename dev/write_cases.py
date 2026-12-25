"""Simulates the outages of the task and writes their telemetry: the examples as folders, the hidden outages as zip archives.

    python dev/write_cases.py             # everything that is missing
    python dev/write_cases.py --check     # simulate all again and compare with what is stored

Same numbers on every machine: the simulation calculates with + - * / only.
"""

from __future__ import annotations

import filecmp
import json
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "simulation"), str(ROOT / "tests")]

from cases import ANSWER, pack  # noqa: E402
from outages import EXAMPLES, HIDDEN  # noqa: E402

ALL = {**EXAMPLES, **HIDDEN}


def place(name: str) -> Path:
    return ROOT / "environment/app/examples" / name if name in EXAMPLES else ROOT / "tests/outages" / f"{name}.zip"


def write(name: str, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        folder = target if name in EXAMPLES else Path(tmp)
        truth = ALL[name].write(folder, list(ALL).index(name))
        (folder / ANSWER).write_text(json.dumps(truth) + "\n")
        if folder != target:
            pack(folder, target)
    return name


def same(name: str) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        old, new = place(name), Path(tmp) / place(name).name
        write(name, new)
        if new.is_file():
            return filecmp.cmp(old, new, shallow=False)
        files = sorted(p.name for p in old.iterdir())
        return files == sorted(p.name for p in new.iterdir()) and not any(filecmp.cmpfiles(old, new, files, shallow=False)[1:])


if __name__ == "__main__":
    check, names = "--check" in sys.argv, [a for a in sys.argv[1:] if not a.startswith("-")] or list(ALL)
    with ProcessPoolExecutor() as pool:
        if check:
            verdicts = dict(zip(names, pool.map(same, names)))
            for name, ok in verdicts.items():
                print("same     " if ok else "DIFFERENT", name)
            sys.exit(not all(verdicts.values()))
        for name in names:
            if place(name).exists() and len(sys.argv) > 1:
                shutil.rmtree(place(name)) if place(name).is_dir() else place(name).unlink()
        todo = [n for n in names if not place(n).exists()]
        for name in pool.map(write, todo, [place(n) for n in todo]):
            print("written", name, flush=True)
