"""Describes a system of services, compiles it to arrays and runs system.c on it."""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
KINDS = {"service": 0, "database": 1, "cache": 2, "external": 3}
STATUS = ("ok", "error", "error", "error", "timeout")  # own error, a failed call, rejected, given up by the caller


# ---- what a request does ----------------------------------------------------------------------------------------------


@dataclass
class Cpu:
    ms: float
    shape: int = 2


@dataclass
class Wait:  # an external service: it takes at least `base`
    base: float
    ms: float
    shape: int = 2


@dataclass
class Read:  # n reads from the disk, one after the other
    n: float


@dataclass
class Lock:  # a row of a table; with probability `hot` one of the few that everybody wants
    table: str
    hot: float = 0.0


@dataclass
class Call:
    to: str
    op: str
    n: float = 1.0  # one after the other
    p: float = 1.0
    timeout: float = 2.0
    retries: int = 0
    backoff: float = 0.05
    optional: bool = False
    group: int = 0  # calls with the same number are made at the same time


@dataclass
class Cached:  # asks the cache, and on a miss the database, and then tells the cache
    cache: str
    space: str
    to: str
    op: str
    n: float = 1.0
    p: float = 1.0
    timeout: float = 2.0
    optional: bool = False
    group: int = 0
    retries: int = 0
    backoff: float = 0.05


@dataclass
class Begin:
    db: str
    p: float = 1.0


@dataclass
class Commit:
    db: str


# ---- the system --------------------------------------------------------------------------------------------------------


@dataclass
class Service:
    kind: str
    hosts: list[str]
    workers: int
    queue: int = 1000
    balance: int = 0
    connections: dict[str, int] = field(default_factory=dict)  # per instance, for each service it calls
    patience: float = 5.0  # s, for a connection to become free
    heap: float = 0.0  # MB; only services with garbage collection have one
    live: float = 0.0
    alloc: float = 0.0  # MB per request
    gc_ms: float = 15.0
    gc_ms_per_gb: float = 120.0
    gc_threads: int = 2
    channels: int = 4  # databases: reads the disk can do at the same time
    disk_ms: float = 0.3
    capacity: int = 0  # caches: items
    ops: dict[str, list] = field(default_factory=dict)
    own_error: dict[str, float] = field(default_factory=dict)


@dataclass
class System:
    seed: int
    hosts: dict[str, tuple[int, str]]  # cores, zone
    services: dict[str, Service]
    endpoints: dict[str, tuple[str, str, float, float]]  # service, operation, requests/s, objective in s
    tables: dict[tuple[str, str], int] = field(default_factory=dict)  # hot rows
    spaces: dict[tuple[str, str], tuple[int, float, float]] = field(default_factory=dict)  # keys, zipf exponent, ttl in s
    load: dict[str, list[float]] = field(default_factory=dict)  # factor on the rate, minute by minute
    same_zone_ms: float = 0.15
    other_zone_ms: float = 0.6
    jitter_ms: float = 0.03

    def instances(self, service: str) -> list[str]:
        return [f"{service}-{k + 1}" for k in range(len(self.services[service].hosts))]


HOST = np.dtype([("cores", "i4"), ("zone", "i4")], align=True)
SERVICE = np.dtype(
    [(n, "i4") for n in ("kind", "first_inst", "n_inst", "balance", "queue_limit", "gc_threads", "channels", "pad")]
    + [(n, "f8") for n in ("heap", "live", "alloc", "gc_base", "gc_per", "disk_read")],
    align=True,
)
INST = np.dtype([(n, "i4") for n in ("service", "host", "workers", "pad")], align=True)
OP = np.dtype([(n, "i4") for n in ("service", "first_step", "n_steps", "pad")] + [("own_error", "f8")], align=True)
STEP = np.dtype(
    [
        (n, "i4")
        for n in (
            "type",
            "group",
            "target",
            "link",
            "shape",
            "retries",
            "optional",
            "table",
            "space",
            "cache_get",
            "cache_set",
            "cache_link",
        )
    ]
    + [(n, "f8") for n in ("prob", "count", "mean", "base", "timeout", "backoff", "hot")],
    align=True,
)
LINK = np.dtype([(n, "i4") for n in ("caller", "target", "size", "pad")] + [("patience", "f8")], align=True)
TABLE = np.dtype([("db", "i4"), ("hot_rows", "i4")], align=True)
SPACE = np.dtype([(n, "i4") for n in ("cache", "first_key", "n_keys", "pad")] + [("ttl", "f8"), ("rate", "f8")], align=True)
STORE = np.dtype([("service", "i4"), ("capacity", "i4")], align=True)
ENDPOINT = np.dtype([("op", "i4"), ("pad", "i4"), ("rate", "f8"), ("objective", "f8")], align=True)
CHANGE = np.dtype([("time", "i8"), ("type", "i4"), ("index", "i4"), ("value", "f8")], align=True)

