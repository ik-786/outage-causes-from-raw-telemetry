"""What monitoring keeps of an hour: metrics every 15 s, a sample of traces, a log of changes, the inventory, the alarm.

None of it is perfect: the inventory is a week old, one of the services writes no spans, scrapes are missing, clocks are off.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import random
from pathlib import Path

import numpy as np
import system as S
from changes import WARMUP

LOST = 0.01  # share of scrapes that failed


def describe(system: S.System, moved: dict[str, str]) -> dict:
    """system.json: what the people who run the system wrote down about it. moved: instance -> the host on which it was then."""
    out = {
        "hosts": {h: {"cores": c, "zone": z} for h, (c, z) in system.hosts.items()},
        "services": {},
        "databases": {},
        "caches": {},
        "partners": {},
        "endpoints": {
            e: {"operation": f"{sv}.{op}", "objective_ms": round(objective * 1000)}
            for e, (sv, op, _, objective) in system.endpoints.items()
        },
    }
    for name, v in system.services.items():
        if v.kind == "database":
            out["databases"][name] = {
                "host": v.hosts[0],
                "disk_channels": v.channels,
                "statements": {op: statement(v.ops[op]) for op in v.ops if op != "commit"},
                "hot_rows": {t: n for (db, t), n in system.tables.items() if db == name and n > 1},
            }
        elif v.kind == "cache":
            out["caches"][name] = {
                "host": v.hosts[0],
                "capacity": v.capacity,
                "ttl_s": {k: ttl or None for (c, k), (_, _, ttl) in system.spaces.items() if c == name},
            }
        elif v.kind == "external":
            out["partners"][name] = {"operations": list(v.ops)}
        else:
            whole = lambda x: int(x) if x == int(x) else x  # noqa: E731
            d = {
                "instances": {i: moved.get(i, h) for i, h in zip(system.instances(name), v.hosts)},
                "workers": v.workers,
                "balancing": ("in turn", "fewest open")[v.balance],
            }
            if v.connections:
                d["connections"] = dict(v.connections)
            if v.heap:
                d["garbage_collection"] = {
                    "heap_mb": whole(v.heap),
                    "allocated_mb_per_request": whole(v.alloc),
                    "pause_ms": whole(v.gc_ms),
                    "pause_ms_per_live_gb": whole(v.gc_ms_per_gb),
                    "threads": v.gc_threads,
                }
            d["operations"] = {op: [q for q in map(outline, body) if q] for op, body in v.ops.items()}
            out["services"][name] = d
    return out


def statement(body: list) -> dict:
    lock = next((st for st in body if isinstance(st, S.Lock)), None)
    return ({"locks_row_of": lock.table} | ({"hot_share": lock.hot} if lock.hot else {})) if lock else {}


def pretty(x, depth: int = 0) -> str:
    """JSON with everything on one line that fits on one."""
    line = json.dumps(x)
    if len(line) + depth <= 150 or not isinstance(x, (dict, list)):
        return line
    pad = " " * (depth + 1)
    if isinstance(x, dict):
        return (
            "{\n" + ",\n".join(f"{pad}{json.dumps(k)}: {pretty(v, depth + 1)}" for k, v in x.items()) + "\n" + " " * depth + "}"
        )
    return "[\n" + ",\n".join(pad + pretty(v, depth + 1) for v in x) + "\n" + " " * depth + "]"


def outline(st) -> dict | None:
    """The calls of an operation in their order; nobody has written down how often they are made or how long they take."""
    if isinstance(st, S.Begin):
        return {"begin": st.db}
    if isinstance(st, S.Commit):
        return {"commit": st.db}
    if not isinstance(st, (S.Call, S.Cached)):
        return None
    d = {"call": f"{st.to}.{st.op}"}
    if isinstance(st, S.Cached):
        d["unless_in_cache"] = f"{st.cache}/{st.space}"
    d |= {"timeout_s": st.timeout, "retries": st.retries}
    if st.optional:
        d["optional"] = True
    if st.group:
        d["parallel"] = st.group
    return d


def since_reset(t: np.ndarray, x: np.ndarray, resets: list[float]) -> np.ndarray:
    """A counter that begins again at zero at every reset."""
    x = x.copy()
    for at in sorted(resets):
        if t[0] < at < t[-1]:
            x[t >= at] -= np.interp(at, t, x)
    return x


def metrics(r: S.Result, resets: dict[str, list[float]], rng: random.Random) -> list[dict]:
    """One entry per host and instance: the times of its scrapes and its series."""
    c, s, out = r.compiled, r.system, []

    def entry(name, t, series):
        t = t - WARMUP
        keep = np.array([rng.random() >= LOST for _ in t]) & (t >= 0)

        def cut(x):
            return (
                {k: cut(v) for k, v in x.items()}
                if isinstance(x, dict)
                else [round(v, 1) if v != round(v) else int(round(v)) for v in x[keep].tolist()]
            )

        out.append({"target": name, "time": [round(v, 2) for v in t[keep].tolist()], **cut(series)})

    for h in s.hosts:
        t, x = r.samples[h]
        entry(h, t, {"cpu_ms": np.round(x[:, 0] * 1e-6), "threads_running": x[:, 1]})
    for name in c.services:
        v, cols = s.services[name], c.columns(name)
        if v.kind == "external":
            continue
        for i in s.instances(name):
            t, x = r.samples[i]
            counter = lambda col, unit=1.0: np.round(
                since_reset(t, x[:, cols.index(col)], [WARMUP + a for a in resets.get(i, [])]) * unit
            )  # noqa: B023, E731
            gauge = lambda col, unit=1.0: np.round(x[:, cols.index(col)] * unit, 1)  # noqa: B023, E731
            d = {}  # which of them used the processors of its host, nobody knows
            if v.kind == "service":
                d["workers_busy"] = gauge("busy")
                if v.heap:
                    d |= {"gc_ms": counter("gc", 1e-6), "heap_live_mb": gauge("live", 1e-6)}
            elif v.kind == "database":
                d |= {"reads": counter("reads"), "read_ms": counter("read secs", 1e-6), "waiting_for_rows": gauge("waiting")}
            else:
                d |= {"gets": counter("gets"), "hits": counter("hits"), "evicted": counter("evicted"), "items": gauge("items")}
            d["requests"] = {}
            for op in v.ops:
                q = {"ok": counter(f"ok {op}"), "failed": counter(f"bad {op}"), "ms": counter(f"secs {op}", 1e-6)}
                if name == "gateway":
                    q["too_slow"] = counter(f"slow {op}")
                d["requests"][op] = q
            calls = {}
            for caller, target in c.links:
                if caller == name:
                    calls[target] = {
                        "ok": counter(f"ok >{target}"),
                        "failed": counter(f"bad >{target}"),
                        "timeout": counter(f"late >{target}"),
                        "ms": counter(f"secs >{target}", 1e-6),
                        "open": gauge(f"open >{target}"),
                    }
            if calls:
                d["calls"] = calls
            entry(i if v.kind == "service" else name, t, d)
    return out


def dark(system: S.System, seed: int, touched: list[str]) -> str:
    """The service that writes no spans. It hands on the number of the trace, so in the traces it looks as if its caller
    had made its calls."""
    rng = random.Random(f"dark {seed}")
    calls = {
        n: [st for body in v.ops.values() for st in body if isinstance(st, (S.Call, S.Cached))]
        for n, v in system.services.items()
        if v.kind == "service"
    }
    callers = {n: {k for k, body in calls.items() if any(st.to == n for st in body)} for n in calls}
    able = [
        n
        for n in calls
        if n != "gateway" and {n} not in callers.values() and not any(getattr(st, "group", 0) for st in calls[n])
    ]
    return rng.choice([n for n in able if n in touched] if rng.random() < 0.5 and set(able) & set(touched) else able)


def moves(system: S.System, silent: str, seed: int, touched: list[str]) -> dict[str, str]:
    """Two or three instances were on another host a week ago, one of them in a service with a release, if possible. On
    the hosts where they are now, at least two instances that write spans have been there all the time."""
    rng, out = random.Random(f"moves {seed}"), {}
    home = {i: h for n, v in system.services.items() if v.kind == "service" for i, h in zip(system.instances(n), v.hosts)}
    stay = {h: sum(home[i] == h and not i.startswith(f"{silent}-") for i in home) for h in set(home.values())}
    order, wanted = rng.sample(sorted(home), len(home)), rng.randint(2, 3)
    order.sort(key=lambda i: i.rsplit("-", 1)[0] not in touched)
    for i in order[:1] + rng.sample(order[1:], len(order) - 1):
        service = i.rsplit("-", 1)[0]
        old = [
            h
            for h in sorted(stay)
            if h not in system.services[service].hosts
            and h not in [q for j, q in out.items() if j.rsplit("-", 1)[0] == service]
        ]
        if len(out) < wanted and service not in ("gateway", silent) and stay[home[i]] > 2 and old:
            out[i] = rng.choice(old)
            stay[home[i]] -= 1
    return out


def spans(r: S.Result, clocks: dict[str, float], silent: str) -> tuple[list[str], list[tuple]]:
    """Every row is a request at an instance ("server") or a call that it made ("client"). Calls to caches are not traced."""
    c, s, p = r.compiled, r.system, r.spans
    names = [f"{sv}.{op}" for sv, op in c.ops]
    caches = np.array([s.services[sv].kind == "cache" for sv, _ in c.ops])
    mute = np.array([c.instances[i].rsplit("-", 1)[0] == silent for i in range(len(c.instances))])
    above = dict(zip(p["id"].tolist(), p["parent"].tolist()))
    hidden = set(p["id"][mute[p["inst"]]].tolist())
    keep = np.flatnonzero(~caches[p["op"]] & ~mute[p["inst"]] & (p["start"] * 1e-9 >= WARMUP))
    whole = set(p["trace"][keep[(p["parent"][keep] == 0)]].tolist())  # only traces that are complete at the top
    keep = np.array([k for k in keep if p["trace"][k] in whole], int)
    order = keep[np.lexsort((p["id"][keep], p["start"][keep], p["trace"][keep]))]
    trace_no, span_no, rows = {}, {0: 0}, []
    for k in order.tolist():
        span_no[int(p["id"][k])] = len(span_no)
    host = [h for name in c.services for h in s.services[name].hosts]
    for k in order.tolist():
        i, client = int(p["inst"][k]), bool(p["kind"][k])
        status, parent = int(p["status"][k]), int(p["parent"][k])
        while parent in hidden:
            parent = above[parent]
        rows.append(
            (
                trace_no.setdefault(int(p["trace"][k]), len(trace_no) + 1),
                span_no[int(p["id"][k])],
                span_no.get(parent, -1),
                c.instances[i],
                "client" if client else "server",
                names[int(p["op"][k])],
                f"{p['start'][k] * 1e-6 - WARMUP * 1e3 + clocks[host[i]]:.2f}",
                f"{(p['end'][k] - p['start'][k]) * 1e-6:.2f}",
                "ok" if status == 0 else "timeout" if status == 4 else "failed",
            )
        )
    return ["trace", "span", "parent", "instance", "kind", "operation", "start_ms", "duration_ms", "status"], rows


def pack(path: Path, text: str):
    """gzip without a time stamp, so that the same content gives the same file."""
    with open(path, "wb") as f, gzip.GzipFile(filename="", mode="wb", fileobj=f, compresslevel=9, mtime=0) as g:
        g.write(text.encode())


def write(
    folder: Path, r: S.Result, log: list[dict], alarm: dict, resets: dict[str, list[float]], seed: int, touched: list[str]
):
    rng = random.Random(f"telemetry {seed}")
    folder.mkdir(parents=True, exist_ok=True)
    dump = lambda x: json.dumps(x, separators=(",", ":"))  # noqa: E731
    silent = dark(r.system, seed, touched)
    (folder / "system.json").write_text(pretty(describe(r.system, moves(r.system, silent, seed, touched))) + "\n")
    (folder / "alarm.json").write_text(json.dumps(alarm) + "\n")
    text = io.StringIO()
    w = csv.DictWriter(text, ["time", "type", "component", "version"], lineterminator="\n")
    w.writeheader()
    w.writerows(sorted(log, key=lambda e: e["time"]))
    (folder / "changes.csv").write_text(text.getvalue())
    pack(folder / "metrics.jsonl.gz", "".join(dump(e) + "\n" for e in metrics(r, resets, rng)))
    clocks: dict[str, float] = {}
    for h in r.system.hosts:  # no two hosts have the same time
        while h not in clocks or min((abs(clocks[h] - x) for q, x in clocks.items() if q != h), default=9) < 5:
            clocks[h] = rng.choice([-1, 1]) * rng.uniform(3, 400)
    head, rows = spans(r, clocks, silent)
    text = io.StringIO()
    w = csv.writer(text, lineterminator="\n")
    w.writerow(head)
    w.writerows(rows)
    pack(folder / "spans.csv.gz", text.getvalue())
    return len(rows)
