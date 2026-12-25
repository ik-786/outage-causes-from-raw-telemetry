"""Draws outages at random, proves them, and writes them in the format of the task.

    python dev/random_outages.py FOLDER FIRST COUNT [JOBS]     # FOLDER/r0001.zip, ... and the proofs in FOLDER/r0001.txt, ...

Nobody picks these by hand: systems, changes and strengths are drawn, and what the simulation does not confirm is drawn again.
None of the systems is one of the task's. One in ten has no cause, half have one, the rest two. The same number always gives the
same outage, so a number that nobody has used is a new test that nobody has seen.
"""

from __future__ import annotations

import json
import random
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "simulation"), str(ROOT / "tests"), str(ROOT / "dev")]

import system as S  # noqa: E402
from cases import ANSWER, pack  # noqa: E402
from changes import KINDS, WARMUP, Change, alarm, worst  # noqa: E402
from check_causes import LESS, MORE, proof  # noqa: E402
from domains import DOMAINS  # noqa: E402
from outages import LOGGED, Outage  # noqa: E402

Dial = Callable[[float], Change]  # a change as a function of its strength, 0 to 1
TRIES = 80  # more of them are of no use: another system is drawn
SHAPES = [[(0, 1.0)], [(0, 0.8), (60, 1.1)], [(0, 1.1), (60, 0.9)], [(0, 0.85), (35, 1.08), (60, 0.95)]]


def level(o: Outage, at: float) -> float:
    """The factor on all traffic at this time."""
    m = at / 60
    for (m0, f0), (m1, f1) in zip(o.load, o.load[1:]):
        if m0 <= m <= m1:
            return f0 + (f1 - f0) * (m - m0) / (m1 - m0)
    return o.load[-1][1]


def dial(r: random.Random, s: S.System, what: str, near: list[str]) -> Dial | None:
    """A change of this kind at or around one of these services."""
    kind = lambda k: [n for n in near if s.services[n].kind == k and n != "gateway"]  # noqa: E731
    up = lambda a, b: lambda x: float(f"{a * (b / a) ** x:.3g}")  # noqa: E731
    down = lambda a, b=1: lambda x: max(b, round(a * (b / a) ** x))  # noqa: E731
    apps, databases, callers = kind("service"), kind("database"), []
    for n, v in s.services.items():  # (caller, operation, step) of everything that asks one of them
        callers += [
            (n, op, st)
            for op, body in v.ops.items()
            for st in body
            if isinstance(st, (S.Call, S.Cached)) and st.to in near and n != "gateway"
        ]

    def make(where: str, **more) -> Dial:
        return lambda x: Change(
            what,
            where,
            0.0,
            None,
            {
                k: v(x) if callable(v) else {a: b(x) for a, b in v.items()} if isinstance(v, dict) else v
                for k, v in more.items()
            },
        )

    if what == "slower_code" and databases and (not apps or r.random() < 0.3):
        n = r.choice(databases)
        return make(n, op=r.choice([op for op in s.services[n].ops if op != "commit"]), factor=up(1.3, 25))
    if what == "slower_code" and apps:
        n = r.choice(apps)
        return make(n, factor=up(1.1, 6)) if r.random() < 0.6 else make(r.choice(s.instances(n)), factor=up(1.2, 10))
    if what == "more_calls" and callers:
        n, op, st = r.choice(callers)
        return make(
            n, op=op, call=f"{st.to}.{st.op}", n=lambda x: float(round((st.n + 1) * (max(8, 12 * st.n) / (st.n + 1)) ** x))
        )
    if what == "errors" and apps:
        n = r.choice(apps)
        return make(n, share=up(0.02, 0.7)) if r.random() < 0.6 else make(r.choice(s.instances(n)), share=up(0.1, 1.0))
    if what == "smaller_pool" and (apps or callers):
        if callers and (not apps or r.random() < 0.6):
            n, _, st = r.choice(callers)
            return make(n, to=st.to, size=down(s.services[n].connections[st.to] - 1))
        n = r.choice(apps)
        return make(n, size=down(s.services[n].workers - 1))
    if what == "colder_cache":
        spaces = sorted({(st.cache, st.space) for _, _, st in callers if isinstance(st, S.Cached)})
        if not spaces:
            return None
        n, space = r.choice(spaces)
        if r.random() < 0.6:
            return make(n, capacity=down(0.8 * s.services[n].capacity, 20))
        return make(n, ttl={space: up((s.spaces[n, space][2] or 900) * 0.6, 2.0)})
    if what == "slower_disk" and databases:
        return make(r.choice(databases), factor=up(1.15, 8))
    if what == "blocked_table":
        tables = [(db, t) for db, t in s.tables if db in near]
        if tables:
            db, table = r.choice(tables)
            return make(db, table=table)
    hosts = sorted({h for n in near for h in s.services[n].hosts if h and n != "gateway"})
    if what == "busy_host" and any(not h.startswith("mem") for h in hosts):
        return make(r.choice([h for h in hosts if not h.startswith("mem")]), threads=lambda x: round(40**x))
    if what == "slower_network" and hosts:
        u = r.random()
        if u < 0.3:
            return make("zone {} - zone {}".format(*sorted(r.sample(["a", "b", "c"], 2))), ms=up(1, 25))
        return make(r.choice(hosts), loss=up(0.002, 0.1)) if u < 0.6 else make(r.choice(hosts), ms=up(0.5, 25))
    if what == "slower_partner" and kind("external"):
        return make(r.choice(kind("external")), factor=up(1.15, 12))
    if what == "more_traffic":
        return make(
            r.choice([e for e, (_, op, _, _) in s.endpoints.items() if set(near) & reached(s, "gateway", op)]),
            factor=up(1.2, 5),
        )
    return None