COUNTS = ("hosts", "services", "insts", "ops", "steps", "links", "tables", "spaces", "stores", "endpoints", "changes", "zones")


class Config(ctypes.Structure):
    _fields_ = (
        [(f"n_{n}", ctypes.c_int32) for n in COUNTS]
        + [(n, ctypes.c_void_p) for n in COUNTS[:-1]]
        + [(n, ctypes.c_void_p) for n in ("zone_delay", "zipf_prob", "zipf_alias", "load")]
        + [
            ("n_load", ctypes.c_int32),
            ("pad", ctypes.c_int32),
            ("jitter", ctypes.c_double),
            ("resend", ctypes.c_double),
            ("seed", ctypes.c_uint64),
            ("start", ctypes.c_int64),
            ("end", ctypes.c_int64),
            ("scrape", ctypes.c_int64),
            ("trace_share", ctypes.c_double),
        ]
    )


class Output(ctypes.Structure):
    _fields_ = [(n, ctypes.c_int64) for n in ("max_roots", "max_spans", "max_scrapes", "n_roots", "n_spans", "n_events")] + [
        (n, ctypes.c_void_p)
        for n in (
            "root_endpoint",
            "root_status",
            "root_time",
            "root_latency",
            "span_trace",
            "span_id",
            "span_parent",
            "span_start",
            "span_end",
            "span_op",
            "span_inst",
            "span_kind",
            "span_status",
            "span_attempt",
            "samples",
            "sample_time",
            "sample_first",
            "sample_width",
            "sample_count",
        )
    ]


_library = None


def library():
    """system.c, compiled once. No fused multiply-add: every machine has to get the same numbers."""
    global _library
    if _library is None:
        source = HERE / "system.c"
        target = Path(tempfile.gettempdir()) / f"system_{hashlib.sha256(source.read_bytes()).hexdigest()[:12]}.so"
        if not target.exists():
            part = target.with_suffix(f".{os.getpid()}")
            subprocess.run(
                ["gcc", "-O2", "-std=c11", "-ffp-contract=off", "-shared", "-fPIC", "-o", str(part), str(source)], check=True
            )
            part.replace(target)
        _library = ctypes.CDLL(str(target))
        _library.simulate.argtypes = [ctypes.POINTER(Config), ctypes.POINTER(Output)]
    return _library


def popularity(n: int, exponent: float) -> tuple[np.ndarray, np.ndarray]:
    """Alias table: key k is asked for in proportion to (k + 1) ** -exponent. Whole numbers, so exact everywhere."""
    weights = [max(1, round(1e12 * (k + 1) ** -exponent)) for k in range(n)]
    total = sum(weights)
    scaled = [w * n for w in weights]
    prob, alias = np.ones(n), np.arange(n, dtype="i4")
    small = [k for k in range(n) if scaled[k] < total]
    large = [k for k in range(n) if scaled[k] >= total]
    while small and large:
        a, b = small.pop(), large[-1]
        prob[a], alias[a] = scaled[a] / total, b
        scaled[b] -= total - scaled[a]
        if scaled[b] < total:
            small.append(large.pop())
    return prob, alias


