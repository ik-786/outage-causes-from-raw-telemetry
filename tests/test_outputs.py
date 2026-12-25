"""Verifier: runs /app/find_causes.py on 36 outages it has never seen.

The telemetry in tests/outages comes from a simulation of the systems
(simulation/ in the repository), and so does the truth in expected.json: every
hour was simulated again without each of the causes and with nothing but the
causes. Only the files of the case reach the program. All answers have to be
right (tests/check.py).
"""

import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cases import answer, unpack  # noqa: E402
from check import check  # noqa: E402

APP = Path(os.environ.get("APP_DIR", "/app"))
PROGRAM = APP / "find_causes.py"
TIME_LIMIT = 10  # s
JOBS = int(os.environ.get("VERIFIER_JOBS", "2"))
ENV = {**os.environ, **{f"{k}_NUM_THREADS": "1" for k in ("OMP", "OPENBLAS", "MKL")}}
OUTAGES = Path(os.environ.get("OUTAGES_DIR", HERE / "outages"))
HIDDEN = sorted(p.stem for p in OUTAGES.glob("*.zip"))


def grade(name: str, program: Path = PROGRAM, outages: Path = OUTAGES) -> str | None:
    """Runs the program on one outage and says what is wrong, if anything."""
    with tempfile.TemporaryDirectory(prefix="outage_") as tmp:
        folder, work = Path(tmp) / "case", Path(tmp) / "work"
        work.mkdir()
        unpack(outages / f"{name}.zip", folder)
        output = work / "causes.json"
        try:
            run = subprocess.run(
                [sys.executable, "-I", str(HERE / "sandbox.py"), str(program), str(folder), str(output)],
                capture_output=True,
                text=True,
                timeout=TIME_LIMIT,
                cwd=work,
                env=ENV,
            )
        except subprocess.TimeoutExpired:
            return f"find_causes.py took more than {TIME_LIMIT} s"
        if run.returncode:
            return f"find_causes.py exited with {run.returncode}: {run.stderr[-1500:]}"
        try:
            given = json.loads(output.read_text())
        except (OSError, ValueError) as e:
            return f"no valid JSON output: {e!r}"
        return check(given, answer(outages / f"{name}.zip"))


@pytest.fixture(scope="session")
def verdicts():
    if not PROGRAM.exists():
        pytest.fail("/app/find_causes.py does not exist")
    with ThreadPoolExecutor(JOBS) as pool:
        yield {name: pool.submit(grade, name) for name in HIDDEN}


@pytest.mark.parametrize("name", HIDDEN)
def test_outage(name, verdicts):
    problem = verdicts[name].result()
    assert problem is None, problem