def reached(s: S.System, service: str, op: str) -> set[str]:
    """Everything that this operation needs, directly or not."""
    out = {service}
    for st in s.services[service].ops[op]:
        if isinstance(st, S.Cached):
            out |= {st.cache, st.to}
        elif isinstance(st, S.Call):
            out |= reached(s, st.to, st.op)
    return out


def share(o: Outage, factor: float, *changes: Change) -> float:
    """The largest share of bad requests in seven minutes at a constant load with these changes."""
    x = S.Compiled(replace(o, load=[(0, factor)]).build())
    rows = [
        row for c in changes for row in replace(c, at=20.0, until=None if c.until is None else 20.0 + c.until - c.at).rows(x)
    ]
    try:
        r = x.run([(t - 200, *row) for t, *row in rows], start=WARMUP - 200, end=WARMUP + 240)
    except RuntimeError:  # millions of requests pile up
        return 1.0
    r.time += 200
    return worst(r)


def leak(r: random.Random, o: Outage, s: S.System, part: float) -> Change:
    """A leak that takes `part` of the free heap of a service in 20 to 45 minutes."""
    n = r.choice([n for n, v in s.services.items() if v.heap])
    v, result = s.services[n], o.run([], end=60.0)
    done = [k for k, x in enumerate(result.compiled.columns(n)) if x.startswith("ok ")]
    rate = sum(
        (x[-1, done].sum() - x[0, done].sum()) / (t[-1] - t[0]) for t, x in (result.samples[i] for i in s.instances(n))
    ) / len(v.hosts)
    return Change(
        "leak",
        n,
        round(r.uniform(180, 700), 1),
        None,
        {"kb": float(f"{part * (v.heap - v.live) * 1e3 / (rate * r.uniform(1200, 2700)):.3g}")},
    )


def one(r: random.Random, o: Outage, s: S.System) -> list[Change]:
    """A change that is enough. Nothing if none is found."""
    for _ in range(TRIES):
        what = r.choice(KINDS)
        if what == "leak":
            c = leak(r, o, s, 1.1)
            a = alarm(o.run([c]))
            if a and a[0] < 3300:
                return [c]
            continue
        f = dial(r, s, what, [n for n in s.services if n != "gateway"])
        at = round(r.uniform(900, 3000), 1)
        c = f and replace(f(r.uniform(0.3, 1)), at=at)
        if c and what in ("blocked_table", "slower_partner", "slower_network", "busy_host", "slower_disk") and r.random() < 0.2:
            c.until = round(at + r.uniform(40, 300), 1)
        if c and share(o, LESS * level(o, at), c) >= 0.2:
            return [c]
    return []


def two(r: random.Random, o: Outage, s: S.System) -> list[Change]:
    """Two changes, each about as strong as it can be without doing harm alone, that are too much together. Nothing if none
    are found."""
    for _ in range(TRIES):
        n = r.choice([n for n in s.services if n != "gateway"])
        below = {st.to for body in s.services[n].ops.values() for st in body if isinstance(st, (S.Call, S.Cached))}
        near = [n] if r.random() < 0.7 else [n, *sorted(below)]
        kinds = r.sample([k for k in KINDS if k not in ("leak", "blocked_table")], 2)
        if "errors" in kinds and "more_calls" not in kinds:  # nothing else makes errors worse
            continue
        dials = [dial(r, s, what, near) for what in kinds]
        times = [r.uniform(300, 1500), r.uniform(1700, 3000)]
        load = level(o, times[1])
        if (
            None in dials
            or len({(f(1.0).where, f(1.0).what) for f in dials}) < 2
            or share(o, LESS * load, *(f(1.0) for f in dials)) < 0.2
        ):
            continue
        found = []
        for f in dials:
            low, high = 0.0, 1.0
            if share(o, MORE * load, f(1.0)) < 0.03:
                low = 1.0
            elif share(o, MORE * load, f(0.0)) >= 0.03:
                break
            while high - low > 0.1 and low < 1.0:
                middle = (low + high) / 2
                low, high = (middle, high) if share(o, MORE * load, f(middle)) < 0.03 else (low, middle)
            found.append(f(low))
        if len(found) == 2 and share(o, LESS * load, *found) >= 0.2:
            r.shuffle(times)
            return sorted((replace(c, at=round(t, 1)) for c, t in zip(found, times)), key=lambda c: c.at)
    return []