@dataclass
class Result:
    system: System
    compiled: Compiled
    endpoint: np.ndarray  # per request of a user
    status: np.ndarray
    time: np.ndarray  # s
    latency: np.ndarray  # s
    spans: dict[str, np.ndarray]
    samples: dict[str, tuple[np.ndarray, np.ndarray]]  # per host and instance: times in s, values
    events: int


class Compiled:
    """The arrays of a system, and the names behind the numbers."""

    def __init__(self, system: System):
        self.system = system
        s = system
        self.zones = sorted({z for _, z in s.hosts.values()})
        self.hosts = list(s.hosts)
        self.services = list(s.services)
        self.instances = [i for name in self.services for i in s.instances(name)]
        self.ops = [(name, op) for name in self.services for op in s.services[name].ops]
        self.op = {o: k for k, o in enumerate(self.ops)}
        self.links = []  # (caller, target)
        for name in self.services:
            for op in s.services[name].ops.values():
                for st in op:
                    targets = (
                        [st.cache, st.to]
                        if isinstance(st, Cached)
                        else [st.to]
                        if isinstance(st, Call)
                        else [st.db]
                        if isinstance(st, (Begin, Commit))
                        else []
                    )
                    self.links += [(name, t) for t in targets if (name, t) not in self.links]
        self.links.sort(key=lambda link: self.services.index(link[0]))
        self.tables = list(s.tables)
        self.stores = [n for n in self.services if s.services[n].kind == "cache"]
        self.spaces = list(s.spaces)
        self.endpoints = list(s.endpoints)
        self._arrays()

    def _arrays(self):
        s = self.system
        zone = {z: k for k, z in enumerate(self.zones)}
        a = self.arrays = {}
        a["hosts"] = np.array([(c, zone[z]) for c, z in s.hosts.values()], HOST)
        services, insts, ops, steps = [], [], [], []
        self.step_of = {}  # (service, op, position) -> number of the step
        for name in self.services:
            v = s.services[name]
            services.append(
                (
                    KINDS[v.kind],
                    len(insts),
                    len(v.hosts),
                    v.balance,
                    v.queue,
                    v.gc_threads,
                    v.channels,
                    0,
                    v.heap * 1e6,
                    v.live * 1e6,
                    v.alloc * 1e6,
                    v.gc_ms * 1e-3,
                    v.gc_ms_per_gb * 1e-12,
                    v.disk_ms * 1e-3,
                )
            )
            for h in v.hosts:
                insts.append((len(services) - 1, self.hosts.index(h) if h else -1, v.workers, 0))
            for op, body in v.ops.items():
                ops.append((len(services) - 1, len(steps), len(body), 0, v.own_error.get(op, 0.0)))
                for position, st in enumerate(body):
                    self.step_of[name, op, position] = len(steps)
                    steps.append(self._step(name, op, st))
        a["services"], a["insts"] = np.array(services, SERVICE), np.array(insts, INST)
        a["ops"], a["steps"] = np.array(ops, OP), np.array(steps, STEP)
        a["links"] = np.array(
            [
                (
                    self.services.index(c),
                    self.services.index(t),
                    s.services[c].connections.get(t, 1000),
                    0,
                    s.services[c].patience,
                )
                for c, t in self.links
            ],
            LINK,
        )
        a["tables"] = np.array([(self.services.index(db), n) for (db, _), n in s.tables.items()], TABLE)
        first, spaces, prob, alias = 0, [], [], []
        gets = self.gets()
        for (cache, space), (n, exponent, ttl) in s.spaces.items():
            spaces.append((self.stores.index(cache), first, n, 0, ttl, gets[cache, space]))
            p, q = popularity(n, exponent)
            prob.append(p), alias.append(q)
            first += n
        a["spaces"] = np.array(spaces, SPACE)
        a["zipf_prob"] = np.concatenate(prob) if prob else np.zeros(1)
        a["zipf_alias"] = np.concatenate(alias) if alias else np.zeros(1, "i4")
        a["stores"] = np.array([(self.services.index(n), s.services[n].capacity) for n in self.stores], STORE)
        a["endpoints"] = np.array(
            [(self.op[sv, op], 0, rate, objective) for sv, op, rate, objective in s.endpoints.values()], ENDPOINT
        )
        n = len(self.zones)
        a["zone_delay"] = (
            np.array([[s.same_zone_ms if i == j else s.other_zone_ms for j in range(n)] for i in range(n)], "f8") * 1e-3
        )

    def gets(self) -> dict[tuple[str, str], float]:
        """Keys per second that the users' requests ask for, per space of a cache."""
        s, out = self.system, dict.fromkeys(self.spaces, 0.0)

        def add(service, op, r):
            for st in s.services[service].ops[op]:
                if isinstance(st, Cached):
                    out[st.cache, st.space] += r * st.n * st.p
                elif isinstance(st, Call):
                    add(st.to, st.op, r * st.n * st.p)

        for service, op, rate, _ in s.endpoints.values():
            add(service, op, rate * s.load.get("", [1.0])[0])
        return out

    def _step(self, name: str, op: str, st) -> tuple:
        link = lambda target: self.links.index((name, target))  # noqa: E731
        d = dict(
            type=0,
            group=0,
            target=-1,
            link=-1,
            shape=2,
            retries=0,
            optional=0,
            table=-1,
            space=-1,
            cache_get=-1,
            cache_set=-1,
            cache_link=-1,
            prob=1.0,
            count=1.0,
            mean=0.0,
            base=0.0,
            timeout=0.0,
            backoff=0.0,
            hot=0.0,
        )
        if isinstance(st, Cpu):
            stores = self.system.services[name].kind == "cache" and op == "set"
            d.update(type=0, mean=st.ms * 1e-3, shape=st.shape, hot=float(stores))
        elif isinstance(st, Wait):
            d.update(type=1, base=st.base * 1e-3, mean=st.ms * 1e-3, shape=st.shape)
        elif isinstance(st, Read):
            d.update(type=2, count=st.n)
        elif isinstance(st, Lock):
            d.update(type=3, table=self.tables.index((name, st.table)), hot=st.hot)
        elif isinstance(st, Call):
            d.update(type=4, target=self.op[st.to, st.op], link=link(st.to))
        elif isinstance(st, Cached):
            d.update(
                type=5,
                target=self.op[st.to, st.op],
                link=link(st.to),
                space=self.spaces.index((st.cache, st.space)),
                cache_get=self.op[st.cache, "get"],
                cache_set=self.op[st.cache, "set"],
                cache_link=link(st.cache),
            )
        elif isinstance(st, Begin):
            d.update(type=6, link=link(st.db), prob=st.p)
        elif isinstance(st, Commit):
            d.update(type=7, target=self.op[st.db, "commit"], link=link(st.db))
        if isinstance(st, (Call, Cached)):
            d.update(
                count=st.n,
                prob=st.p,
                timeout=st.timeout,
                optional=int(st.optional),
                group=st.group,
                retries=st.retries,
                backoff=st.backoff,
            )
        return tuple(d.values())

    def columns(self, service: str) -> list[str]:
        """What a sample of an instance holds, in the order of scrape() in system.c."""
        names = ["cpu", "busy", "rejected", "gc", "live", "reads", "read secs", "waiting", "gets", "hits", "evicted", "items"]
        for sv, op in self.ops:
            if sv == service:
                names += [f"ok {op}", f"bad {op}", f"slow {op}", f"secs {op}"]
        for caller, target in self.links:
            if caller == service:
                names += [f"ok >{target}", f"bad >{target}", f"late >{target}", f"secs >{target}", f"open >{target}"]
        return names

    def run(
        self,
        changes=(),
        start: float = 300.0,
        end: float = 3900.0,
        scrape: float = 15.0,
        trace_share: float = 0.0,
        seed: int | None = None,
    ) -> Result:
        """`changes`: rows (time in s, type, index, value) as in system.c."""
        s, lib = self.system, library()
        # of the whole hour, also if the run is shorter: the same users come in every run
        minutes = max([int(end // 60) + 2, *map(len, s.load.values())])
        load = np.ones((len(self.endpoints), minutes))
        for k, e in enumerate(self.endpoints):
            given = s.load.get(e, s.load.get("", [1.0]))
            load[k] = [given[min(m, len(given) - 1)] for m in range(minutes)]
        rows = np.array([(round(t * 1e9), kind, index, value) for t, kind, index, value in changes], CHANGE)
        arrays = {**self.arrays, "changes": rows, "load": load}
        arrays = {k: np.ascontiguousarray(v) for k, v in arrays.items()}
        c = Config()
        for n in COUNTS[:-1]:
            setattr(c, f"n_{n}", len(arrays[n]))
        c.n_zones = len(self.zones)
        for n, v in arrays.items():
            setattr(c, n, v.ctypes.data)
        c.n_load, c.jitter, c.resend, c.seed = minutes, s.jitter_ms * 1e-3, 0.2, s.seed if seed is None else seed
        c.start, c.end, c.scrape, c.trace_share = round(start * 1e9), round(end * 1e9), round(scrape * 1e9), trace_share
        rate = sum(e[2] * load[k].max() for k, e in enumerate(s.endpoints.values()))
        extra = sum(s.endpoints[self.endpoints[i]][2] * load[i].max() * v for _, kind, i, v in changes if kind == TRAFFIC)
        max_roots = int((rate + extra) * end * 1.1) + 10000
        max_spans = int(max_roots * min(1.0, trace_share * 1.3) * 150) + 100000
        targets = self.hosts + self.instances
        widths = [2] * len(self.hosts) + [len(self.columns(name)) for name in self.services for _ in s.services[name].hosts]
        max_scrapes = int((end - start) / scrape) + 2
        out = {
            n: np.zeros(max_roots, t)
            for n, t in (("root_endpoint", "i4"), ("root_status", "i4"), ("root_time", "i8"), ("root_latency", "i8"))
        }
        out |= {f"span_{n}": np.zeros(max_spans, "i8") for n in ("trace", "id", "parent", "start", "end")}
        out |= {f"span_{n}": np.zeros(max_spans, "i4") for n in ("op", "inst", "kind", "status", "attempt")}
        first = np.concatenate([[0], np.cumsum(np.array(widths) * max_scrapes)]).astype("i8")
        out |= {
            "samples": np.zeros(first[-1]),
            "sample_time": np.zeros((len(targets), max_scrapes), "i8"),
            "sample_first": first,
            "sample_width": np.array(widths, "i4"),
            "sample_count": np.zeros(len(targets), "i4"),
        }
        o = Output(max_roots=max_roots, max_spans=max_spans, max_scrapes=max_scrapes)
        for n, v in out.items():
            setattr(o, n, v.ctypes.data)
        broken = lib.simulate(ctypes.byref(c), ctypes.byref(o))
        if broken:
            raise RuntimeError(f"simulation ran out of space ({broken})")
        r, q = o.n_roots, o.n_spans
        order = np.argsort(out["root_time"][:r], kind="stable")
        samples = {}
        for k, t in enumerate(targets):
            n = out["sample_count"][k]
            samples[t] = (
                out["sample_time"][k, :n] * 1e-9,
                out["samples"][first[k] : first[k] + n * widths[k]].reshape(n, widths[k]).copy(),
            )
        return Result(
            s,
            self,
            out["root_endpoint"][:r][order].copy(),
            out["root_status"][:r][order].copy(),
            out["root_time"][:r][order] * 1e-9,
            out["root_latency"][:r][order] * 1e-9,
            {n[5:]: v[:q].copy() for n, v in out.items() if n.startswith("span_")},
            samples,
            o.n_events,
        )


(
    BACKGROUND,
    INST_CPU,
    OP_CPU,
    COUNT,
    WORKERS,
    CONNECTIONS,
    CAPACITY,
    TTL,
    FLUSH,
    DISK,
    BLOCK,
    LEAK,
    DELAY,
    LOSS,
    ZONE_DELAY,
    EXTERNAL,
    TRAFFIC,
    ERRORS,
    INST_ERRORS,
) = range(19)
