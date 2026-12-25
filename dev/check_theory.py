"""Compares the simulation with queueing theory. Nothing is fitted.

    python dev/check_theory.py

Each check is a system so small that its mean values are known exactly (or, for the cache, to a good approximation).
"""

from __future__ import annotations

import sys
from math import factorial
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "simulation"))
from system import Cached, Call, Compiled, Cpu, Lock, Read, Service, System, Wait  # noqa: E402

HOUR = 3600.0


def run(services, endpoints, cores=64, seconds=4 * HOUR, **more):
    hosts = {"h1": (cores, "a"), "h2": (64, "a"), "h3": (64, "a")}
    return Compiled(System(7, hosts, services, endpoints, jitter_ms=0.0, **more)).run(start=300.0, end=300.0 + seconds)


def latency(r, endpoint=0):
    keep = (r.time > 300) & (r.endpoint == endpoint)
    return r.latency[keep].mean()


def erlang_c(servers: int, load: float) -> float:
    """Probability that somebody who comes has to wait."""
    top = load**servers / factorial(servers) * servers / (servers - load)
    return top / (sum(load**k / factorial(k) for k in range(servers)) + top)


def workers():
    n, rate, mean = 12, 95.0, 0.1
    r = run({"a": Service("service", ["h1"], n, 10**6, ops={"x": [Wait(0, 1000 * mean, 1)]})}, {"e": ("a", "x", rate, 9)})
    return latency(r) - mean, erlang_c(n, rate * mean) / (n / mean - rate)


def cores():
    n, rate, mean = 4, 330.0, 0.01
    r = run({"a": Service("service", ["h1"], 10**6, ops={"x": [Cpu(1000 * mean, 1)]})}, {"e": ("a", "x", rate, 9)}, cores=n)
    return latency(r), mean + erlang_c(n, rate * mean) / (n / mean - rate)


def one_core_shared():  # the mean depends on the mean CPU time only, not on its distribution
    rate, mean = 80.0, 0.01
    r = run({"a": Service("service", ["h1"], 10**6, ops={"x": [Cpu(1000 * mean, 4)]})}, {"e": ("a", "x", rate, 9)}, cores=1)
    return latency(r), mean / (1 - rate * mean)


def disk():  # Pollaczek and Khinchine; a read is the sum of two exponential times
    rate, mean = 700.0, 0.001
    r = run(
        {"d": Service("database", ["h1"], 10**6, channels=1, disk_ms=1000 * mean, ops={"x": [Read(1)]})},
        {"e": ("d", "x", rate, 9)},
        seconds=HOUR,
    )
    return latency(r) - mean, rate * 1.5 * mean**2 / (2 * (1 - rate * mean))


def row_lock():
    rate, mean = 60.0, 0.01
    r = run(
        {"d": Service("database", ["h1"], 10**6, ops={"x": [Lock("t", 1.0), Wait(0, 1000 * mean, 2)]})},
        {"e": ("d", "x", rate, 9)},
        tables={("d", "t"): 1},
    )
    return latency(r) - mean, rate * 1.5 * mean**2 / (2 * (1 - rate * mean))


def cache():  # Che: a key is in the cache if it was asked for within the last T; T from the size of the cache
    keys, exponent, size, rate = 50000, 0.9, 5000, 400.0
    r = run(
        {
            "a": Service("service", ["h1"], 10**6, ops={"x": [Cached("c", "s", "d", "q")]}),
            "c": Service("cache", ["h2"], 1, 10**6, capacity=size, ops={"get": [Cpu(0.02)], "set": [Cpu(0.02)]}),
            "d": Service("database", ["h3"], 10**6, ops={"q": [Cpu(0.1)]}),
        },
        {"e": ("a", "x", rate, 9)},
        spaces={("c", "s"): (keys, exponent, 0.0)},
        seconds=HOUR,
    )
    t, x = r.samples["c-1"]
    names = r.compiled.columns("c")
    half = len(t) // 2
    gets, hits = (x[-1, names.index(n)] - x[half, names.index(n)] for n in ("gets", "hits"))
    p = np.arange(1, keys + 1) ** -exponent
    p /= p.sum()
    low, high = 0.0, 1e9
    for _ in range(100):
        middle = (low + high) / 2
        low, high = (middle, high) if (1 - np.exp(-p * middle)).sum() < size else (low, middle)
    return hits / gets, (p * (1 - np.exp(-p * low))).sum()


def attempts():  # each attempt fails with probability p, up to two more follow
    p = 0.4
    r = run(
        {
            "a": Service("service", ["h1"], 10**6, ops={"x": [Call("b", "y", retries=2, backoff=0.01)]}),
            "b": Service("service", ["h2"], 10**6, ops={"y": [Cpu(0.1)]}, own_error={"y": p}),
        },
        {"e": ("a", "x", 100.0, 9)},
        seconds=HOUR,
    )
    x = r.samples["a-1"][1][-1]
    names = r.compiled.columns("a")
    made = x[names.index("ok >b")] + x[names.index("bad >b")]
    return made / len(r.time), 1 + p + p * p


def little():  # busy workers = requests per second times time per request, here with a service that waits for another one
    r = run(
        {
            "a": Service("service", ["h1"], 40, 10**6, connections={"b": 25}, ops={"x": [Cpu(2), Call("b", "y"), Cpu(1)]}),
            "b": Service("service", ["h2"], 30, 10**6, ops={"y": [Cpu(3), Wait(20, 60)]}),
        },
        {"e": ("a", "x", 200.0, 9)},
        seconds=HOUR,
        cores=2,
    )
    t, x = r.samples["a-1"]
    names = r.compiled.columns("a")
    done, secs = (x[-1, names.index(n)] - x[0, names.index(n)] for n in ("ok x", "secs x"))
    return x[:, names.index("busy")].mean(), done / (t[-1] - t[0]) * secs / done * 1e-9


CHECKS = [
    ("waiting for a worker, 12 workers", workers, "Erlang C", 0.03),
    ("4 cores shared by all threads", cores, "Erlang C", 0.02),
    ("1 core shared by all threads", one_core_shared, "D / (1 - utilization)", 0.02),
    ("waiting for the disk", disk, "Pollaczek-Khinchine", 0.03),
    ("waiting for a row", row_lock, "Pollaczek-Khinchine", 0.04),
    ("hit ratio of an LRU cache", cache, "Che", 0.01),
    ("attempts per call", attempts, "1 + p + p^2", 0.01),
    ("busy workers", little, "Little", 0.03),
]


def main() -> int:
    bad = 0
    for name, check, theory, tolerance in CHECKS:
        got, want = check()
        fine = abs(got / want - 1) < tolerance
        bad += not fine
        print(
            f"{'ok ' if fine else 'BAD'} {name:36s} simulation {got:10.6f}   {theory:22s} {want:10.6f}   ratio {got / want:.3f}",
            flush=True,
        )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