def same_place(a: str, b: str) -> bool:
    return a == b or a.startswith(b + "-") or b.startswith(a + "-")


def others(r: random.Random, o: Outage, s: S.System) -> list[Change] | None:
    """Changes that do no harm, not even all of them together with all but one of the causes. Many of them come within
    seconds or minutes of the last cause, or shortly before the alarm if that takes long. o may have some already. None if
    there are not enough of them."""
    out, total, first = list(o.others), r.randint(8, 12), alarm(o.run())[0]
    late = max([c.at for c in o.causes if c.what != "leak"], default=0.0)
    late = late if first - late < 600 else first - 60
    enough = [[x for x in o.causes if x is not c] for c in o.causes] or [[]]
    # without a cause the traffic alone is too much: so with a little less of it
    top = MORE * max(level(o, t) for t in (late, first, first + 200)) if o.causes else 0.9 * level(o, first)
    limit = max(0.03, 0.005 + max(share(o, top, *part, *out) for part in enough))
    for _ in range(2 * TRIES):
        if len(out) + len(o.causes) >= total:
            return out
        what = r.choice(KINDS)
        if what == "leak":
            c = leak(r, o, s, r.uniform(0.25, 0.5))
        else:
            f = dial(r, s, what, [n for n in s.services if n != "gateway"])
            u = r.random()
            at = round(
                late + r.uniform(-20, 20) if u < 0.3 else late + r.uniform(-240, 45) if u < 0.5 else r.uniform(150, late), 1
            )
            if f is None:
                continue
            # what a release brings is not taken back before it has reached all instances
            c = replace(
                f(r.uniform(0.1, 0.8)),
                at=at,
                until=round(at + r.uniform(240 if what in ("slower_code", "more_calls", "errors") else 60, 900), 1)
                if r.random() < 0.25
                else None,
            )
        if any(x.what == c.what and same_place(x.where, c.where) for x in o.causes + out):
            continue
        if all(share(o, top, *part, *out, c) < limit for part in enough):
            out.append(c)
    return out if len(out) + len(o.causes) >= total else None


def draw(number: int, causes: int | None = None) -> tuple[Outage, list[str]]:
    """The outage with this number, and the lines of its proof."""
    r = random.Random(f"outage {number}")
    u = r.random()
    causes = (0 if u < 0.1 else 1 if u < 0.55 else 2) if causes is None else causes
    while True:
        o = Outage(r.choice(list(DOMAINS)), 1000 + number, [], load=r.choice(SHAPES), busy=round(r.uniform(0.42, 0.55), 2))
        s = o.build()
        apps, databases = ([n for n, v in s.services.items() if v.kind == k] for k in ("service", "database"))
        if not causes:
            top = r.uniform(1.8, 2.6)
            o = replace(o, load=[(0, 1.0), (15, 1.05), (45, round(top, 2)), (60, round(1.15 * top, 2))])
            first = alarm(o.run([]))
            if first is None or not 1500 < first[0] < 3400:
                continue
        else:
            o = replace(o, causes=one(r, o, s) if causes == 1 else two(r, o, s))
            first = alarm(o.run()) if o.causes else None
            if first is None:
                continue
        for _ in range(4):
            log = [
                (round(r.uniform(100, first[0]), 1), r.choice(["release", "release", "config"]), r.choice(apps))
                for _ in range(r.randint(1, 3))
            ]
            harmless = others(r, o, s)
            if harmless is None:
                break
            ready, text = replace(o, others=harmless, log=log), []
            releases = [c.where for c in ready.changes if LOGGED.get(c.what) == "release" and c.where not in databases] + [
                e[2] for e in log if e[1] == "release"
            ]
            if releases and r.random() < 0.35:
                ready = replace(ready, forgotten=r.choice(releases))
            for ok, line in proof(ready, (LESS, 1.0), (MORE, 1.0)):
                text.append(line)
                if not ok:
                    break
            else:
                return ready, text


def write(number: int, folder: Path) -> tuple[int, Outage]:
    o, text = draw(number)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        truth = o.write(Path(tmp), number)
        (Path(tmp) / ANSWER).write_text(json.dumps(truth) + "\n")
        pack(Path(tmp), folder / f"r{number:04d}.zip")
    (folder / f"r{number:04d}.txt").write_text("\n".join([str(o), *text]) + "\n")
    return number, o


if __name__ == "__main__":
    place, begin, count = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
    numbers = [n for n in range(begin, begin + count) if not (place / f"r{n:04d}.txt").exists()]
    with ProcessPoolExecutor(int(sys.argv[4]) if len(sys.argv) > 4 else None) as pool:
        for n, o in pool.map(write, numbers, [place] * len(numbers)):
            print(
                f"r{n:04d}  {o.domain:8s}",
                " + ".join(f"{c.what} {c.where} {c.more} at {c.at:.0f} s" for c in o.causes) or "no cause",
                flush=True,
            )
