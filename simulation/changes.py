"""The twelve kinds of change, as rows for system.c, and the alarm. Times are seconds since the beginning of the hour."""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import numpy as np
import system as S

WARMUP = 300.0  # s that the simulation runs before the hour begins
WINDOW, STEP, SHARE = 120.0, 15.0, 0.10  # the alarm: a tenth of the requests of two minutes was bad
KINDS = (
    "slower_code",
    "more_calls",
    "errors",
    "leak",
    "smaller_pool",
    "colder_cache",
    "slower_disk",
    "blocked_table",
    "busy_host",
    "slower_network",
    "slower_partner",
    "more_traffic",
)
SPREAD = 64  # as in system.c


def reaches(where: str, at: float, instances: int) -> list[float]:
    """A release gets to the instances of a service one after the other. When?"""
    pace = random.Random(f"{where} {at}").uniform(8.0, 40.0)
    return [round(at + k * pace, 3) for k in range(instances)]


@dataclass
class Change:
    what: str
    where: str
    at: float
    until: float | None = None
    more: dict = field(default_factory=dict)

    def rows(self, c: S.Compiled) -> list[tuple]:
        """[(time, type, index, value)]"""
        start, end = (
            [],
            [],
        )  # what is set when it begins and what when it ends: type, index, value, and which instance, if a release brings it
        m, w, s = self.more, self.where, c.system
        whole = w in s.services  # or one instance
        service = w if whole else w.rsplit("-", 1)[0]
        instances = [c.instances.index(i) for i in (s.instances(w) if whole else [w] if w in c.instances else [])]
        ops = [c.op[service, o] for sv, o in c.ops if sv == service and m.get("op") in (None, o)]
        if self.what == "slower_code":
            for k, kind, j in (
                [(o * SPREAD + j, S.OP_CPU, j) for o in ops for j in range(len(instances))]
                if whole
                else [(i, S.INST_CPU, 0) for i in instances]
            ):
                start.append((kind, k, m["factor"], j)), end.append((kind, k, 1.0, j))
        elif self.what == "more_calls":
            for position, st in enumerate(s.services[service].ops[m["op"]]):
                if isinstance(st, (S.Call, S.Cached)) and f"{st.to}.{st.op}" == m["call"]:
                    k = c.step_of[service, m["op"], position]
                    for j in range(len(instances)):
                        start.append((S.COUNT, k * SPREAD + j, m["n"], j)), end.append((S.COUNT, k * SPREAD + j, st.n, j))
        elif self.what == "errors":
            for k, kind, j in (
                [(o * SPREAD + j, S.ERRORS, j) for o in ops for j in range(len(instances))]
                if whole
                else [(i, S.INST_ERRORS, 0) for i in instances]
            ):
                start.append((kind, k, m["share"], j)), end.append((kind, k, 0.0, j))
        elif self.what == "leak":
            for j, i in enumerate(instances):
                start.append((S.LEAK, i, m["kb"] * 1e3, j)), end.append((S.LEAK, i, 0.0, j))
        elif self.what == "smaller_pool":
            if "to" in m:
                k = c.links.index((w, m["to"]))
                (
                    start.append((S.CONNECTIONS, k, m["size"])),
                    end.append((S.CONNECTIONS, k, s.services[w].connections.get(m["to"], 1000))),
                )
            else:
                for i in instances:
                    start.append((S.WORKERS, i, m["size"])), end.append((S.WORKERS, i, s.services[w].workers))
        elif self.what == "colder_cache":
            k = c.stores.index(w)
            if m.get("flush"):
                start.append((S.FLUSH, k, 0.0))
            if "capacity" in m:
                start.append((S.CAPACITY, k, m["capacity"])), end.append((S.CAPACITY, k, s.services[w].capacity))
            for space, ttl in m.get("ttl", {}).items():
                j = c.spaces.index((w, space))
                start.append((S.TTL, j, ttl)), end.append((S.TTL, j, s.spaces[w, space][2]))
        elif self.what == "slower_disk":
            k = c.services.index(w)
            start.append((S.DISK, k, m["factor"])), end.append((S.DISK, k, 1.0))
        elif self.what == "blocked_table":
            k = c.tables.index((w, m["table"]))
            start.append((S.BLOCK, k, 1.0)), end.append((S.BLOCK, k, 0.0))
        elif self.what == "busy_host":
            k = c.hosts.index(w)
            start.append((S.BACKGROUND, k, m["threads"])), end.append((S.BACKGROUND, k, -m["threads"]))
        elif self.what == "slower_network":
            if w in c.hosts:
                k = c.hosts.index(w)
                for kind, value in ((S.DELAY, m.get("ms", 0.0) * 1e-3), (S.LOSS, m.get("loss", 0.0))):
                    if value:
                        start.append((kind, k, value)), end.append((kind, k, 0.0))
            else:  # "zone a - zone b"
                a, b = (c.zones.index(z) for z in w.split()[1::3])
                n = len(c.zones)
                for k in (a * n + b, b * n + a):
                    start.append((S.ZONE_DELAY, k, m["ms"] * 1e-3)), end.append((S.ZONE_DELAY, k, 0.0))
        elif self.what == "slower_partner":
            for k in ops:
                start.append((S.EXTERNAL, k, m["factor"])), end.append((S.EXTERNAL, k, 1.0))
        elif self.what == "more_traffic":
            k = c.endpoints.index(w)
            start.append((S.TRAFFIC, k, m["factor"] - 1)), end.append((S.TRAFFIC, k, 0.0))
        else:
            raise ValueError(self.what)
        if not start:
            raise ValueError(f"{self} changes nothing")
        when = [(self.at, start)] + ([(self.until, end)] if self.until is not None else [])
        return [(WARMUP + reaches(w, t, x[3] + 1)[-1] if len(x) > 3 else WARMUP + t, *x[:3]) for t, rows in when for x in rows]


def bad_share(r: S.Result) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Share of the requests of the last two minutes that failed or were too slow, per endpoint, every 15 s."""
    objective = np.array([v[3] for v in r.system.endpoints.values()])
    bad = (r.status != 0) | (r.latency > objective[r.endpoint])
    done = r.time + r.latency - WARMUP
    grid = np.arange(WINDOW, done.max() - 1.0, STEP)
    out = {}
    for k, name in enumerate(r.system.endpoints):
        mine = np.flatnonzero(r.endpoint == k)
        order = mine[np.argsort(done[mine], kind="stable")]
        total = np.concatenate([[0], np.cumsum(bad[order])])
        i, j = np.searchsorted(done[order], grid), np.searchsorted(done[order], grid - WINDOW)
        out[name] = (total[i] - total[j]) / np.maximum(i - j, 1)
    return grid, out


def alarm(r: S.Result) -> tuple[float, str, float] | None:
    """(time, endpoint, share) of the first alarm."""
    grid, share = bad_share(r)
    hits = [
        (float(grid[np.argmax(v >= SHARE)]), name, float(v[np.argmax(v >= SHARE)]))
        for name, v in share.items()
        if (v >= SHARE).any()
    ]
    if not hits:
        return None
    first = min(t for t, _, _ in hits)
    return max((h for h in hits if h[0] == first), key=lambda h: h[2])


def worst(r: S.Result) -> float:
    return max(v.max() for v in bad_share(r)[1].values())
