"""Finds out which changes caused an outage.

Symptoms travel through a system, parameters do not: whatever breaks, the CPU time that a request of one service needs,
the calls it makes, the hits of a cache or the time of a disk read stay what they are, unless somebody or something changed
exactly them. So

1. what the telemetry leaves out is worked out first: where the instances are now, from their clocks (`Case._homes`); the
   releases that nobody wrote down, from counters that begin again at zero (`Measured._releases`); and what the service
   without spans calls, from what the others did not call (`Measured._calls_in_the_dark`);
2. the parameters of every component are measured over the whole hour, in a way that does not depend on how busy it is, and
   every step in one of them is a change (`Measured`, `network`). CPU time is known for whole hosts only: who used it follows
   from the requests of all instances on the host and from the time that a request is busy with itself (`Processors`);
3. a layered queueing model of the system, set up with the parameters from the beginning of the hour, says how much traffic
   the system would stand if nothing but some of these changes had happened (`Model`). The causes are the smallest set with
   which it does not stand the traffic there was (`decide`).
"""

from __future__ import annotations

import csv
import gzip
import json
import sys
import warnings
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from scipy.optimize import linear_sum_assignment, nnls
from scipy.special import gammaincc, ndtri

CELL = 15.0  # s


# ---- reading -----------------------------------------------------------------------------------------------------------


