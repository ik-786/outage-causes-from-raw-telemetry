"""How far do the usual rules of thumb get? Each looks at the telemetry of an outage and accuses one component.

    python dev/rules_of_thumb.py [FOLDER]     # tests/outages if nothing else is given

A rule is right if it accuses a component that is among the causes: the service or one of its instances, or the host, database,
partner or endpoint. What happened there and since when is not asked, and of two causes one is enough.
"""

from __future__ import annotations

import sys
import tempfile
import warnings
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "solution"), str(ROOT / "tests")]

from cases import answer, unpack  # noqa: E402
from find_causes import CELL, Case  # noqa: E402

CALM = slice(0, 20)  # the first five minutes


def per_component(c: Case, kind: str) -> dict[str, np.ndarray]:
    """Sum over all instances and operations, per cell."""
    out = {}
    for s, names in c.instances.items():
        ops = c.targets[names[0]].d["requests"]
        out[s] = sum(c.targets[i].count("requests", op, kind) for i in names for op in ops)
    return out


def rises(c: Case) -> dict[str, np.ndarray]:
    """Mean time of a request over what it was in the first five minutes."""
    n = {s: a + b for (s, a), b in zip(per_component(c, "ok").items(), per_component(c, "failed").values())}
    mean = {s: ms / np.maximum(n[s], 1) for s, ms in per_component(c, "ms").items() if s != "gateway"}
    return {s: x / max(np.nanmean(x[CALM]), 1e-6) for s, x in mean.items()}


def last_in_the_log(c: Case, end: int) -> str:
    return max((e for e in c.log if e["time"] <= c.alarm["time"]), key=lambda e: e["time"])["component"]


def most_errors(c: Case, end: int) -> str:
    ok, failed = per_component(c, "ok"), per_component(c, "failed")
    late = slice(end - 8, end)
    share = {s: np.nansum(failed[s][late]) / max(np.nansum(failed[s][late] + ok[s][late]), 1) for s in ok if s != "gateway"}
    return max(share, key=share.get)


def slower_than_ever(c: Case, end: int) -> str:
    rise = {s: np.nanmean(x[end - 8 : end]) for s, x in rises(c).items()}
    return max(rise, key=rise.get)


def first_to_get_slower(c: Case, end: int) -> str:
    first = {s: next((k for k in range(20, end) if np.nanmean(x[k : k + 3]) > 1.5), end) for s, x in rises(c).items()}
    return min(first, key=first.get)


def busiest_host(c: Case, end: int) -> str:
    load = {h: np.nanmean(c.targets[h].count("cpu_ms")[end - 8 : end]) / v["cores"] for h, v in c.inventory["hosts"].items()}
    return max(load, key=load.get)


def follow_the_slow_requests(c: Case, end: int) -> str:
    """From the requests that set off the alarm always down to the call that took longest, as in a trace viewer."""
    last, votes = c.inventory["endpoints"][c.alarm["endpoint"]], {}
    for k in np.flatnonzero(c.server & (c.parent < 0)).tolist():
        if c.operation[k] != last["operation"] or not end - 8 <= (c.start[k] + c.duration[k]) / CELL < end:
            continue
        if c.status[k] == "ok" and c.duration[k] * 1000 <= last["objective_ms"]:
            continue
        name, at = "gateway", k
        while c.children[at]:
            below = max(c.children[at], key=lambda q: c.duration[q])
            if c.server[at] and c.duration[below] < 0.5 * c.duration[at]:
                break
            name, at = c.operation[below].split(".")[0], below
        votes[name] = votes.get(name, 0) + 1
    return max(votes, key=votes.get, default="gateway")


RULES = {
    "the last entry in the log before the alarm": last_in_the_log,
    "the component with the most errors": most_errors,
    "the component that got slower than all others": slower_than_ever,
    "the first component that got slower": first_to_get_slower,
    "the busiest host": busiest_host,
    "in the traces of the bad requests down to the slowest call": follow_the_slow_requests,
}


def guilty(c: Case, accused: str, causes: list[dict]) -> bool:
    names = {accused, *c.instances.get(accused, [])} | {c.host_of.get(i, "") for i in c.instances.get(accused, [])}
    return any(x["where"] in names for x in causes)


def main():
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tests" / "outages"
    files = sorted(folder.glob("*.zip"))
    right = {r: [] for r in RULES}
    for file in files:
        with tempfile.TemporaryDirectory() as tmp:
            unpack(file, Path(tmp))
            c = Case(Path(tmp))
        for r, rule in RULES.items():
            if guilty(c, rule(c, int(c.alarm["time"] // CELL)), answer(file)["causes"]):
                right[r].append(file.stem)
    print(f"| rule | names a cause in ... of {len(files)} outages |\n|---|---|")
    for r, hits in right.items():
        print(f"| {r} | {len(hits)} ({' '.join(h.split('_')[-1] for h in hits)}) |")


if __name__ == "__main__":
    warnings.filterwarnings("ignore", "Mean of empty slice")  # a missing scrape is an empty cell
    main()