class Target:
    """The series of a host or an instance on a common grid of 15 s."""

    def __init__(self, d: dict, edges: np.ndarray):
        self.t, self.d, self.edges = np.array(d["time"]), d, edges
        self.restart = np.zeros(len(self.t) - 1, bool)
        for x in self._counters(d):
            self.restart |= np.diff(x) < 0
        middle = (edges[1:] + edges[:-1]) / 2
        k = np.clip(np.searchsorted(self.t, middle), 1, len(self.t) - 1)
        self.seen = (self.t[k] - self.t[k - 1] < 2.6 * CELL) & (middle > self.t[0] - CELL / 2) & (edges[1:] < self.t[-1] + 1)
        self.restarts = [self._moment(int(k)) for k in np.flatnonzero(self.restart)]

    def _moment(self, k: int) -> float:
        """The counters began again at zero after scrape k. When? As long before the next scrape as it takes to count so far."""
        done = sum(np.array(q["ok"], float) + q["failed"] for q in self.d["requests"].values())
        near = [j for j in range(max(0, k - 8), min(len(self.restart), k + 9)) if not self.restart[j]]
        rate = np.median([(done[j + 1] - done[j]) / (self.t[j + 1] - self.t[j]) for j in near]) if near else 0.0
        return float(np.clip(self.t[k + 1] - done[k + 1] / max(rate, 1e-9), self.t[k], self.t[k + 1]))

    def _counters(self, d):
        for k, v in d.items():
            if isinstance(v, dict):
                yield from self._counters(v)
            elif k not in (
                "target",
                "time",
                "workers_busy",
                "open",
                "threads_running",
                "heap_live_mb",
                "waiting_for_rows",
                "items",
            ):
                yield np.array(v, float)

    def count(self, *path) -> np.ndarray:
        """Increase per cell. After a restart a counter begins again at zero; that interval gets the rate of the next one."""
        x = self.d
        for p in path:
            x = x[p]
        x = np.array(x, float)
        step, dt = np.diff(x), np.diff(self.t)
        for k in np.flatnonzero(self.restart)[::-1]:
            step[k] = step[k + 1] / dt[k + 1] * dt[k] if k + 1 < len(step) else 0.0
        total = np.concatenate([[0.0], np.cumsum(step)])
        ends = np.interp(self.edges, self.t, total)
        out = np.diff(ends)
        if self.t[0] > self.edges[0]:  # the first scrape comes some seconds after the beginning
            out[0] *= CELL / max(self.edges[1] - self.t[0], 1.0)
        return np.where(self.seen, np.maximum(out, 0.0), np.nan)

    def gauge(self, *path) -> np.ndarray:
        x = self.d
        for p in path:
            x = x[p]
        x, out = np.array(x, float), np.full(len(self.edges) - 1, np.nan)
        out[np.clip(((self.t - self.edges[0]) // CELL).astype(int), 0, len(out) - 1)] = x
        return out


class Case:
    def __init__(self, folder: Path):
        self.inventory = json.loads((folder / "system.json").read_text())
        self.alarm = json.loads((folder / "alarm.json").read_text())
        with open(folder / "changes.csv") as f:
            self.log = [{**r, "time": float(r["time"])} for r in csv.DictReader(f)]
        with gzip.open(folder / "metrics.jsonl.gz", "rt") as f:
            entries = [json.loads(line) for line in f]
        end = max(e["time"][-1] for e in entries)
        self.edges = np.arange(0.0, end + CELL / 2, CELL)
        self.n = len(self.edges) - 1
        self.targets = {e["target"]: Target(e, self.edges) for e in entries}
        with gzip.open(folder / "spans.csv.gz", "rt") as f:
            rows = list(csv.reader(f))[1:]
        inv = self.inventory
        self.host_of = {i: h for v in inv["services"].values() for i, h in v["instances"].items()}
        self.host_of |= {n: v["host"] for kind in ("databases", "caches") for n, v in inv[kind].items()}
        self.instances = {s: list(v["instances"]) for s, v in inv["services"].items()} | {
            s: [s] for kind in ("databases", "caches") for s in inv[kind]
        }
        self.service_of = {i: s for s, names in self.instances.items() for i in names}
        self._spans(rows)
        self._homes()

    def _spans(self, rows):
        number, col = {r[1]: k for k, r in enumerate(rows)}, list(zip(*rows))
        self.instance, self.operation, self.status = col[3], col[5], np.array(col[8])
        self.server = np.array([k == "server" for k in col[4]])
        self.start, self.duration = np.array(col[6], float) / 1000, np.array(col[7], float) / 1000
        self.parent = np.array([number.get(p, -1) for p in col[2]])
        self.children = [[] for _ in rows]
        for k, p in enumerate(self.parent.tolist()):
            if p >= 0:
                self.children[p].append(k)
        self.by_operation, seen = {}, set(self.instance)
        for k in np.flatnonzero(self.server).tolist():
            self.by_operation.setdefault(self.operation[k], []).append(k)
        # one service writes no spans: the calls that it makes hang on the calls to it
        self.dark, self.calls_to_dark = (
            next((s for s in self.inventory["services"] if not seen & set(self.instances[s])), ""),
            {},
        )
        for k in np.flatnonzero(~self.server).tolist():
            if self.operation[k].split(".")[0] == self.dark:
                self.calls_to_dark.setdefault(self.operation[k], []).append(k)

    def _homes(self):
        """The inventory is a week old. Where an instance is now, its clock says: all instances of a host have the same
        one, no two hosts do. A call shows how far two clocks are apart, because its request does not begin before it is
        sent, nor its answer come before it is ready."""
        names, between = sorted(set(self.instance)), {}
        for k in np.flatnonzero(self.server & (self.parent >= 0)).tolist():
            p = int(self.parent[k])
            if self.status[p] != "timeout" and self.operation[p] == self.operation[k]:
                pair, ahead = (names.index(self.instance[p]), names.index(self.instance[k])), self.start[k] - self.start[p]
                low, high = between.get(pair, (-np.inf, np.inf))
                between[pair] = max(low, ahead + self.duration[k] - self.duration[p]), min(high, ahead)
        rows, right = np.zeros((len(between), len(names))), np.zeros(len(between))
        for row, ((i, j), (low, high)) in enumerate(between.items()):
            weight = 1 / (high - low + 2e-4)
            rows[row, [i, j]], right[row] = (-weight, weight), weight * (low + high) / 2
        clock = np.linalg.lstsq(rows, right, rcond=None)[0]
        self.clock = dict(zip(names, clock - clock.mean()))  # s
        order = np.argsort(clock)
        groups = np.split(order, np.flatnonzero(np.diff(clock[order]) > 0.0025) + 1)
        hosts = list(self.inventory["hosts"])
        agree = np.array([[sum(self.host_of[names[i]] == h for i in g) for h in hosts] for g in groups])
        for k, h in zip(*linear_sum_assignment(-agree)):  # most of them are still where they were
            if agree[k, h]:
                self.host_of |= {names[i]: hosts[h] for i in groups[k]}


# ---- finding steps -----------------------------------------------------------------------------------------------------


class Step(NamedTuple):
    cell: int  # the first one that is (partly) after it
    before: float
    after: float
    time: float
    end: int  # first cell after the next step


def steps(
    y: np.ndarray, w: np.ndarray, least: float = 0.08, score: float = 30.0, short: int = 2, floor: float = 0.0
) -> list[Step]:
    """Where the level of a noisy series jumps. w: how much each value counts."""
    use = np.flatnonzero(np.isfinite(y) & (w > 0))
    if len(use) < 2 * short:
        return []
    v, g = y[use], w[use]
    d = np.diff(v) ** 2 / (1 / g[1:] + 1 / g[:-1])
    noise = max(np.median(d) / 0.455, np.mean(np.sort(d)[: max(1, int(0.8 * len(d)))]) / 0.5, floor, 1e-12)
    a, b = np.concatenate([[0.0], np.cumsum(g)]), np.concatenate([[0.0], np.cumsum(g * v)])
    cuts = [0, len(v)]

    def split(i, j):
        if j - i < 2 * short:
            return
        k = np.arange(i + short, j - short + 1)
        w1, w2 = a[k] - a[i], a[j] - a[k]
        m1, m2 = (b[k] - b[i]) / w1, (b[j] - b[k]) / w2
        gain = (m1 - m2) ** 2 * w1 * w2 / (w1 + w2) / noise
        best = int(np.argmax(gain))
        if gain[best] < score:
            return
        c = int(k[best])
        cuts.append(c)
        split(i, c)
        split(c, j)

    split(0, len(v))
    while True:  # drop steps that are too small
        cuts.sort()
        level = [(b[j] - b[i]) / (a[j] - a[i]) for i, j in zip(cuts, cuts[1:])]
        size = [abs(q - p) / max(abs(p), abs(q), 1e-9) for p, q in zip(level, level[1:])]
        if not size or min(size) >= least:
            break
        cuts.pop(1 + int(np.argmin(size)))
    out = []  # a change in the middle of a cell looks like two steps
    for k, c in enumerate(cuts[1:-1]):
        if out and c - out[-1][1] <= 3 and (level[k + 1] - level[k]) * (out[-1][3] - out[-1][2]) > 0:
            out[-1] = out[-1][0], c, out[-1][2], level[k + 1]
        else:
            out.append((c, c, level[k], level[k + 1]))
    found = []
    for k, (i, j, before, after) in enumerate(out):
        i, j = (
            max(i - 1, 0),
            min(j + 1, len(v)),
        )  # the time at which a sudden change would have had the same effect on these cells
        part = np.clip((v[i:j] - before) / (after - before), 0, 1)
        time = CELL * (use[j - 1] + 1 - float((part * np.diff(np.append(use[i:j], use[j - 1] + 1))).sum()))
        stop = int(use[out[k + 1][0]]) if k + 1 < len(out) else len(y)
        found.append(Step(int(time // CELL), before, after, time, stop))
    return found


def rises(found: list[Step]) -> list[tuple[Step, float]]:
    """The steps up, and when each was over: when the level was back near where it had been."""
    out = []
    for k, x in enumerate(found):
        if x.after > x.before:
            out.append((x, next((y.time for y in found[k + 1 :] if y.after < x.before + 0.35 * (x.after - x.before)), np.inf)))
    return out


# ---- the parameters of the components ----------------------------------------------------------------------------------


class Change:
    def __init__(self, what: str, where: str, since: float, before: float, after: float, until: float = np.inf, **more):
        self.what, self.where, self.since, self.before, self.after, self.until, self.more = (
            what,
            where,
            since,
            before,
            after,
            until,
            more,
        )

    def __repr__(self):
        end = f" until {self.until:.0f}" if self.until < np.inf else ""
        return f"{self.what} {self.where} since {self.since:.0f}{end}: {self.before:.4g} -> {self.after:.4g} {self.more or ''}"


class Release(NamedTuple):
    """A release gets to the instances of a service one after the other."""

    where: str
    service: str
    since: float
    reached: dict[int, float]  # number of the instance -> when it got there
    part: np.ndarray  # [instance, cell]: share of the cell in which the instance had it, and not yet the next one
    before: np.ndarray  # [instance, cell]: the time between the release before and this one
    after: np.ndarray


class Measured:
    """What every component is like at the beginning of the hour, and what changed."""

    def __init__(self, case: Case):
        self.case = c = case
        inv = c.inventory
        self.changes: list[Change] = []
        self.requests, self.failed, self.ms = {}, {}, {}
        self.cpu_ms, self.reads = {}, {}  # of every operation or statement; see Processors
        for s, names in c.instances.items():
            ops = (
                list(inv["services"][s]["operations"])
                if s in inv["services"]
                else [*inv["databases"][s]["statements"], "commit"]
                if s in inv["databases"]
                else ["get", "set"]
            )
            for op in ops:
                ok, bad, ms = (np.array([c.targets[i].count("requests", op, k) for i in names]) for k in ("ok", "failed", "ms"))
                self.requests[s, op], self.failed[s, op], self.ms[s, op] = ok + bad, bad, ms
        self.ops_of = {s: [op for q, op in self.requests if q == s] for s in c.instances}
        self.time = (c.edges[1:] + c.edges[:-1]) / 2
        self.alarm_cell = int(c.alarm["time"] // CELL)
        self.releases = self._releases()

    def at(self, cell: int) -> float:
        return float(self.case.edges[cell])

    def _releases(self) -> list[Release]:
        """From the log, and from the counters of the instances, which begin again at zero when the release gets there."""
        c, found, left = self.case, [], {i: list(t.restarts) for i, t in self.case.targets.items()}
        for e in c.log:
            if e["type"] == "release":
                s = c.service_of.get(e["component"], e["component"])
                reached = {}
                for k, i in enumerate(c.instances[s]):
                    if e["component"] in (s, i):
                        again = next((t for t in left[i] if e["time"] - 2 <= t <= e["time"] + 330), None)
                        if again is not None:
                            left[i].remove(again)
                            reached[k] = again
                if reached:
                    found.append((e["component"], s, reached))
        for s in c.inventory["services"]:  # and those that nobody wrote down
            again = sorted((t, k) for k, i in enumerate(c.instances[s]) for t in left[i])
            while again:
                reached = {}
                for t, k in again:
                    if t < again[0][0] + 270:
                        reached.setdefault(k, t)
                again = [(t, k) for t, k in again if reached.get(k) != t]
                found.append((s if len(reached) > 1 else c.instances[s][min(reached)], s, reached))
        out = []
        for where, s, reached in found:
            part, before, after = (np.zeros((len(c.instances[s]), c.n)) for _ in range(3))
            for k, t in reached.items():
                others = [r[k] for _, q, r in found if q == s and k in r and r is not reached]
                last, following = (
                    max((x for x in others if x < t), default=-1.0),
                    min((x for x in others if x > t), default=np.inf),
                )
                part[k] = np.clip((np.minimum(c.edges[1:], following) - np.maximum(c.edges[:-1], t)) / CELL, 0, 1)
                before[k] = (c.edges[1:] <= t) & (c.edges[:-1] >= last)
                after[k] = (c.edges[:-1] >= t) & (c.edges[1:] <= following)
            out.append(Release(where, s, min(reached.values()), reached, part, before > 0, after > 0))
        return sorted(out, key=lambda r: r.since)

    # -- caches

    def misses(self):
        c, inv = self.case, self.case.inventory
        self.miss, self.cached = {}, {}  # cached: operation -> (cache, kind of item, called operation)
        for s, v in inv["services"].items():
            for op, calls in v["operations"].items():
                for q in calls:
                    if "unless_in_cache" in q:
                        self.cached.setdefault((s, op), []).append((*q["unless_in_cache"].split("/"), q["call"]))
        for name in inv["caches"]:
            gets, hits = c.targets[name].count("gets"), c.targets[name].count("hits")
            miss = 1 - hits / np.maximum(gets, 1)
            found = steps(miss, gets, least=0.12, score=40.0, short=1)
            self.miss[name] = found[0].before if found else float(np.nansum(gets - hits) / max(np.nansum(gets), 1))
            for x, until in rises(found):
                if x.after > x.before + 0.01:  # at its worst, because a cache that was only emptied fills up again
                    self.changes.append(
                        Change(
                            "colder_cache",
                            name,
                            x.time,
                            x.before,
                            max(x.after, float(np.nanmax(miss[x.cell : x.cell + 4]))),
                            until,
                        )
                    )

    # -- calls per request, from the traces: a request that went well has made every call once, and maybe some twice

    def calls_per_request(self):
        c = self.case
        self.made = {}  # (operation, called operation) -> calls per request
        for parent, spans in {**c.by_operation, **c.calls_to_dark}.items():
            spans, s = [k for k in spans if c.status[k] == "ok"], parent.split(".")[0]
            if not spans:
                continue
            place = {i: k for k, i in enumerate(c.instances[s])}
            inst, when = np.array([place.get(c.instance[k], 0) for k in spans]), np.array([c.start[k] for k in spans])
            releases = [r for r in self.releases if r.where == s]
            begin = np.array(
                [[r.reached.get(k, np.inf) for k in range(len(place))] for r in releases] + [[np.inf] * len(place)]
            )
            over = begin
            if s == c.dark:  # which instance it was the traces do not say
                over = np.repeat([[max(r.reached.values())] for r in releases] + [[np.inf]], len(place), axis=1)
                begin = np.repeat(begin.min(axis=1, keepdims=True), len(place), axis=1)
            for t in sorted({c.operation[q] for k in spans for q in c.children[k]}):
                n = np.array([sum(c.operation[q] == t and c.status[q] == "ok" for q in c.children[k]) for k in spans], float)
                old = n[(when < begin.min(axis=0)[inst]) & (when < self._colder(parent, t) - 15)]
                now, last = old if len(old) else n, None
                self.made[parent, t] = float(now.mean())
                for j, r in enumerate(releases):
                    then = n[(when > over[j][inst] + 0.5) & (when < np.min(begin[j + 1 :], axis=0)[inst])]
                    if len(then) < 3:
                        continue
                    error = np.sqrt(
                        max(now.var(), 0.01 * now.mean() ** 2) / len(now) + max(then.var(), 0.01 * then.mean() ** 2) / len(then)
                    )
                    last = self._more_often(r, parent, t, float(now.mean()), float(then.mean()), error, last)
                    now = then
        if c.dark:
            self._calls_in_the_dark()

    def _colder(self, parent: str, t: str) -> float:
        """Since when does this call have to be made more often, because the cache in front of it knows less?"""
        caches = [cache for cache, _, call in self.cached.get(tuple(parent.split(".", 1)), []) if call == t]
        return min((x.since for x in self.changes if x.what == "colder_cache" and x.where in caches), default=np.inf)

    def _more_often(
        self, r: Release, parent: str, t: str, now: float, then: float, error: float, last: Change | None
    ) -> Change | None:
        """Does the operation make this call more often since the release? Or, if it did since the last one, no more?
        Returns what is the case after it."""
        if then > 1.25 * now + 0.05 and then - now > 4 * error:
            last = Change("more_calls", r.where, r.since, now, then, operation=parent, call=t)
            self.changes.append(last)
        elif last and then < last.before + 0.35 * (last.after - last.before):
            last.until, last = r.since, None
        return last

    def _calls_in_the_dark(self):
        """What the service without spans asks databases, caches and partners for is in no trace: it is what they were
        asked, less what others asked."""
        c, s = self.case, self.case.dark
        body, known = self.case.inventory["services"][s]["operations"], dict(self.made)
        n = {op: (self.requests[s, op] - 0.5 * self.failed[s, op]).sum(axis=0) for op in body}
        releases = [r for r in self.releases if r.where == s]
        for to in sorted(
            {q["call"].split(".")[0] for calls in body.values() for q in calls if "call" in q} - set(c.inventory["services"])
        ):
            made = sum(c.targets[i].count("calls", to, "ok") for i in c.instances[s])
            mine = sorted({q["call"] for calls in body.values() for q in calls if q.get("call", "").startswith(to + ".")})
            if to in c.inventory["partners"]:
                each = {t: made / len(mine) for t in mine}
            else:
                each = {
                    t: self.requests[to, t.split(".", 1)[1]][0]
                    - sum(x * self.requests[tuple(p.split(".", 1))].sum(axis=0) for (p, q), x in known.items() if q == t)
                    for t in mine
                }
                commits = sum(n[op] for op, calls in body.items() if any(q.get("commit") == to for q in calls))
                every = sum(np.maximum(x, 0) for x in each.values())  # with those that were given up, and made again
                each = {t: np.maximum(x, 0) * np.clip((made - commits) / np.maximum(every, 1), 0, 1.2) for t, x in each.items()}
            for t, x in each.items():
                users = [op for op, calls in body.items() if any(q.get("call") == t for q in calls)]
                asked, seen = np.array([n[op] for op in users]), np.isfinite(x) & np.isfinite(sum(n[op] for op in users))
                first = min(
                    [
                        self.at(self.alarm_cell),
                        *(r.since for r in releases),
                        *(self._colder(f"{s}.{op}", t) - 15 for op in users),
                    ]
                )
                early = seen & (np.arange(c.n) < max(4, int(first // CELL)))
                now, last = costs(asked[:, early], x[early]), dict.fromkeys(users)
                self.made |= {(f"{s}.{op}", t): float(y) for op, y in zip(users, now)}
                for r in releases:
                    late = seen & r.after[list(r.reached)].all(axis=0)
                    if late.sum() < 2 or not (asked[:, late].sum() and now.any()):
                        continue
                    then = now * x[late].sum() / (now @ asked[:, late].sum(axis=1))
                    if len(users) > 1 and late.sum() > 8:  # which of them is it?
                        then = costs(asked[:, late], x[late], np.maximum(now, 1e-3), np.full(len(users), 0.5))
                    for op, a, b in zip(users, now, then):
                        last[op] = self._more_often(r, f"{s}.{op}", t, float(a), float(b), 0.03 * a, last[op])
                    now = then

    def keys_per_request(self):
        """How many keys does an operation ask a cache for? Calls to the cache = asked for + written after a miss."""
        c, inv = self.case, self.case.inventory
        self.gets = {}
        for s, v in inv["services"].items():
            for name in inv["caches"]:
                mine = [
                    op
                    for op, calls in v["operations"].items()
                    if any(q.get("unless_in_cache", q.get("call", "")).replace("/", ".").startswith(name + ".") for q in calls)
                ]
                if not mine:
                    continue
                calls = np.array(
                    [sum(c.targets[i].count("calls", name, k) for k in ("ok", "failed", "timeout")) for i in c.instances[s]]
                )
                n = np.array([self.requests[s, op] - 0.5 * self.failed[s, op] for op in mine])
                early = np.isfinite(calls) & np.isfinite(n).all(axis=0)
                first = min(
                    [ch.since for ch in self.changes if ch.what == "more_calls" and ch.where == s] + [self.at(self.alarm_cell)]
                )
                early[:, max(4, int(first // CELL)) :] = False
                fills = [
                    sum(self.made.get((f"{s}.{op}", t), 0.0) for cache, _, t in self.cached.get((s, op), []) if cache == name)
                    for op in mine
                ]
                seen = np.array([self._keys_seen(s, op, name, first) for op in mine])
                seen[:, 0] += fills * (seen[:, 0] > 0)
                per = costs(n[:, early], calls[early], *seen.T) if early.any() else np.ones(len(mine))
                for op, x, written in zip(mine, per, fills):
                    x = max(x - written, written, 0.5)
                    self.gets[s, op, name] = round(x) if abs(round(x) - x) < 0.12 * x + 0.05 else x

    def _keys_seen(self, s: str, op: str, name: str, until: float) -> tuple[float, float]:
        """Calls after a miss are in the traces. So once the cache knows less, they show how many keys the operation asks for.
        Returns the number and its relative error."""
        c, wanted = self.case, {t for cache, _, t in self.cached.get((s, op), []) if cache == name}
        gets, hits = c.targets[name].count("gets"), c.targets[name].count("hits")
        for x in (x for x in self.changes if (x.what, x.where) == ("colder_cache", name)):
            end = min(x.until, until)
            cells = (c.edges[:-1] > x.since + CELL) & (c.edges[1:] < end) & np.isfinite(gets) & np.isfinite(hits)
            missed = 1 - hits[cells].sum() / max(gets[cells].sum(), 1)
            spans = [
                k for k in c.by_operation.get(f"{s}.{op}", []) if c.status[k] == "ok" and x.since + CELL < c.start[k] < end
            ]
            if missed > 0.3 and len(spans) > 20:
                asked = np.mean([sum(c.operation[q] in wanted for q in c.children[k]) for k in spans]) / missed
                return float(asked), 0.1 / missed
        return 0.0, np.nan

    def cached_calls(self):
        """Calls that ask a cache first are in the traces only after a miss. More of them because the cache knows less are
        not more calls; and the other way round, the counters of the calls to the cache show more calls that the traces do
        not show."""
        c, keep = self.case, [x for x in self.changes if x.what != "more_calls"]
        calls = {
            (s, name): np.array(
                [sum(c.targets[i].count("calls", name, k) for k in ("ok", "failed", "timeout")) for i in c.instances[s]]
            )
            for s, name in {(s, name) for s, _, name in self.gets}
        }
        for x in (x for x in self.changes if x.what == "more_calls"):
            s, op = x.more["operation"].split(".", 1)
            if not any(t == x.more["call"] for _, _, t in self.cached.get((s, op), [])):
                keep.append(x)
        for r in self.releases:
            for (s, name), asked in calls.items():
                mine = [(op, t) for (q, op), found in self.cached.items() if q == s for cache, _, t in found if cache == name]
                if r.where != s or not mine:
                    continue
                miss = 1 - c.targets[name].count("hits") / np.maximum(c.targets[name].count("gets"), 1)
                want = {
                    op: self.requests[s, op] * self.gets.get((s, op, name), 0.0) * (1 + miss) for op in self.ops_of[s]
                }  # after a miss the item is written
                sums = [
                    [np.nansum(np.where(q & np.isfinite(asked), x, 0)) for q in (r.before, r.after)]
                    for x in (asked, sum(want.values()))
                ]
                if min(sums[0] + sums[1]) <= 0:
                    continue
                ratio = sums[0][1] / sums[1][1] / (sums[0][0] / sums[1][0])
                if ratio > 1.15:  # of the operation that uses the cache most
                    op, t = max(mine, key=lambda q: np.nansum(want[q[0]]))
                    part = np.nansum(want[op]) / max(sum(np.nansum(w) for w in want.values()), 1e-9)
                    keep.append(
                        Change(
                            "more_calls",
                            s,
                            r.since,
                            self.gets[s, op, name],
                            self.gets[s, op, name] * (1 + (ratio - 1) / part),
                            operation=f"{s}.{op}",
                            call=t,
                        )
                    )
                elif ratio < 0.87:
                    for x in keep:
                        if (
                            (x.what, x.where) == ("more_calls", s)
                            and any(t == x.more["call"] for _, t in mine)
                            and x.until == np.inf
                        ):
                            x.until = r.since
        self.changes = keep

    # -- errors that a service makes itself: the request failed, but nothing that it called did

    def own_errors(self):
        c = self.case
        for r in self.releases:
            s, share = r.service, {}
            for op in self.ops_of[s]:
                failed, all_ = np.nan_to_num(self.failed[s, op]), np.nan_to_num(self.requests[s, op])
                (a, na), (b, nb) = (((failed * q).sum(axis=1), (all_ * q).sum(axis=1)) for q in (r.before, r.after))
                old = (a / np.maximum(na, 1) * nb).sum() / max(nb.sum(), 1)  # if every instance had gone on as before
                b, nb = b.sum(), nb.sum()
                new = b / max(nb, 1)
                if nb < 5 or new - old < max(0.02, 4 * np.sqrt(max(new * (1 - new), 1 / nb) / nb)):
                    continue
                spans = [
                    k
                    for k in c.by_operation.get(f"{s}.{op}", [])
                    if c.status[k] == "failed" and c.start[k] >= r.reached.get(c.instances[s].index(c.instance[k]), np.inf)
                ]
                own = [k for k in spans if c.duration[k] < 4 and not any(c.status[q] != "ok" for q in c.children[k])]
                if len(spans) >= 3 and len(own) < 0.4 * len(spans):
                    continue
                if len(spans) < 3:  # no traces: did the calls of these instances fail?
                    calls = [t for t in c.targets[c.instances[s][0]].d.get("calls", {})]
                    lost = sum(
                        np.nansum(np.where(r.after[k], c.targets[i].count("calls", t, q), 0))
                        for k, i in enumerate(c.instances[s])
                        for t in calls
                        for q in ("failed", "timeout")
                    )
                    if lost > 0.5 * b:
                        continue
                share[op] = new * (len(own) / len(spans) if len(spans) >= 3 else 1.0)
            if share:
                self.changes.append(Change("errors", r.where, r.since, 0.0, max(share.values()), share=share))
            for q in self.changes:
                if (
                    (q.what, q.where) == ("errors", r.where)
                    and q.since < r.since
                    and q.until == np.inf
                    and max(share.values(), default=0) < 0.35 * q.after
                ):
                    q.until = r.since

    # -- memory that is never given back

    def leaks(self):
        c = self.case
        self.gc = {}
        for s, v in c.inventory["services"].items():
            if "garbage_collection" not in v:
                continue
            heap, found = v["garbage_collection"]["heap_mb"], []
            for i in c.instances[s]:
                live, share = c.targets[i].gauge("heap_live_mb"), c.targets[i].count("gc_ms") / (CELL * 1000)
                calm = np.nanmedian(live[:8])
                self.gc[i] = (float(np.nanmedian(share[:8])), float(calm))
                grown = np.flatnonzero(live > calm + 0.004 * heap)
                if len(grown) and np.nanmax(live) > calm + 0.03 * heap:
                    a = min(self.alarm_cell, c.n - 1)
                    found.append((grown[0] * CELL, float(np.nanmean(share[a - 2 : a + 1])), float(np.nanmax(live[: a + 1]))))
            begun = [r for r in self.releases if found and r.service == s and r.since <= min(f[0] for f in found) + 30]
            if begun:
                self.changes.append(
                    Change(
                        "leak",
                        begun[-1].where,
                        begun[-1].since,
                        calm,
                        max(f[2] for f in found),
                        gc=float(np.mean([f[1] for f in found])),
                    )
                )

    # -- workers and connections: a limit shows only when it is reached

    def pools(self):
        c = self.case
        for s, v in c.inventory["services"].items():
            if s == "gateway":
                continue
            for target, size in [(None, v["workers"]), *v.get("connections", {}).items()]:
                x = np.array(
                    [
                        c.targets[i].gauge("workers_busy") if target is None else c.targets[i].gauge("calls", target, "open")
                        for i in c.instances[s]
                    ]
                )
                if size < 2 or not np.isfinite(x).any():
                    continue
                # from some moment on no instance has more than this, and one or more stand at it for minutes
                ahead = sliding_window_view(np.pad(x, ((0, 0), (0, 11)), constant_values=np.nan), 12, axis=1)
                top, seen = np.nanmax(np.nan_to_num(ahead, nan=-1.0), axis=(0, 2)), np.isfinite(ahead).sum(axis=2)
                full = np.where(seen >= 4, (ahead == top[:, None]).sum(axis=2) / np.maximum(seen, 1), 0).max(axis=0)
                later = np.maximum.accumulate(np.nan_to_num(x, nan=-1.0).max(axis=0)[::-1])[::-1]
                at = np.flatnonzero((top >= 1) & (top < size) & (full >= 0.8) & (later <= top + 0.01))
                at = at[(at >= 2) & (at < c.n - 5)]
                if len(at):  # it was lowered then, or before, when it did no harm yet: that is in the log
                    entries = [
                        e["time"] + 10
                        for e in c.log
                        if e["component"] == s and e["type"] == "config" and e["time"] < self.at(int(at[0])) + 30
                    ]
                    if entries:
                        self.changes.append(Change("smaller_pool", s, entries[-1], size, float(top[at[0]]), to=target))

    # -- disks: the time of a read without the time in the queue

    def disks(self):
        c = self.case
        self.read_ms = {}
        for d, v in c.inventory["databases"].items():
            n, ms, k = c.targets[d].count("reads"), c.targets[d].count("read_ms"), v["disk_channels"]
            most = max(
                sum(
                    q["connections"].get(d, 0) * len(q["instances"])
                    for q in c.inventory["services"].values()
                    if "connections" in q
                ),
                k + 1,
            )
            each = np.full(c.n, np.nan)
            each[n > 20] = read_time(n[n > 20] / CELL / 1000, ms[n > 20] / CELL / 1000, k, most)
            found = steps(each, np.nan_to_num(n), least=0.15)
            self.read_ms[d] = found[0].before if found else float(np.nanmedian(each))
            for x, until in rises(found):
                self.changes.append(Change("slower_disk", d, x.time, x.before, x.after, until))

    # -- tables that nobody can write to

    def blocked_tables(self):
        c = self.case
        for d, v in c.inventory["databases"].items():
            waiting = c.targets[d].gauge("waiting_for_rows")
            for table in {q["locks_row_of"] for q in v["statements"].values() if q}:
                ops = [op for op, q in v["statements"].items() if q.get("locks_row_of") == table]
                n = sum(self.requests[d, op][0] for op in ops)
                usual = np.nanmedian(n[: self.alarm_cell])
                still = (n < 0.25 * usual) & (np.nan_to_num(waiting, nan=1) > 0)
                for at in np.flatnonzero(still):
                    if at > 2 and not still[at - 1] and (at + 1 >= c.n or still[at + 1] or waiting[at] > 8):
                        over, since = np.flatnonzero(~still[at:]), self.at(max(at - 1, 0)) + 8
                        self.changes = [  # one migration does not do both, and who waits does not need more CPU time
                            x for x in self.changes if (x.what, x.where) != ("slower_code", d) or abs(x.since - since) > 40
                        ]
                        self.changes.append(
                            Change(
                                "blocked_table",
                                d,
                                since,
                                0,
                                1,
                                self.at(at + over[0]) if len(over) else np.inf,
                                table=table,
                                ops=ops,
                            )
                        )

    # -- partners

    def partners(self):
        c, inv = self.case, self.case.inventory
        self.partner_ms, slower = {}, {p: [] for p in inv["partners"]}
        for s, v in inv["services"].items():
            for p in v.get("connections", {}):
                if p not in inv["partners"]:
                    continue
                op = next(
                    q["call"].split(".", 1)[1]
                    for calls in v["operations"].values()
                    for q in calls
                    if q.get("call", "").startswith(p + ".")
                )
                n, late, ms = (
                    sum(np.nan_to_num(c.targets[i].count("calls", p, k)) for i in c.instances[s])
                    for k in ("ok", "timeout", "ms")
                )
                # of the calls that were given up one knows only that they would have taken longer
                found = steps(ms / np.maximum(n, 0.5), n + late, least=0.12)
                d = np.array(
                    [
                        c.duration[k] * 1000
                        for k in np.flatnonzero(~c.server)
                        if c.operation[k] == f"{p}.{op}"
                        and c.status[k] == "ok"
                        and c.start[k] < (found[0].time if found else 1e9)
                    ]
                )
                mean = found[0].before if found else float(ms.sum() / max(n.sum(), 1))
                self.partner_ms[p, op] = mean, float(d.var()) if len(d) > 5 else (0.5 * mean) ** 2
                slower[p] += [(x, until, op) for x, until in rises(found)]
        for p, found in slower.items():  # all operations of a partner get slower together
            for x, until, op in sorted(found, key=lambda q: q[0].time):
                last = next(
                    (q for q in self.changes if q.where == p and x.time - q.since < 90 and op not in q.more["ms"]), None
                )
                if last:
                    last.more["ms"][op] = x.after
                else:
                    self.changes.append(Change("slower_partner", p, x.time, x.before, x.after, until, ms={op: x.after}))

    # -- traffic: one endpoint against all the others

    def traffic(self):
        c = self.case
        rate = {e: self.requests[tuple(v["operation"].split("."))].sum(axis=0) for e, v in c.inventory["endpoints"].items()}
        level = {e: np.nanmean(r[:8]) for e, r in rate.items()}
        self.common = np.nanmedian([r / max(level[e], 1e-9) for e, r in rate.items()], axis=0)
        for _ in range(3):  # what all have in common, without those that got more
            found = {
                e: steps(r / level[e] / np.maximum(self.common, 1e-9), level[e] * self.common, least=0.15, floor=1.0)
                for e, r in rate.items()
            }
            total, want = np.zeros(c.n), np.zeros(c.n)
            for e, r in rate.items():
                usual = np.ones(c.n, bool)
                for x in found[e]:
                    if x.after > x.before:
                        usual[max(0, x.cell - 1) : x.end + 1] = False
                usual &= np.isfinite(r)
                total, want = total + np.where(usual, r, 0), want + usual * level[e]
            self.common = np.where(want > 0, total / np.maximum(want, 1e-9), self.common)
        self.rate = {}
        for e in rate:
            self.rate[e] = level[e] * (found[e][0].before if found[e] else 1.0) / CELL
            for x, until in rises(found[e]):  # when nothing works any more, fewer requests come to an end for a while
                top = max(q.after for q in found[e] if q.cell >= x.cell)
                self.changes.append(Change("more_traffic", e, x.time, x.before, top, until))


def read_time(rate: np.ndarray, inside: np.ndarray, channels: int, most: int) -> np.ndarray:
    """Mean time of a read, given the reads per ms and the mean number of reads that wait or are being done (Little's law:
    rate times the time including the queue). At most `most` can be there, one for each connection."""
    n = np.arange(most + 1)
    busy = np.minimum(n, channels)

    def state(a):  # a: work that comes in, in channels
        logs = n * np.log(a)[:, None] - np.concatenate([[0.0], np.cumsum(np.log(busy[1:]))])
        p = np.exp(logs - logs.max(axis=1, keepdims=True))
        p /= p.sum(axis=1, keepdims=True)
        done = p @ busy
        return done, done + 0.75 * (p @ (n - busy))  # reads vary less than exponential times

    low, high = np.full(len(rate), 1e-6), np.full(len(rate), 1e4)
    for _ in range(50):
        a = np.sqrt(low * high)
        more = state(a)[1] > inside
        low, high = np.where(more, low, a), np.where(more, a, high)
    return state(low)[0] / rate


# ---- the processors: monitoring knows how busy a host is, but not who is busy on it ------------------------------------


def costs(
    n: np.ndarray, y: np.ndarray, own: np.ndarray | None = None, sure: np.ndarray | None = None, sums: list[tuple] = ()
) -> np.ndarray:
    """y = costs @ n, by least squares, not negative. `own`: what is already known about the costs, `sure`: its relative error;
    `sums`: the same for sums of them, as (how often each, sum, error)."""
    n, y = n.reshape(len(n), -1), y.reshape(-1)
    guess, w = (
        max(y.sum() / max(n.sum(), 1e-9), 1e-9),
        1 / np.sqrt(np.maximum(n.sum(axis=0), 1e-6 * n.sum(axis=0).max() + 1e-12)),
    )
    a, b, scatter = (n * w).T, y * w, 1e-6 * guess
    for _ in range(2):
        rows, right = [a, np.eye(len(n)) * scatter / guess], [b, np.full(len(n), scatter)]  # weakly: all cost the same
        if own is not None:
            for j in np.flatnonzero(np.isfinite(sure) & (own > 0)):
                rows.append(np.eye(len(n))[j : j + 1] * scatter / (sure[j] * own[j]))
                right.append(np.array([scatter / sure[j]]))
        for times, total, error in sums:
            rows.append(times[None] * scatter / error)
            right.append(np.array([total * scatter / error]))
        x = nnls(np.vstack(rows), np.concatenate(right))[0]
        scatter = max(np.std(b - a @ x), 1e-6 * guess)
    return x


class Processors:
    """The CPU time of a host is the sum over its instances: requests, times the CPU time that one needs, and whatever else runs
    there. How long a request is busy with itself is known as well: its CPU time, times what it costs to share the cores."""

    def __init__(self, m: Measured):
        self.m, self.case = m, m.case
        c, hosts = m.case, m.case.inventory["hosts"]
        self.used = {h: c.targets[h].count("cpu_ms") / (CELL * 1000) for h in hosts}  # cores
        # what else runs there: cores that it uses, threads, and [when it came, threads, when it went]
        self.others, self.threads, self.guests = {h: np.zeros(c.n) for h in hosts}, {h: np.zeros(c.n) for h in hosts}, {}
        for name in c.inventory["caches"]:
            n, y = np.array([m.requests[name, op][0] for op in ("get", "set")]) / (CELL * 1000), self.used[c.host_of[name]]
            good = np.isfinite(y) & np.isfinite(n).all(axis=0)
            m.cpu_ms[name] = dict(zip(("get", "set"), costs(n[:, good], y[good])))
        for d in c.inventory["databases"]:
            self._database(d)
        self._services()
        for h, found in self.guests.items():
            m.changes += [Change("busy_host", h, since, 0.0, float(threads), until) for since, threads, until in found]

    def _sharing(self) -> dict[str, np.ndarray]:
        """What a second of CPU time takes on every host, because its cores are shared; cell by cell."""
        out, jobs = {}, np.arange(1, 61)
        for h, v in self.case.inventory["hosts"].items():
            load = np.where(np.isfinite(self.used[h]), self.used[h], np.nanmedian(self.used[h])) - self.others[h]
            speed = jobs * np.minimum(1.0, v["cores"] / (jobs + self.threads[h][:, None]))
            out[h] = slowdown(np.clip(load, 0, 0.98 * v["cores"]), speed, np.full(len(load), 60.0))
        return out

    def _something_else(self, h: str, rest: np.ndarray, known: list[float] = ()):
        """Steps in the CPU time of a host that its instances do not explain. known: when a migration may have made a step."""
        c, cores, level = self.case, self.case.inventory["hosts"][h]["cores"], 0.0
        run, rest = (
            c.targets[h].gauge("threads_running"),
            np.where(np.arange(c.n) < 2, np.nan, rest),
        )  # the first scrapes are incomplete
        self.others[h], self.threads[h], self.guests[h] = np.zeros(c.n), np.zeros(c.n), []
        for x in steps(rest, np.ones(c.n), least=0.25, floor=0.02**2):
            up = x.after - x.before
            if any(-20 < x.time - t < 40 for t in known) or 0 < up < 0.35 or (up < 0 and not level):
                continue
            level = max(0.0, level + up)
            if up > 0:
                late = slice(min(x.cell + 1, x.end - 1), x.end)
                full = np.nanmean(self.used[h][late]) > 0.93 * cores
                own = np.nanmean(self.used[h][late]) - level
                self.guests[h].append(
                    [x.time, max(level, np.nanmean(run[late]) * (1 - own / cores)) if full else level, np.inf]
                )
            elif level < 0.35:
                level = 0.0
                self.guests[h][-1][2] = x.time
            self.others[h][x.cell + 1 :] = level
            self.others[h][x.cell] += abs(up) * np.clip(x.cell + 1 - x.time / CELL, 0, 1) if up > 0 else 0.0
            self.threads[h][x.cell :] = self.guests[h][-1][1] if level else 0.0

    # -- databases

    def _database(self, d: str):
        """Nothing else lives on the host of a database, so its CPU time is that of the statements. After a migration one
        of them may need more: the one that takes longer than before, compared with the others."""
        c, m, h = self.case, self.m, self.case.host_of[d]
        ops, y = m.ops_of[d], self.used[h] * CELL * 1000
        n = np.array([m.requests[d, op][0] for op in ops])
        good = np.isfinite(y) & np.isfinite(n).all(axis=0) & (n.sum(axis=0) > 0)
        migrations = sorted(e["time"] + 10 for e in c.log if e["component"] == d and e["type"] == "migration")
        cost = costs(n[:, good], y[good])
        for _ in range(2):
            want = np.where(good, cost @ np.nan_to_num(n), 0)
            found = steps(np.where(good, y, 0) / np.maximum(want, 1e-9), want, least=0.12)
            end = int(min([x.cell for x in found[:1]] + [t // CELL for t in migrations if t > 6 * CELL] + [m.alarm_cell]))
            calm = good.copy()
            calm[max(end, 6) :] = False
            cost = self._statements(d, ops, n[:, calm], y[calm], max(end, 6))
        m.cpu_ms[d] = dict(zip(ops, cost))
        now, reads = (
            np.repeat(cost[:, None], c.n, axis=1),
            c.targets[d].count("read_ms") / np.maximum(c.targets[d].count("reads"), 1),
        )
        for _ in range(2):  # what else runs there, and what the migrations did: each has to know about the other
            self._something_else(
                h, np.where(good, (y - (now * np.nan_to_num(n)).sum(axis=0)) / (CELL * 1000), np.nan), migrations
            )
            now, slower = self._migrated(d, h, ops, n, y / (CELL * 1000), good, cost, reads, migrations)
        m.changes += slower

    def _migrated(
        self,
        d: str,
        h: str,
        ops: list,
        n: np.ndarray,
        y: np.ndarray,
        good: np.ndarray,
        cost: np.ndarray,
        reads: np.ndarray,
        migrations: list,
    ) -> tuple:
        """CPU ms of every statement in every cell, and the changes."""
        c, found, cells = self.case, [], np.arange(self.case.n)
        takes, now, last = np.array([self.m.ms[d, op][0] for op in ops]), np.repeat(cost[:, None], c.n, axis=1), None
        for k, t in enumerate(migrations):
            at, stop = int(t // CELL), migrations[k + 1] if k + 1 < len(migrations) else np.inf
            early, late = (
                good & (cells >= at - 20) & (cells < at),
                good & (cells > at) & (cells <= at + 20) & (c.edges[1:] < stop),
            )
            count = [np.where(q, n, 0).sum(axis=1) for q in (early, late)]
            enough = np.minimum(*count) > 20
            if early.sum() < 3 or late.sum() < 3 or not enough.any():
                continue
            each = [np.where(q, takes, 0).sum(axis=1) / np.maximum(m, 1) for q, m in zip((early, late), count)]
            longer = np.where(enough, each[1] / np.maximum(each[0], 1e-9), 0)
            j = int(np.argmax(longer))
            usual = np.median(np.delete(longer[enough], np.argmax(longer[enough]))) if enough.sum() > 1 else 1.0
            if self.others[h][at] > 0.3:  # the processors were busy before: the time that the statement takes has to tell
                more, error = (
                    self._from_its_time(
                        h,
                        now[:, at],
                        count[1] / late.sum(),
                        j,
                        each[1][j] - self.m.reads[d][ops[j]] * np.nanmean(reads[late]),
                        late,
                    )
                    - now[j, at],
                    0.1 * now[j, at],
                )
            else:
                extra = y[late] * CELL * 1000 - (now * n).sum(axis=0)[late]
                more, error = extra.sum() / max(count[1][j], 1), np.std(extra) * np.sqrt(late.sum()) / max(count[1][j], 1)
            if longer[j] > 1.15 * usual and more > max(0.15 * now[j, at], 3 * error):
                last = Change(
                    "slower_code", d, t, 1.0, 1 + more / max(now[j, at], 1e-9), cost={ops[j]: float(now[j, at] + more)}
                )
                found.append(last)
                now[j, at + 1 :] += more
            elif last and np.min(longer[enough]) < 0.8 * usual:  # taken back
                last.until, last = t, None
                now[:, at + 1 :] = cost[:, None]
        return now, found

    def _from_its_time(self, h: str, cost: np.ndarray, n: np.ndarray, j: int, takes: float, when: np.ndarray) -> float:
        """The CPU ms of statement j, if it is busy for so many ms on a host where something else runs as well."""
        cores, jobs, threads = self.case.inventory["hosts"][h]["cores"], np.arange(1, 301), np.mean(self.threads[h][when])
        speed = jobs * np.minimum(1.0, cores / (jobs + threads))
        low, high = 0.0, max(takes, 0.0)
        for _ in range(30):
            x = (low + high) / 2
            load = (cost @ n + (x - cost[j]) * n[j]) / (CELL * 1000)
            low, high = (low, x) if x * slowdown(np.array([load]), speed[None], np.array([100.0]))[0] > takes else (x, high)
        return low

    def _statements(self, d: str, ops: list, n: np.ndarray, y: np.ndarray, end: int) -> np.ndarray:
        """CPU ms and reads of every statement together: they add up to the time that the statement takes."""
        c = self.case
        calm = np.isfinite(self.m.requests[d, ops[0]][0])
        calm[end:] = False
        reads, inside = c.targets[d].count("reads"), c.targets[d].count("read_ms")
        r, wait = reads[calm], float(np.nansum(inside[calm]) / max(np.nansum(reads[calm]), 1))
        x = np.array([self.m.requests[d, op][0][calm] for op in ops])
        ok = np.isfinite(r) & np.isfinite(x).all(axis=0)
        takes = np.zeros(len(ops))
        for j, op in enumerate(ops):
            ms, times = self.m.ms[d, op][0][: self.m.alarm_cell], self.m.requests[d, op][0][: self.m.alarm_cell]
            if np.nansum(times[:end]) > 20:  # else nobody needed it until something changed
                ms, times = ms[:end], times[:end]
            takes[j] = np.nansum(ms) / max(np.nansum(times), 1)
        k, stretch = len(ops), float(np.nanmean(self._sharing()[c.host_of[d]][:end]))
        cpu, disk = y.sum() / max(n.sum(), 1), r[ok].sum() / max(x[:, ok].sum(), 1)
        w1, w2 = (
            1 / (0.9 * cpu * np.sqrt(np.maximum(n.sum(axis=0), 1))),
            1 / (0.7 * max(disk, 0.1) * np.sqrt(np.maximum(x[:, ok].sum(axis=0), 1))),
        )
        w3 = 1 / (0.03 * np.maximum(takes, 0.05))
        # and weakly: the time of every statement is divided between processor and disk as it is on the average
        part = stretch * y.sum() / max(stretch * y.sum() + wait * r[ok].sum(), 1e-9)
        c0, r0 = np.maximum(part * takes / stretch, 1e-3), np.maximum((1 - part) * takes / max(wait, 1e-3), 1e-3)
        rows = np.vstack(
            [
                np.hstack([(n * w1).T, np.zeros((n.shape[1], k))]),
                np.hstack([np.zeros((ok.sum(), k)), (x[:, ok] * w2).T]),
                np.hstack([np.diag(stretch * w3), np.diag(wait * w3)]),
                np.diag(2 / np.concatenate([c0, r0])),
            ]
        )
        both = nnls(rows, np.concatenate([y * w1, r[ok] * w2, takes * w3, np.full(2 * k, 2.0)]))[0]
        self.m.reads[d] = dict(zip(ops, both[k:]))
        return both[:k]

    # -- services

    def _services(self):
        """Three things are not known: the CPU time per request of every operation, what the releases changed about it,
        and what else runs on the hosts. Each follows from the other two, so all are calculated in turn."""
        c, m, services = self.case, self.m, self.case.inventory["services"]
        self.ops = [(s, op) for s in services for op in m.ops_of[s]]
        self.hosts = sorted({c.host_of[i] for s in services for i in c.instances[s]})
        self.row = {i: self.hosts.index(c.host_of[i]) for s in services for i in c.instances[s]}
        # requests per ms, times their CPU ms: that is cores. [instance, cell]
        self.served = self._served(services)
        rate = {o: self.served[o] / (CELL * 1000) for o in self.ops}
        collectors = self._on_hosts(
            {
                s: np.array(
                    [
                        v["garbage_collection"]["threads"] * np.nan_to_num(c.targets[i].count("gc_ms")) / (CELL * 1000)
                        for i in c.instances[s]
                    ]
                )
                for s, v in services.items()
                if "garbage_collection" in v
            }
        )
        busy = np.array([self.used[h] for h in self.hosts]) - collectors
        good = np.isfinite(busy) & (
            self._on_hosts({s: 1.0 * sum(~np.isfinite(rate[s, op]) for op in m.ops_of[s]) for s in services}) == 0
        )
        self.traced = {o: self._spans_alone(*o) for o in self.ops}
        self.counted = {
            s: self._alone(s)
            for s, v in services.items()
            if not any("parallel" in q for calls in v["operations"].values() for q in calls)
        }
        self.first = {
            s: np.array(
                [
                    min((r.reached.get(k, np.inf) for r in m.releases if r.service == s), default=np.inf)
                    for k in range(len(c.instances[s]))
                ]
            )
            for s in services
        }
        # CPU time per request, over what it was before any release: [instance, cell], and per release
        self.level, more = {s: np.ones((len(c.instances[s]), c.n)) for s in services}, np.zeros(len(m.releases))
        for turn in range(4):
            slow = self._sharing()
            # at first only with what there was before the releases, then with everything until the alarm
            quiet = int(min([r.since for r in m.releases], default=0) // CELL)
            use = good & (np.arange(c.n) < (quiet if turn == 0 and quiet >= 8 else m.alarm_cell))
            load = np.array([self._on_hosts({s: rate[s, op] * self.level[s]}) for s, op in self.ops])
            rest = busy - np.array([self.others[h] for h in self.hosts])
            cost = costs(load[:, use], rest[use], *self._each_alone(slow, turn == 0), self._all_alone(slow, turn == 0))
            m.cpu_ms |= {s: {op: float(x) for (q, op), x in zip(self.ops, cost) if q == s} for s in services}
            usual = {s: sum(rate[s, op] * m.cpu_ms[s][op] for op in m.ops_of[s]) for s in services}  # cores, before any release
            if m.releases:
                error = np.sqrt(
                    (load * cost[:, None, None] ** 2).sum(axis=0) * 0.6 / (CELL * 1000)
                    + (0.01 * np.nan_to_num(busy)) ** 2
                    + 0.003**2
                )
                more = self._since_releases(more, usual, np.where(good, rest, np.nan), error, slow)
            own = self._on_hosts({s: usual[s] * self.level[s] for s in services})
            for k, h in enumerate(self.hosts):
                self._something_else(h, np.where(good[k], busy[k] - own[k], np.nan))
        for x, r in zip(more, m.releases):
            k = next(iter(r.reached))
            old = self.level[r.service][k, max(0, int(r.reached[k] // CELL) - 1)]
            if 1 + x > 1.12 * old:
                m.changes.append(Change("slower_code", r.where, r.since, old, 1 + x))
            elif 1 + x < 0.9 * old:
                for q in m.changes:
                    if (q.what, q.where) == ("slower_code", r.where) and q.until == np.inf:
                        q.until = r.since

    def _served(self, services: dict) -> dict[tuple, np.ndarray]:
        """The requests that cost CPU time: not those that fail at once, by the fault of the service itself."""
        c, m, out = self.case, self.m, {}
        for s, v in services.items():
            targets = {q["call"].split(".")[0] for calls in v["operations"].values() for q in calls if "call" in q}
            failed = sum(m.failed[s, op] for op in m.ops_of[s])
            others = np.array(
                [sum(c.targets[i].count("calls", t, k) for t in targets for k in ("failed", "timeout")) for i in c.instances[s]]
            ).reshape(-1, 1 if not targets else c.n)
            own = np.clip(failed - others, 0, None) / np.maximum(failed, 1)
            out |= {(s, op): m.requests[s, op] - m.failed[s, op] * own for op in m.ops_of[s]}
        return out

    def _on_hosts(self, x: dict[str, np.ndarray]) -> np.ndarray:
        """service -> [instance, cell]; the sum over the instances of every host: [host, cell]"""
        out = np.zeros((len(self.hosts), self.case.n))
        for s, values in x.items():
            for i, v in zip(self.case.instances[s], values):
                out[self.row[i]] += np.nan_to_num(v)
        return out

    def _each_alone(self, slow: dict, early: bool) -> tuple[np.ndarray, np.ndarray]:
        """CPU ms per request of every operation, and the relative error, from the traces. early: only from before the
        releases."""
        c, own, sure = self.case, np.zeros(len(self.ops)), np.full(len(self.ops), np.inf)
        for j, (s, op) in enumerate(self.ops):
            inst, cell, alone = self.traced[s, op]
            share = np.array([slow[c.host_of[i]] for i in c.instances[s]])
            use = (cell < self.m.alarm_cell) & (share[inst, cell] < 3)
            old = use & ((cell + 1) * CELL <= self.first[s][inst])
            use = old if early and old.sum() >= 10 else use
            if use.sum() >= 5:
                own[j], sure[j] = (
                    np.mean(alone[use] / share[inst, cell][use] / self.level[s][inst, cell][use]),
                    0.05 + 0.8 / np.sqrt(use.sum()),
                )
        return own, sure

    def _all_alone(self, slow: dict, early: bool) -> list[tuple]:
        """The same from the counters, for all requests of a service together: (requests per operation, CPU ms, error)"""
        c, m, out = self.case, self.m, []
        for s, alone in self.counted.items():
            share = np.array([slow[c.host_of[i]] for i in c.instances[s]])
            use = np.isfinite(alone) & (share < 3) & (np.arange(c.n) < m.alarm_cell)
            if early:
                use &= c.edges[None, 1:] <= self.first[s][:, None]
            if use.sum() >= 10:
                total = (np.where(use, alone, 0) / (share * self.level[s])).sum()
                ms = sum(np.nansum(np.where(use, m.ms[s, op], 0)) for op in m.ops_of[s])
                out.append(
                    (
                        np.array([np.nansum(np.where(use, self.served[o], 0)) if o[0] == s else 0.0 for o in self.ops]),
                        total,
                        np.hypot(0.04 * total, 0.01 * ms / np.sqrt(use.sum())),
                    )
                )
        return out

    def _since_releases(self, more: np.ndarray, usual: dict, rest: np.ndarray, error: np.ndarray, slow: dict) -> np.ndarray:
        """How much more CPU time does a request need since each of the releases? Sets the levels, too."""
        releases, more = self.m.releases, more.copy()
        change = np.array([self._on_hosts({r.service: usual[r.service] * r.part}) for r in releases])
        left = rest - self._on_hosts(usual)
        known = [self._longer_alone(r, slow) for r in releases]
        for _ in range(3):
            for j, r in enumerate(releases):
                others = np.where(np.arange(len(more)) == j, 0, more)
                more[j] = self._how_much_more(left - np.tensordot(others, change, 1), change[j], error, r, known[j])
        for s in self.level:
            self.level[s] = 1 + sum(
                (x * r.part for x, r in zip(more, releases) if r.service == s), np.zeros_like(self.level[s])
            )
        return more

    def _how_much_more(
        self, left: np.ndarray, usual: np.ndarray, error: np.ndarray, r: Release, known: tuple[float, float]
    ) -> float:
        """How much more CPU time does a request need since this release? Every host of the service says something about
        it, and so does the time that a request is busy with itself; but on some of the hosts something else may have
        begun at the same time. left: [host, cell], cores that are not explained; usual: those that the service used to
        need for the same requests."""
        c, votes = self.case, []
        first, last = int(r.since // CELL), int(max(r.reached.values()) // CELL) + 21
        for h in np.flatnonzero(usual.sum(axis=1) > 0):
            begun = int(np.argmax(usual[h] > 0))
            after = np.isfinite(left[h]) & (np.arange(c.n) > begun) & (np.arange(c.n) <= last) & (usual[h] > 0)
            before = np.isfinite(left[h]) & (np.arange(c.n) >= max(2, first - 20)) & (np.arange(c.n) < first)
            if after.sum() < 2:
                continue
            offset = left[h][before].mean() if before.sum() >= 3 else 0.0
            p = usual[h][after].sum()
            more = (left[h][after] - offset).sum() / p
            cores = c.inventory["hosts"][self.hosts[h]]["cores"]
            if (
                more < known[0] - 1
                and known[1] < max(0.5, 0.3 * known[0])
                and np.nanmean(self.used[self.hosts[h]][after]) > 0.93 * cores
            ):
                continue  # nobody can compute more on a host that is full: that says nothing
            votes.append(
                (
                    more,
                    np.sqrt((error[h][after] ** 2).sum() * (1 + after.sum() / max(before.sum(), 3))) / p,
                    p,
                )
            )
        ratio, doubt = known[0] - 1, known[1]
        if not votes:
            return ratio if doubt < 0.3 * max(1.0, known[0]) and abs(ratio) > 2.4 * doubt else 0.0
        m, e, p = np.array(votes).T
        middle = m[np.argsort(m)][np.searchsorted(np.cumsum(p[np.argsort(m)]), p.sum() / 2)]
        if doubt > max(0.5, 0.3 * known[0]):
            x, spread = middle, e.min()
        else:
            agree = abs(m - ratio) <= 3 * np.sqrt(e**2 + doubt**2) + 0.1
            if agree.any():
                w = np.append(1 / (e[agree] ** 2 + 0.03**2), 1 / doubt**2)
                x, spread = np.append(m[agree], ratio) @ w / w.sum(), 1 / np.sqrt(w.sum())
            elif ratio > 0.2 and middle < 0.3 * ratio:  # it takes longer, but it does not compute more: it waits
                x, spread = middle, e.min()
            else:
                x, spread = ratio, doubt
        return float(max(x, -0.9)) if abs(x) > max(0.08, 3 * spread) else 0.0

    def _spans_alone(self, s: str, op: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """From the traces: the ms in which a request was not waiting for a call. (number of the instance, cell, ms)"""
        c, place, out = self.case, {i: k for k, i in enumerate(self.case.instances[s])}, []
        caches = 0.0  # calls to caches are not in the traces
        for name in self.case.inventory["caches"]:
            if (s, op, name) in self.m.gets:
                fills = sum(self.m.made.get((f"{s}.{op}", t), 0.0) for q, _, t in self.m.cached.get((s, op), []) if q == name)
                calls, ms = (
                    sum(np.nansum(c.targets[i].count("calls", name, k)) for i in c.instances[s] for k in kinds)
                    for kinds in (("ok", "failed", "timeout"), ("ms",))
                )
                caches += (self.m.gets[s, op, name] + fills) * ms / max(calls, 1)
        for k in c.by_operation.get(f"{s}.{op}", []):
            if c.status[k] == "ok":
                busy, last = 0.0, c.start[k]
                for a, b in sorted((c.start[q], c.start[q] + c.duration[q]) for q in c.children[k]):
                    busy += max(0.0, b - max(a, last))
                    last = max(last, b)
                out.append(
                    (
                        place[c.instance[k]],
                        min(max(int(c.start[k] // CELL), 0), c.n - 1),
                        (c.duration[k] - busy) * 1000 - caches,
                    )
                )
        x = np.array(out).reshape(-1, 3)
        return x[:, 0].astype(int), x[:, 1].astype(int), x[:, 2]

    def _alone(self, s: str) -> np.ndarray:
        """From the counters: the ms in which the requests of an instance were not waiting for a call, if they never make
        two at a time."""
        c, v = self.case, self.case.inventory["services"][s]
        targets = v.get("connections") or {
            q["call"].split(".")[0]: 0 for calls in v["operations"].values() for q in calls if "call" in q
        }
        return sum(self.m.ms[s, op] for op in self.m.ops_of[s]) - sum(
            (np.array([c.targets[i].count("calls", t, "ms") for i in c.instances[s]]) for t in targets), 0.0
        )

    def _longer_on_a_full_host(self, r: Release) -> tuple[float, float]:
        """The same if something else fills the host all the time: then the request has to share the cores with it, before the
        release and after it, and the more it computes the longer."""
        c, m, found = self.case, self.m, []
        for k, at in r.reached.items():
            i, cell = c.instances[r.service][k], np.arange(c.n)
            h, begun = c.host_of[i], int(at // CELL)
            cores, threads = c.inventory["hosts"][h]["cores"], self.threads[h]
            full = np.nan_to_num(self.used[h]) > 0.93 * cores
            early, late = full & (cell >= begun - 20) & (cell < begun), full & (r.after[k] > 0) & (cell <= begun + 20)
            if early.sum() < 8 or late.sum() < 3 or abs(threads[early].mean() - threads[late].mean()) > 0.5:
                continue
            need = {  # cores
                j: sum(np.nan_to_num(self.served[s, op][q]) * m.cpu_ms[s][op] for op in m.ops_of[s]) / (CELL * 1000)
                for s in c.inventory["services"]
                for q, j in enumerate(c.instances[s])
                if c.host_of[j] == h
            }
            takes = []  # so many times its CPU time
            for when in (early, late):
                sums = np.zeros(3)
                for op in m.ops_of[r.service]:
                    inst, at_cell, alone = self.traced[r.service, op]
                    use = (inst == k) & when[at_cell]
                    sums += alone[use].sum(), m.cpu_ms[r.service][op] * use.sum(), use.sum()
                takes.append(sums)
            if min(takes[0][2], takes[1][2]) < 8:
                continue
            jobs = np.arange(1, 61)
            speed = jobs * np.minimum(1.0, cores / (jobs + threads[late].mean()))
            others = sum(v[late].mean() for j, v in need.items() if j != i)
            stretch = lambda x: float(  # noqa: E731, B023
                slowdown(np.array([min(others + need[i][late].mean() * x, 0.98 * cores)]), speed[None], np.array([60.0]))[0]
            )
            want = takes[1][0] / takes[1][1] / (takes[0][0] / takes[0][1]) * stretch(1.0)
            low, high = 0.2, 20.0
            for _ in range(30):
                x = np.sqrt(low * high)
                low, high = (low, x) if x * stretch(x) > want else (x, high)
            found.append((x, 0.1 + 0.9 / np.sqrt(takes[1][2])))
        return (float(found[0][0]), float(found[0][1] * max(1.0, found[0][0]))) if len(found) == 1 else (1.0, 10.0)

    def _longer_alone(self, r: Release, slow: dict) -> tuple[float, float]:
        """How much longer is a request busy with itself since this release, over what it was before any release? (ratio,
        error)"""
        c, s = self.case, r.service
        v = c.inventory["services"][s]
        share = np.array([slow[c.host_of[i]] for i in c.instances[s]])
        calm = np.array(
            [self.used[c.host_of[i]] < 0.93 * c.inventory["hosts"][c.host_of[i]]["cores"] for i in c.instances[s]]
        )  # else: who knows
        before, after = calm & (c.edges[None, 1:] <= self.first[s][:, None]), calm & r.after
        if not before.any() or not after.any():
            return self._longer_on_a_full_host(r)
        if s not in self.counted:
            sums, count = np.zeros((2, 2)), 0
            for op in self.m.ops_of[s]:
                inst, cell, alone = self.traced[s, op]
                for j, use in enumerate((before[inst, cell], after[inst, cell])):
                    sums[j] += alone[use].sum(), (self.m.cpu_ms[s][op] * share[inst, cell][use]).sum()
                    count += j * use.sum()
            if sums.min() <= 0:
                return 1.0, 10.0
            ratio, error = sums[1, 0] / sums[1, 1] / (sums[0, 0] / sums[0, 1]), 0.08 + 0.9 / np.sqrt(count)
        else:
            alone = self.counted[s]
            want = sum(self.m.requests[s, op] * self.m.cpu_ms[s][op] for op in self.m.ops_of[s]) * share
            seen = np.isfinite(alone) & np.isfinite(want)
            a, b, x, z = (np.where(q & seen, w, 0).sum() for q in (before, after) for w in (alone, want))
            if min(a, b, x, z) <= 0:
                return 1.0, 10.0
            ratio, error = x / z / (a / b), 0.06 + 0.3 / np.sqrt(min((after & seen).sum(), (before & seen).sum()))
        # waiting for a connection or for the end of a garbage collection looks like being busy
        crowded = max(
            [
                np.nanmean(np.where(after, np.array([c.targets[i].gauge("calls", t, "open") for i in c.instances[s]]), np.nan))
                / size
                for t, size in v.get("connections", {}).items()
            ],
            default=0.0,
        )
        still = (
            max([np.nanmean(c.targets[i].count("gc_ms")[-20:]) / (CELL * 1000) for i in c.instances[s]])
            if "garbage_collection" in v
            else 0.0
        )
        # and what sharing the cores costs is known less well if the hosts have become much busier
        error = np.hypot(error, 0.3 * abs(np.mean(share[after]) / np.mean(share[before]) - 1))
        return float(np.clip(ratio, 0.2, 20)), error * max(1.0, ratio) * (8.0 if crowded > 0.55 or still > 0.02 else 1.0)


# ---- the network: time that the caller measured and the called one did not ---------------------------------------------


RESEND = 200.0  # ms until a lost packet is sent again


def network(m: Measured):
    c, inv = m.case, m.case.inventory
    zone = {h: v["zone"] for h, v in inv["hosts"].items()}

    def relation(a, b):
        return "same host" if a == b else "same zone" if zone[a] == zone[b] else "other zone"

    parts = []  # (a, b, excess per cell, weight per cell, calls per cell)
    # databases and caches: all their calls, from the counters of both sides
    for d in [*inv["databases"], *inv["caches"]]:
        ops = m.ops_of[d]
        mean = {op: m.ms[d, op][0] / np.maximum(m.requests[d, op][0], 1) for op in ops}
        spread = np.nanmedian(sum(m.ms[d, op][0] for op in ops) / np.maximum(sum(m.requests[d, op][0] for op in ops), 1))
        for s, v in inv["services"].items():
            if d not in v.get("connections", {}):
                continue
            for k, i in enumerate(c.instances[s]):
                q = {x: c.targets[i].count("calls", d, x) for x in ("ok", "failed", "timeout", "ms")}
                n = q["ok"] + q["failed"] + q["timeout"]
                want = np.zeros(c.n)
                if d in inv["caches"]:
                    want = n * mean["get"]
                else:
                    share = {
                        op: sum(m.requests[s, p][k] * m.made.get((f"{s}.{p}", f"{d}.{op}"), 0.0) for p in v["operations"])
                        for op in ops
                    }
                    commits = sum(
                        m.requests[s, p][k] for p, calls in v["operations"].items() if any(x.get("commit") == d for x in calls)
                    )
                    share["commit"] = share["commit"] + commits
                    total = sum(share.values())
                    want = n * sum(share[op] * mean[op] for op in ops) / np.maximum(total, 1e-9)
                x = (q["ms"] - want) / np.maximum(n, 1)
                bad = (n < 5) | (q["timeout"] + q["failed"] > 0.01 * n)
                sd = 0.3 if d in inv["caches"] else spread
                each = want / np.maximum(n, 1)
                moves = np.zeros(c.n)  # the two sides are scraped at different moments: that matters while the times change
                moves[1:-1] = np.nan_to_num(np.maximum(abs(each[2:] - each[1:-1]), abs(each[1:-1] - each[:-2])), nan=1e3)
                parts.append(
                    (
                        c.host_of[i],
                        c.host_of[d],
                        np.where(bad, np.nan, x),
                        np.where(bad, 0, 1 / ((sd**2 + 4) / np.maximum(n, 1) + (0.5 * np.maximum(moves - 0.3 * sd, 0)) ** 2)),
                        n,
                    )
                )
    # services: the pairs of spans in the traces, if the called instance had a free worker
    pairs, free = {}, {}
    for v in inv["services"].values():
        for i in v["instances"]:
            busy = np.nan_to_num(c.targets[i].gauge("workers_busy"), nan=0.0)
            free[i] = np.max([busy, np.append(busy[1:], 0), np.insert(busy[:-1], 0, 0)], axis=0) < 0.8 * v["workers"]
    for k in np.flatnonzero(c.server & (c.parent >= 0)).tolist():
        p = int(c.parent[k])
        cell = min(max(int(c.start[k] // CELL), 0), c.n - 1)
        i, j = c.instance[p], c.instance[k]
        if c.status[p] != "timeout" and free[j][cell] and c.operation[p] == c.operation[k]:
            pairs.setdefault((c.host_of[i], c.host_of[j]), []).append(
                (cell, min((c.duration[p] - c.duration[k]) * 1000, 1000.0))
            )
    for (a, b), x in pairs.items():
        cell, gap = np.array([q[0] for q in x]), np.array([q[1] for q in x])
        n = np.bincount(cell, minlength=c.n).astype(float)
        parts.append((a, b, np.where(n > 0, np.bincount(cell, gap, minlength=c.n) / np.maximum(n, 1), np.nan), n / 9.0, n))
    usual = {}
    for r in ("same host", "same zone", "other zone"):
        x = [np.nanmedian(p[2]) for p in parts if relation(p[0], p[1]) == r and np.isfinite(p[2]).any()]
        usual[r] = float(np.median(x)) if x else {"same host": 0.05, "same zone": 0.35, "other zone": 1.3}[r]
    m.trip = {r: max(v, 0.0) for r, v in usual.items()}

    half = max(8, m.alarm_cell // 2)

    def before(a, b, x):  # the excess of this connection before anything changed, which can be early in the hour
        long, short = (y[np.isfinite(y)] for y in (x[:half], x[:16]))
        if not len(long):
            return usual[relation(a, b)]
        return float(min(np.median(long), np.median(short) if len(short) >= 8 else np.inf))

    parts = [(a, b, x - before(a, b, x), w, n) for a, b, x, w, n in parts if a != b]
    places = {h: [p for p in parts if h in p[:2]] for h in inv["hosts"]}
    zones = sorted(set(zone.values()))
    for i, a in enumerate(zones):
        for b in zones[i + 1 :]:
            places[f"zone {a} - zone {b}"] = [p for p in parts if {zone[p[0]], zone[p[1]]} == {a, b}]

    def total(mine):
        w = sum((np.where(np.isfinite(p[2]), p[3], 0) for p in mine), np.zeros(c.n))
        return sum((np.where(np.isfinite(p[2]), p[2] * p[3], 0) for p in mine), np.zeros(c.n)) / np.maximum(w, 1e-12), w

    def agreed(mine, at, end, extra):
        """Do the connections of this place agree? What waits for something else makes only some of them slower."""
        yes, no = 0, 0
        for _, _, x, w, n in mine:
            early, late = (
                np.flatnonzero(np.isfinite(x[a:b]) & (w[a:b] > 0)) + a for a, b in ((max(0, at - 20), at), (at + 1, end))
            )
            if len(early) and len(late):
                more = np.average(x[late], weights=w[late]) - np.average(x[early], weights=w[early])
                error = np.sqrt(1 / w[late].sum() + 1 / w[early].sum() + RESEND * extra / max(n[late].sum(), 1))
                yes += more > 0.5 * extra
                no += more < 0.4 * extra and 0.7 * extra - more > 3 * error
        return no <= 0.25 * (yes + no)

    gone, found = {}, 0
    while found < 5:
        best = None
        for place, mine in places.items():
            if not mine:
                continue
            y, w = total(mine)
            for x, until in rises(steps(y, w, least=0.3, score=40.0, floor=1.0)):
                gain = (x.after - x.before) ** 2 * w[x.cell : x.end].sum()
                if (
                    x.after - x.before > 0.8
                    and x.after > 0.8
                    and (place, x.cell) not in gone
                    and (best is None or gain > best[0])
                ):
                    best = gain, place, x, until
        if best is None or best[0] < 60:
            break
        _, place, step, until = best
        at, end, extra = step.cell, step.end, step.after - step.before
        gone[place, at] = True
        if until - step.time < 2.3 * CELL or not agreed(places[place], at, end, extra):
            continue
        found += 1
        # lost packets come in lumps of 200 ms: then the means of single cells scatter
        lumps, even = [], []
        for _, _, x, _, n in places[place]:
            late, early = (
                np.flatnonzero(np.isfinite(x[at + 2 : end]) & (n[at + 2 : end] > 0)) + at + 2,
                np.flatnonzero(np.isfinite(x[:at]) & (n[:at] > 0)),
            )
            if len(late) >= 2 and len(early) >= 4:
                lumps.append(np.mean((x[late] - x[late].mean()) ** 2 * n[late]) * len(late) / (len(late) - 1))
                even.append(np.var(x[early] * np.sqrt(n[early])) if len(early) else 0.0)
        scatter = (np.median(lumps) - np.median(even)) / (RESEND * extra) if lumps else 0.0
        m.changes.append(
            Change("slower_network", place, step.time, step.before, step.after, until, extra=extra, lost=bool(scatter > 0.35))
        )
        for p in places[place]:  # the cell in which it began had only a part of it
            p[2][at] -= extra * (1 - (step.time / CELL - at))
            p[2][at + 1 : end] -= extra


# ---- queues ------------------------------------------------------------------------------------------------------------


NEVER = 12.0  # s; longer than anybody waits
PATIENCE = 5.0  # s, for a connection
PAUSE = 0.05  # s, before the next attempt


def erlang_c(a: np.ndarray, k: np.ndarray) -> np.ndarray:
    """Chance to find all k servers busy, if there is work for a of them."""
    a, k = np.broadcast_arrays(a, k)
    out = np.where(a < k * 0.9999, 0.0, 1.0)
    ok = (a < k * 0.9999) & (a > 1e-6) & (a > k - 12 * np.sqrt(k) - 3) & (k <= 400)
    if ok.any():
        x, m = a[ok], k[ok]
        inverse = np.ones_like(x)
        for j in range(1, int(m.max()) + 1):
            inverse = np.where(j <= m, np.minimum(1 + inverse * j / x, 1e200), inverse)
        out[ok] = 1 / inverse / (1 - x / m * (1 - 1 / inverse))
    return out


def waiting(rate: np.ndarray, mean: np.ndarray, k: np.ndarray, scatter: np.ndarray | float) -> tuple[np.ndarray, np.ndarray]:
    """Mean time in the queue for one of k servers, and the chance to have to wait. `scatter`: variance over squared mean."""
    a = rate * mean
    c = erlang_c(a, k)
    w = np.where(a < k * 0.9999, c * mean / np.maximum(k - a, 1e-9) * (1 + scatter) / 2, NEVER)
    return np.minimum(w, NEVER), c


def slowdown(load: np.ndarray, speed: np.ndarray, most: np.ndarray) -> np.ndarray:
    """Time that a job needs, over the time that it would need alone. `load`: the work that comes per second, in seconds;
    `speed`: how much of it is done per second if 1, 2, 3 ... jobs are there; `most`: more than so many are never there."""
    n = np.arange(1, speed.shape[-1] + 1)
    logs = np.cumsum(np.log(np.maximum(load, 1e-12))[..., None] - np.log(speed), axis=-1)
    logs = np.where(n <= most[..., None], logs, -np.inf)
    p = np.exp(logs - np.maximum(logs.max(axis=-1), 0.0)[..., None])
    return np.maximum(1.0, (p * n).sum(axis=-1) / np.maximum((p * speed).sum(axis=-1), 1e-300))


def limited(mean: np.ndarray, var: np.ndarray, limit) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A gamma distributed time T: chance that it is longer than the limit, mean and second moment of min(T, limit)."""
    mean = np.maximum(mean, 1e-9)
    var = np.maximum(var, (0.02 * mean) ** 2)
    k, theta = mean**2 / var, var / mean
    late = gammaincc(k, limit / theta)
    first = k * theta * (1 - gammaincc(k + 1, limit / theta)) + limit * late
    return late, first, k * (k + 1) * theta**2 * (1 - gammaincc(k + 2, limit / theta)) + limit**2 * late


# ---- the model ---------------------------------------------------------------------------------------------------------


@dataclass
class Call:
    kind: str  # begin, commit, call, get (from a cache), fill (the call after a miss), set (in the cache)
    target: int  # operation
    sockets: slice  # the connections that it uses, one entry per instance of the caller
    number: int  # of the call, for how often it is made
    timeout: float = 0.0
    retries: int = 0
    optional: bool = False
    parallel: int = 0
    inside: bool = False  # a transaction has the connection already
    cache: str = ""
    locks: str = ""


class Model:
    """All queues of the system, layer by layer: a request keeps its worker while it waits for the calls that it makes.

    Every array has a first index for the set of changes: many sets are solved at once. The others are per instance, per
    operation and instance ("seat"), or per instance and service that it calls ("socket")."""

    def __init__(self, m: Measured):
        c, inv = m.case, m.case.inventory
        self.measured, self.inventory, self.hosts = m, inv, list(inv["hosts"])
        services = [*c.instances, *inv["partners"]]
        self.instances = [(s, i) for s in services for i in (c.instances.get(s) or [s])]
        self.of = {s: slice(*self._range([q for q, _ in self.instances], s)) for s in services}
        self.host = np.array([self.hosts.index(c.host_of[i]) if i in c.host_of else -1 for _, i in self.instances])
        self.cores = np.array([float(v["cores"]) for v in inv["hosts"].values()])
        self.ops = [(s, op) for s in c.instances for op in m.ops_of[s]] + [
            (p, op) for p, v in inv["partners"].items() for op in v["operations"]
        ]
        self.number = {o: k for k, o in enumerate(self.ops)}
        size = lambda s: self.of[s].stop - self.of[s].start  # noqa: E731
        self.seats, at = [], 0
        for s, _ in self.ops:
            self.seats.append(slice(at, at + size(s)))
            at += size(s)
        self.n_seats = at
        self.seat_instance = np.concatenate([np.arange(self.of[s].start, self.of[s].stop) for s, _ in self.ops])
        self.seat_op = np.concatenate([np.full(size(s), k) for k, (s, _) in enumerate(self.ops)])
        self.on_host = np.zeros((len(self.instances), len(self.hosts)))
        self.on_host[self.host >= 0, self.host[self.host >= 0]] = 1
        self.sockets, self.socket_link, at = {}, [], 0
        pairs = [(s, t) for s, v in inv["services"].items() for t in v.get("connections", {})]
        pairs += [
            ("gateway", s)
            for s in sorted(
                {q["call"].split(".")[0] for calls in inv["services"]["gateway"]["operations"].values() for q in calls}
            )
        ]
        for link in pairs:
            self.sockets[link] = slice(at, at + size(link[0]))
            self.socket_link += [link] * size(link[0])
            at += size(link[0])
        self.n_calls = 0
        self.calls = [self._calls(s, op) if s in inv["services"] else [] for s, op in self.ops]
        self.order, seen = [], set()

        def visit(k):  # the called operations before the callers
            if k not in seen:
                seen.add(k)
                for q in self.calls[k]:
                    if q.kind != "begin":
                        visit(q.target)
                self.order.append(k)

        for k in range(len(self.ops)):
            visit(k)
        self.ends = [
            (e, self.number["gateway", v["operation"].split(".")[1]], v["objective_ms"] / 1000)
            for e, v in inv["endpoints"].items()
        ]
        self.prefers_idle = {s: v["balancing"] != "in turn" for s, v in inv["services"].items()}

    @staticmethod
    def _range(names: list, name: str) -> tuple[int, int]:
        return names.index(name), names.index(name) + names.count(name)

    def _calls(self, s: str, op: str) -> list[Call]:
        """The outline of an operation; a call with a cache in front of it becomes three."""
        out, open_ = [], None
        for q in self.inventory["services"][s]["operations"][op]:
            if "begin" in q:
                open_ = q["begin"]
                out.append(Call("begin", -1, self.sockets[s, open_], 0))
            elif "commit" in q:
                out.append(Call("commit", self.number[open_, "commit"], self.sockets[s, open_], 0, inside=True))
                open_ = None
            else:
                to, name = q["call"].split(".", 1)
                locks = self.inventory["databases"].get(to, {}).get("statements", {}).get(name, {}).get("locks_row_of", "")
                d = dict(
                    target=self.number[to, name],
                    sockets=self.sockets[s, to],
                    number=0,
                    timeout=q["timeout_s"],
                    retries=q["retries"],
                    optional=q.get("optional", False),
                )
                if "unless_in_cache" in q:
                    cache = q["unless_in_cache"].split("/")[0]
                    side = dict(sockets=self.sockets[s, cache], number=0, timeout=q["timeout_s"], optional=True)
                    out += [
                        Call("get", self.number[cache, "get"], **side),
                        Call("fill", cache=cache, **d),
                        Call("set", self.number[cache, "set"], **side),
                    ]
                else:
                    out.append(Call("call", parallel=q.get("parallel", 0), inside=to == open_, locks=locks, **d))
        for q in out:
            q.number, self.n_calls = self.n_calls, self.n_calls + 1
        return out

    # -- parameters

    def parameters(self, sets: list[tuple[float, tuple[Change, ...]]]) -> SimpleNamespace:
        """For every (factor on the traffic, changes): the system as it was at the beginning of the hour, but with these."""
        m, inv = self.measured, self.inventory
        nS, nI, nO = len(sets), len(self.instances), len(self.ops)
        many = lambda x: np.repeat(np.asarray(x, float)[None], nS, axis=0)  # noqa: E731
        workers = [
            inv["services"][s]["workers"]
            if s in inv["services"]
            else 1
            if s in inv["caches"]
            else 400
            if s in inv["databases"]
            else 1e5
            for s, _ in self.instances
        ]
        made = np.ones(self.n_calls)
        for (s, op), calls in zip(self.ops, self.calls):
            for before, q in zip([None, *calls], calls):
                if q.kind in ("call", "fill"):
                    to, name = self.ops[q.target]
                    made[q.number] = (
                        m.gets.get((s, op, to), 1.0) if to in inv["caches"] else m.made.get((f"{s}.{op}", f"{to}.{name}"), 0.0)
                    )
                if q.kind == "fill":
                    made[before.number], made[q.number + 1] = (
                        max(m.gets.get((s, op, q.cache), 1.0), made[q.number]),
                        made[q.number],
                    )
        level = np.array([f for f, _ in sets])[:, None]
        gc = np.array(
            [
                (
                    *m.gc[i],
                    *(inv["services"][s]["garbage_collection"][k] for k in ("pause_ms", "pause_ms_per_live_gb", "threads")),
                )
                if i in m.gc
                else (0,) * 5
                for s, i in self.instances
            ]
        )
        partner = np.array([m.partner_ms.get(o, (0.0, 0.0)) for o in self.ops])
        a, b = np.meshgrid(self.host, self.host, indexing="ij")
        zone = np.array([v["zone"] for v in inv["hosts"].values()])
        trip = np.where(
            (a < 0) | (b < 0),
            0.0,
            np.where(a == b, m.trip["same host"], np.where(zone[a] == zone[b], m.trip["same zone"], m.trip["other zone"])),
        )
        p = SimpleNamespace(
            cpu=many([m.cpu_ms.get(s, {}).get(op, 0.0) / 1000 for s, op in self.ops]),
            reads=np.array([m.reads.get(s, {}).get(op, 0.0) for s, op in self.ops]),
            read=many([x / 1000 for x in m.read_ms.values()]),
            partner=many(partner[:, 0] / 1000),
            partner_var=many(partner[:, 1] / 1e6),
            workers=many(workers),
            pool=many([inv["services"][s].get("connections", {}).get(t, 1000) for s, t in self.socket_link]),
            made=many(made),
            rate=many([m.rate[e] for e, _, _ in self.ends]) * level,
            factor=np.ones((nS, nI)),
            broken=np.zeros((nS, nI)),
            error=np.zeros((nS, nO)),
            blocked=np.zeros((nS, nO)),
            background=np.zeros((nS, len(self.hosts))),
            trip=many(trip / 1000),
            trip_var=np.zeros((nS, nI, nI)),
            stop=many(gc[:, 0]) * level,
            pause=many((gc[:, 2] + gc[:, 3] * gc[:, 1] / 1000) / 1000),
            collectors=many(gc[:, 4]),
        )
        for k, (_, changes) in enumerate(sets):
            for x in changes:
                self._apply(p, k, x, a, b, zone)
        return p

    def _apply(self, p: SimpleNamespace, k: int, x: Change, a: np.ndarray, b: np.ndarray, zone: np.ndarray):
        inv = self.inventory
        mine = np.array([j for j, (s, i) in enumerate(self.instances) if x.where in (s, i)], int)
        if x.what == "slower_code":
            if "cost" in x.more:
                for op, ms in x.more["cost"].items():
                    p.cpu[k, self.number[x.where, op]] = ms / 1000
            else:
                p.factor[k, mine] = x.after / x.before
        elif x.what == "more_calls":
            target = self.number[tuple(x.more["call"].split(".", 1))]
            for q in self.calls[self.number[tuple(x.more["operation"].split(".", 1))]]:
                if q.target == target and q.kind == "fill":
                    p.made[k, q.number - 1 : q.number + 2] *= x.after / max(x.before, 1e-9)
                elif q.target == target:
                    p.made[k, q.number] = x.after
        elif x.what == "errors":
            if x.where in self.of:
                for op, share in x.more["share"].items():
                    p.error[k, self.number[x.where, op]] = share
            else:
                p.broken[k, mine] = x.after
        elif x.what == "leak":
            for j in mine:
                g = inv["services"][self.instances[j][0]]["garbage_collection"]
                p.stop[k, j], p.pause[k, j] = (
                    min(x.more["gc"], 0.95),
                    (g["pause_ms"] + g["pause_ms_per_live_gb"] * x.after / 1000) / 1000,
                )
        elif x.what == "smaller_pool":
            if x.more["to"] is None:
                p.workers[k, mine] = x.after
            else:
                p.pool[k, self.sockets[x.where, x.more["to"]]] = x.after
        elif x.what == "colder_cache":
            for q in (q for calls in self.calls for q in calls if q.cache == x.where):
                asked, missed = p.made[k, q.number - 1], p.made[k, q.number]
                more = missed * x.after / x.before if x.before > 0.02 else missed + (asked - missed) * x.after
                p.made[k, q.number : q.number + 2] = min(asked, more)
        elif x.what == "slower_disk":
            p.read[k, list(self.measured.read_ms).index(x.where)] = x.after / 1000
        elif x.what == "blocked_table":
            for op in x.more["ops"]:
                p.blocked[k, self.number[x.where, op]] = 1
        elif x.what == "busy_host":
            p.background[k, self.hosts.index(x.where)] += x.after
        elif x.what == "slower_network":
            there = (a >= 0) & (b >= 0)
            if x.where in self.hosts:
                hit = there & ((a == self.hosts.index(x.where)) != (b == self.hosts.index(x.where)))
            else:
                u, v = x.where.split()[1::3]
                hit = there & (((zone[a] == u) & (zone[b] == v)) | ((zone[a] == v) & (zone[b] == u)))
            p.trip[k] += hit * x.more["extra"] / 1000
            if x.more["lost"]:
                p.trip_var[k] += hit * x.more["extra"] / 1000 * RESEND / 1000 * 1.2
        elif x.what == "slower_partner":
            for op, ms in x.more["ms"].items():
                j = self.number[x.where, op]
                p.partner_var[k, j] *= (ms / 1000 / p.partner[k, j]) ** 2
                p.partner[k, j] = ms / 1000
        elif x.what == "more_traffic":
            p.rate[k, [e for e, _, _ in self.ends].index(x.where)] *= x.after / x.before

    # -- solving

    def users(self, sets: list[tuple[float, tuple[Change, ...]]], rounds: int = 45) -> np.ndarray:
        """For every (factor on the traffic, changes): share of bad requests at every endpoint, once the system has settled.

        How long everything takes depends on how busy everything is, and the other way round: both are calculated in turn,
        and every value moves half way to its new one. The traffic rises to its level in the first rounds, because a system that
        retries can stay overloaded with traffic that would never have overloaded it."""
        p, inv = self.parameters(sets), self.inventory
        nS, nI, disks = len(sets), len(self.instances), list(self.measured.read_ms)
        z = SimpleNamespace(
            mean=np.full((nS, self.n_seats), 1e-3),
            var=np.zeros((nS, self.n_seats)),
            fail=np.zeros((nS, self.n_seats)),
            rate=np.zeros((nS, self.n_seats)),
            queue=np.zeros((nS, nI)),
            queue_var=np.zeros((nS, nI)),
            served=np.ones((nS, nI)),
            wait=np.zeros((nS, len(self.socket_link))),
            lost=np.zeros((nS, len(self.socket_link))),
            slow=np.ones((nS, len(self.hosts))),
            disk=np.zeros((nS, len(disks))),
            rows={},
        )
        for (_, k, _), r in zip(self.ends, p.rate.T):
            z.rate[:, self.seats[k]] = r[:, None] / (self.seats[k].stop - self.seats[k].start)
        # jobs that can be there at the same time: the workers on a host, the connections to a database
        reach = {
            t: p.pool[:, [j for j, (_, q) in enumerate(self.socket_link) if q == t]].sum(axis=1)
            for t in [*inv["databases"], *inv["caches"]]
        }
        guests = (
            2
            + np.stack(
                [reach[s] if s in reach else np.minimum(p.workers[:, k], 100) for k, (s, _) in enumerate(self.instances)],
                axis=1,
            )
            @ self.on_host
        )
        jobs = np.arange(1, 161)
        shared = jobs * np.minimum(1.0, self.cores[:, None] / (jobs + p.background[..., None]))
        at_once = np.minimum(jobs, np.array([float(inv["databases"][d]["disk_channels"]) for d in disks])[:, None])
        readers = np.stack([np.maximum(reach[d], 2.0) for d in disks], axis=1)
        reading = [np.isin(self.seat_op, [k for k, (s, _) in enumerate(self.ops) if s == d]) for d in disks]
        for turn in range(rounds):
            z.traffic = p.rate * min(1.0, 0.6 + 0.4 * turn / 15)
            going = z.rate * z.served[:, self.seat_instance]  # requests that get a worker
            load = np.zeros((nS, nI))
            for k, (s, _) in enumerate(self.ops):
                load[:, self.of[s]] += going[:, self.seats[k]] * p.cpu[:, k, None] * p.factor[:, self.of[s]]
            z.load = (load + p.stop * p.collectors) @ self.on_host
            z.slow = (z.slow + slowdown(z.load, shared, guests)) / 2
            reads = np.stack([(z.rate[:, q] * p.reads[self.seat_op[q]]).sum(axis=1) for q in reading], axis=1)
            z.disk = (
                z.disk + (slowdown(reads * p.read, at_once, readers) - 1) * p.read * 0.75
            ) / 2  # reads vary less than exponential times
            self._round(p, z, going, first=turn == 0)
        out = np.zeros((nS, len(self.ends)))
        for j, (_, k, objective) in enumerate(self.ends):
            i, q = self.of["gateway"], self.seats[k]
            late, _, _ = limited(z.mean[:, q] + z.queue[:, i], z.var[:, q] + z.queue_var[:, i], objective)
            out[:, j] = (1 - (1 - z.fail[:, q]) * (1 - late)).mean(axis=1)
        self.last = z
        return out

    def _round(self, p: SimpleNamespace, z: SimpleNamespace, going: np.ndarray, first: bool):
        work, square, taken = (
            np.zeros_like(z.wait) for _ in range(3)
        )  # connections in use, the same with squared times, connections taken per s
        mean, var, fail, sent, held = np.empty_like(z.mean), np.empty_like(z.mean), np.empty_like(z.mean), {}, {}
        for k in self.order:  # how long does everything take?
            q = self.seats[k]
            mean[:, q], var[:, q], fail[:, q], sent[k] = self._time(k, p, z, going[:, q], work, square, taken, held)
        old = 0.0 if first else 0.5
        z.mean, z.var, z.fail = old * z.mean + (1 - old) * mean, old * z.var + (1 - old) * var, (z.fail + fail) / 2
        flow = np.zeros_like(z.rate)  # how often is everything called?
        for j, (_, k, _) in enumerate(self.ends):
            flow[:, self.seats[k]] += z.traffic[:, j, None] / (self.seats[k].stop - self.seats[k].start)
        for k in reversed(self.order):
            calls, good = sent[k]
            r = flow[:, self.seats[k]] * z.served[:, self.of[self.ops[k][0]]] * good
            for q, times, share, one, two in calls:
                x = r * times
                if not q.inside:
                    work[:, q.sockets] += x * one
                    square[:, q.sockets] += x * two
                    taken[:, q.sockets] += x
                    x = x * (1 - z.lost[:, q.sockets])
                flow[:, self.seats[q.target]] += (x[:, :, None] * share).sum(axis=1)
        z.rate = (z.rate + flow) / 2
        taken = np.maximum(taken, 1e-9)
        w, _ = waiting(taken, work / taken, p.pool, np.clip(square * taken / np.maximum(work, 1e-12) ** 2 - 1, 0.2, 40))
        z.wait = (z.wait + np.minimum(w, PATIENCE)) / 2
        z.lost = (z.lost + np.where(work > p.pool, 1 - p.pool / np.maximum(work, 1e-9), 0.0)) / 2
        for (d, table), x in held.items():
            statements = self.inventory["databases"][d]["statements"]
            hot = sum(r * statements[op].get("hot_share", 0.0) for r, _, op in x) / self.inventory["databases"][d][
                "hot_rows"
            ].get(table, 1)
            w, _ = waiting(hot, sum(r * h for r, h, _ in x) / np.maximum(sum(r for r, _, _ in x), 1e-9), np.ones(len(hot)), 0.5)
            z.rows[d, table] = (z.rows.get((d, table), 0.0) + w) / 2
        busy, arrive, spread = (np.zeros_like(z.queue) for _ in range(3))
        for k, (s, _) in enumerate(self.ops):
            i, q = self.of[s], self.seats[k]
            busy[:, i] += z.rate[:, q] * z.mean[:, q]
            arrive[:, i] += z.rate[:, q]
            spread[:, i] += z.rate[:, q] * (z.var[:, q] + z.mean[:, q] ** 2)
        arrive = np.maximum(arrive, 1e-9)
        w, c = waiting(arrive, busy / arrive, p.workers, np.clip(spread * arrive / np.maximum(busy, 1e-12) ** 2 - 1, 0.2, 8))
        z.queue = (z.queue + w) / 2
        z.queue_var = np.where(c > 1e-9, z.queue**2 * (2 / np.maximum(c, 0.05) - 1), 0.0)
        z.served = (z.served + np.minimum(1.0, p.workers / np.maximum(busy, 1e-9))) / 2

    def _time(self, k: int, p: SimpleNamespace, z: SimpleNamespace, going: np.ndarray, work, square, taken, held):
        """Mean and variance of the time that operation k takes, the share that fails, and the calls that it makes."""
        s, op = self.ops[k]
        i = self.of[s]
        stop, h = p.stop[:, i], self.host[i]
        own = p.cpu[:, k, None] * p.factor[:, i] * (z.slow[:, h] if h[0] >= 0 else 1.0) / np.maximum(1 - stop, 0.05)
        m, v = own + p.partner[:, k, None], 0.5 * own**2 + p.partner_var[:, k, None]
        if p.reads[k] > 0:
            j = list(self.measured.read_ms).index(s)
            x, w, n = p.read[:, j, None], z.disk[:, j, None], p.reads[k]
            m, v = m + n * (x + w), v + n * (0.5 * x * x + w * w) + (0.3 * n * (x + w)) ** 2
        lock = self.inventory["databases"].get(s, {}).get("statements", {}).get(op, {})
        if lock:
            hot = lock.get("hot_share", 0.0)
            w = np.broadcast_to(z.rows.get((s, lock["locks_row_of"]), 0.0), len(m))[:, None]
            m, v = m + hot * w + NEVER * p.blocked[:, k, None], v + hot * 2 * w * w - (hot * w) ** 2
        stand = stop * p.pause[:, i] / 2  # an answer that comes during a collection waits for its end
        alive, groups, rows, sent = np.ones_like(m), {}, [], []
        for q in self.calls[k]:
            wait, lost = z.wait[:, q.sockets], z.lost[:, q.sockets]
            if q.kind == "begin":
                m, v, alive = m + alive * wait, v + alive * wait**2, alive * (1 - lost)
                begun, opened = m, alive
                continue
            n, t = p.made[:, q.number, None], self.ops[q.target][0]
            tries, share, one, two, bad, gone = self._attempts(q, t, i, p, z, stand, z.rate[:, self.seats[k]] * n)
            each, each_var = (
                tries * one + (tries - 1) * PAUSE,
                tries * np.maximum(two - one**2, 0) + (q.retries > 0) * bad * (1 - bad) * one**2,
            )
            if not q.inside:
                each, each_var, gone = each + tries * wait, each_var + tries * wait**2, 1 - (1 - gone) * (1 - lost)
            if q.optional:
                gone = np.zeros_like(gone)
            sent.append((q, alive * n * tries, share, one, two))
            if q.locks and q.inside:
                rows.append((q, m))
            part = each_var * n + (n % 1) * (1 - n % 1) * each**2
            if q.parallel:  # all at the same time, also if one of them is made several times
                once = np.minimum(n, 1.0)
                groups.setdefault(q.parallel, []).append(
                    (
                        once * each,
                        each_var * once + once * (1 - once) * each**2,
                        (1 - gone) ** n,
                        np.maximum(n, 1.0) * np.ones_like(m),
                    )
                )
            else:
                m, v, alive = m + alive * n * each, v + alive * part, alive * (1 - gone) ** n
            if q.kind == "commit":
                work[:, q.sockets] += going * (m - begun)
                square[:, q.sockets] += going * 1.3 * (m - begun) ** 2
                taken[:, q.sockets] += going * opened
                for lock, since in rows:
                    held.setdefault((t, lock.locks), []).append(
                        (going.sum(axis=1), (m - since).mean(axis=1), self.ops[lock.target][1])
                    )
                rows = []
        for parts in groups.values():  # until the last answer is there: the longest of several times
            a, b, _, times = (np.stack(x) for x in zip(*parts))
            top, at = a.max(axis=0), a.argmax(axis=0)[None]
            b_top = np.take_along_axis(b, at, 0)[0]
            rivals = (times * np.exp(-((top - a) ** 2) / np.maximum(b + b_top, 1e-12))).sum(
                axis=0
            )  # so many can be the last one
            m, v = m + alive * (top + ndtri((rivals - 0.375) / (rivals + 0.25)) * np.sqrt(b.max(axis=0))), v + b_top
            for x in parts:
                alive = alive * x[2]
        good = (1 - p.error[:, k, None]) * (1 - p.broken[:, i])
        return good * m, good * (v + m * m) - (good * m) ** 2, 1 - good * alive, (sent, good)

    def _attempts(self, q: Call, t: str, i: slice, p: SimpleNamespace, z: SimpleNamespace, stand: np.ndarray, rate: np.ndarray):
        """One call with its retries: number of attempts, share per called instance, first and second moment of the time of an
        attempt, chance that an attempt fails, chance that all fail."""
        j, seats = self.of[t], self.seats[q.target]
        a = p.trip[:, i, j] + (z.queue[:, j] + z.mean[:, seats])[:, None] + stand[:, :, None]
        b = p.trip_var[:, i, j] + (z.queue_var[:, j] + z.var[:, seats])[:, None]
        late, one, two = limited(a, b, q.timeout) if q.timeout else (np.zeros_like(a), a, a * a + b)
        f, n = 1 - (1 - z.fail[:, None, seats]) * (1 - late), a.shape[2]
        share = np.full(a.shape, 1 / n)
        idle = n > 1 and self.prefers_idle.get(t)
        if idle:  # the more is going on, the more goes to those that answer fast
            much = (rate[:, :, None] * one / n).mean(axis=2, keepdims=True)
            much, speed = much / (1 + much), 1 / np.maximum(one, 1e-4)
            share = (1 - much) * share + much * speed / speed.sum(axis=2, keepdims=True)
        bad = (f * share).sum(axis=2)
        # the next attempt goes to the one that nobody waits for, that is again to one that fails at once; or to the one whose
        # turn it is, and that can be the same if others had theirs in the meantime
        if n == 1 or idle:
            twice = bad * bad
        else:
            w = np.exp(2j * np.pi * np.arange(n) / n)
            again = np.real(w * np.exp(rate[:, :, None] * PAUSE * (w - 1))).mean(axis=2, keepdims=True)
            twice = (f * share * (again * f + (1 - again) * (f.sum(axis=2, keepdims=True) - f) / (n - 1))).sum(axis=2)
        tries = 1 + (q.retries > 0) * bad + (q.retries > 1) * twice
        gone = bad if q.retries == 0 else twice if q.retries == 1 else twice * bad
        return tries, share, (one * share).sum(axis=2), (two * share).sum(axis=2), bad, gone


# ---- the answer --------------------------------------------------------------------------------------------------------


ENOUGH = 0.10  # share of bad requests that sets off the alarm
TRAFFIC = (0.8, 0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.2, 1.35)  # over what there was at the alarm
CLOSE = 1.1  # pairs that stand more than this are not looked at any further


def measure(case: Case) -> Measured:
    m = Measured(case)
    m.misses()
    m.calls_per_request()
    m.keys_per_request()
    m.cached_calls()
    Processors(m)
    m.own_errors()
    m.leaks()
    m.pools()
    m.disks()
    m.blocked_tables()
    m.partners()
    m.traffic()
    network(m)
    return m


def moment(case: Case, x: Change) -> float:
    """What people do on purpose is in the log, up to 20 s before it has an effect; and some effects come slowly."""
    if x.what in (
        "slower_disk",
        "busy_host",
        "slower_network",
        "slower_partner",
        "more_traffic",
        "slower_code",
        "more_calls",
        "errors",
        "leak",
    ):
        return x.since
    late = 1200 if x.what == "colder_cache" else 60
    entries = [e["time"] + 10 for e in case.log if e["component"] == x.where and -late <= e["time"] + 10 - x.since <= 30]
    return min(entries, key=lambda t: abs(t - x.since)) if entries else x.since


def stands(bad: np.ndarray) -> float:
    """How much of the traffic at the alarm the system stands before a tenth of the requests is bad. bad: per TRAFFIC."""
    k = int(np.argmax(bad >= ENOUGH)) if (bad >= ENOUGH).any() else -1
    if k <= 0:
        return TRAFFIC[0] - 0.05 if k == 0 else TRAFFIC[-1] + 0.05 - 0.2 * float(bad[-1])
    a, b = max(bad[k - 1], 1e-3), bad[k]
    return TRAFFIC[k - 1] + (TRAFFIC[k] - TRAFFIC[k - 1]) * float((np.log(ENOUGH) - np.log(a)) / (np.log(b) - np.log(a)))


def shares(m: Measured, runs: list[tuple[float, tuple[Change, ...]]]) -> np.ndarray:
    """For every (factor on the traffic at the alarm, changes): the share of bad requests at the endpoint of the alarm, if
    nothing but these changes had happened. Half of the share at another endpoint counts as well, because it is not
    certain which one is first."""
    model, end, alarm = Model(m), m.alarm_cell, m.case.alarm
    level = float(np.nanmedian(m.common[max(0, end - 4) : end]))
    here = [e for e, _, _ in model.ends].index(alarm["endpoint"])
    bad = model.users([(level * f, x) for f, x in runs])
    return np.maximum(bad[:, here], 0.5 * bad.max(axis=1))


def limits(m: Measured, sets: list[tuple[Change, ...]]) -> list[float]:
    """How much of the traffic at the alarm does the system stand if nothing but the changes of a set had happened?"""
    return (
        [stands(x) for x in shares(m, [(f, x) for x in sets for f in TRAFFIC]).reshape(len(sets), len(TRAFFIC))] if sets else []
    )


def decide(m: Measured, explain: bool = False) -> tuple[Change, ...]:
    """The traffic there was has to lie between what the system stands with the causes and what it stands with a part of them."""
    late = m.case.alarm["time"]
    usual = float(np.nanmedian(m.common[max(0, m.alarm_cell - 4) : m.alarm_cell]))
    found = sorted((x for x in m.changes if x.since <= late < x.until + 240), key=lambda x: x.since)
    small, large = [()] + [(x,) for x in found], [(x, y) for x, y in combinations(found, 2) if x.until > y.since + CELL]
    # one level of the traffic is enough to see which pairs matter at all
    first = shares(m, [(f, x) for x in small for f in TRAFFIC] + [(CLOSE, x) for x in large])
    limit = [stands(x) for x in first[: len(small) * len(TRAFFIC)].reshape(len(small), len(TRAFFIC))]
    matter = [x for x, bad in zip(large, first[len(small) * len(TRAFFIC) :]) if bad >= ENOUGH] or large
    stand = dict(zip(small + matter, limit + limits(m, matter)))
    for x, q in stand.items():
        if explain:
            print(f"   stands {q:.2f}   " + (" + ".join(map(str, x)) or "no change"))
        last = max((y.since for y in x), default=late)
        if late - last > 150 and all(y.what != "leak" for y in x):  # why was there no alarm right after it?
            then = float(np.nanmedian(m.common[int(last // CELL) + 6 : int(last // CELL) + 14])) / usual
            stand[x] = max(q, 1.2) if q < 0.85 * then else q

    def between(x):
        less = min((stand[y] for y in stand if set(y) < set(x)), default=9.0)
        # with every cause it is at least a tenth less than there was, without one a tenth more: a change that hardly matters is none
        return min(1 - stand[x], less - 1) if less - stand[x] > 0.15 else -9.0, -stand[x]

    return max(stand, key=between)


def find_causes(folder: Path, explain: bool = False) -> dict:
    case = Case(folder)
    m = measure(case)
    return {"causes": [{"where": x.where, "what": x.what, "since": round(moment(case, x))} for x in decide(m, explain)]}


if __name__ == "__main__":
    warnings.simplefilter("ignore", RuntimeWarning)  # a missing scrape is an empty cell
    answer = find_causes(Path(sys.argv[1]), "--explain" in sys.argv)
    if "--explain" in sys.argv:
        print(answer)
    else:
        Path(sys.argv[2]).write_text(json.dumps(answer) + "\n")
