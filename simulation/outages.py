"""An outage: a system, an hour of traffic, everything that changed in that hour, and which of it was the cause."""

from __future__ import annotations

import random
from dataclasses import dataclass, field, replace
from pathlib import Path

import telemetry
from changes import WARMUP, Change, alarm, reaches
from domains import build
from system import Compiled, Result, System

AFTER = 300.0  # s of telemetry after the alarm
TRACES = 5000.0  # an hour
LOGGED = {"slower_code": "release", "more_calls": "release", "errors": "release", "leak": "release", "smaller_pool": "config", "colder_cache": "config",
          "blocked_table": "migration"}  # nobody writes a disk, a partner or the network into the log


@dataclass
class Outage:
    domain: str
    seed: int
    causes: list[Change]  # none, one or two
    others: list[Change] = field(default_factory=list)
    load: list[tuple[int, float]] = field(default_factory=lambda: [(0, 1.0)])  # (minute, factor on all traffic), straight lines between
    busy: float = 0.5
    log: list[tuple] = field(default_factory=list)  # further entries of the log, with nothing behind them: (s, type, component)
    forgotten: str = ""  # the release of this component is not in the log
    end: float = 3600.0

    @property
    def changes(self) -> list[Change]:
        return self.causes + self.others

    def build(self) -> System:
        s = build(self.domain, self.seed, busy=self.busy)
        ahead = int(WARMUP // 60)
        points = [(0, self.load[0][1])] + [(m + ahead, f) for m, f in self.load]
        load = []
        for (m0, f0), (m1, f1) in zip(points, points[1:]):
            load += [round(f0 + (f1 - f0) * (m - m0) / (m1 - m0), 4) for m in range(m0, m1)]
        s.load = {"": load + [points[-1][1]]}
        return s

    def run(self, changes: list[Change] | None = None, end: float | None = None, **more) -> Result:
        c = Compiled(self.build())
        rows = [row for ch in (self.changes if changes is None else changes) for row in ch.rows(c)]
        return c.run(rows, start=WARMUP, end=WARMUP + (self.end if end is None else end), **more)

    def scaled(self, factor: float) -> Outage:
        return replace(self, load=[(m, f * factor) for m, f in self.load])

    def write(self, folder: Path, seed: int) -> dict:
        """The telemetry until five minutes after the alarm. Returns the answer."""
        first = alarm(self.run())
        s = self.build()
        r = self.run(end=min(self.end, first[0] + AFTER), trace_share=TRACES / 3600 / sum(e[2] for e in s.endpoints.values()))
        rng, log, resets = random.Random(f"log {seed}"), list(self.log), {}
        for ch in self.changes:
            kind = LOGGED.get(ch.what)
            if kind:
                kind = "migration" if ch.where in s.services and s.services[ch.where].kind == "database" else "restart" if ch.more.get("flush") else kind
                log += [(t, kind, ch.where) for t in (ch.at, ch.until) if t is not None]  # to take it back is work as well
        rows = []
        for at, kind, where in log:
            version = f"{rng.randint(1, 9)}.{rng.randint(0, 40)}.{rng.randint(0, 9)}" if kind == "release" else ""
            rows.append({"time": round(at - rng.uniform(1, 20)), "type": kind, "component": where, "version": version})
            if kind in ("release", "restart"):
                instances = s.instances(where) if where in s.services else [where]
                for i, t in zip(instances, reaches(where, at, len(instances))):
                    resets.setdefault(i, []).append(t)
        rows = [e for e in rows if e["time"] < first[0] + AFTER and (e["type"], e["component"]) != ("release", self.forgotten)]
        telemetry.write(folder, r, rows, {"endpoint": first[1], "time": first[0], "share": round(first[2], 3)}, resets, seed,
                        [c.where.rsplit("-", 1)[0] if c.where not in s.services else c.where for c in self.changes if LOGGED.get(c.what) == "release"])
        return {"causes": [{"where": c.where, "what": c.what, "since": round(c.at)} for c in self.causes]}


# ---- the outages of the task -----------------------------------------------------------------------------------------------


def C(what: str, where: str, at: float, until: float | None = None, **more) -> Change:  # noqa: N802
    return Change(what, where, at, until, more)


UP, DOWN, FLAT, HILL = [(0, 0.8), (60, 1.1)], [(0, 1.1), (60, 0.9)], [(0, 1.0)], [(0, 0.85), (35, 1.08), (60, 0.95)]

EXAMPLES: dict[str, Outage] = {
    "example_1": Outage("food", 2, [
        C("slower_network", "zone a - zone b", 1580, ms=7.0),
    ], [
        C("errors", "ratings", 1493, share=0.35),
        C("slower_code", "kitchens", 1541, factor=2.4),
        C("busy_host", "db-2", 700, 1900, threads=5),
        C("busy_host", "node-1", 1521.2, 2126, threads=7),
        C("busy_host", "node-3", 663.1, threads=3),
        C("slower_network", "db-1", 1543.2, 1793.5, ms=0.947),
        C("more_traffic", "GET /menu", 1528.2, factor=1.5),
    ], load=HILL, log=[(1130, "release", "menus"), (1569, "config", "ordering")], forgotten="kitchens"),
    "example_2": Outage("tickets", 6, [
        C("more_calls", "site", 1105, op="event", call="price-list.offer", n=2.0),
        C("slower_code", "price-list", 2212, factor=1.95),
    ], [
        C("slower_code", "artists", 2181, factor=2.2),
        C("slower_disk", "seats-db", 1650, factor=1.7),
        C("slower_partner", "card-acquirer", 2140, factor=1.4),
        C("slower_code", "seats-db", 153.4, op="insert ticket", factor=11.9),
        C("errors", "artists-2", 938.4, share=0.457),
        C("leak", "seating", 218.5, kb=2.18),
        C("more_traffic", "POST /hold", 2214.2, factor=1.52),
        C("errors", "mailer", 433.4, share=0.148),
        C("busy_host", "node-4", 1454.6, threads=2),
    ], load=FLAT, busy=0.42, log=[(1610, "release", "entry"), (2230, "release", "seating")], forgotten="site"),
    "example_3": Outage("shop", 6, [], [
        C("slower_disk", "orders-db", 1764, factor=1.4),
        C("colder_cache", "redis", 1205, ttl={"products": 400.0, "pages": 60.0}),
        C("slower_partner", "card-processor", 2071, factor=1.5),
        C("slower_code", "orders-db", 1590, op="upsert cart", factor=2.0),
        C("errors", "recommendations", 2090.6, share=0.0312),
        C("slower_network", "node-4", 1528.4, ms=6.7),
        C("more_calls", "checkout", 2088.9, 2733, op="place", call="cart.read", n=9.0),
        C("slower_network", "node-1", 2166.1, ms=2.95),
        C("slower_code", "inventory-1", 547.3, 1061.3, factor=2.74),
    ], load=[(0, 1.0), (15, 1.05), (42, 2.05), (60, 2.4)], log=[(2105, "release", "web"), (820, "release", "pricing")]),
}

HIDDEN: dict[str, Outage] = {
    # a canary: one of the instances is slow, and every request of a driver needs several routes
    "outage_01": Outage("rides", 3, [
        C("slower_code", "maps-2", 1985, factor=3.2),
    ], [
        C("slower_code", "billing", 1991, factor=1.5),
        C("slower_disk", "accounts-db", 1700, factor=1.4),
        C("slower_partner", "push", 1996, factor=2.0),
        C("more_traffic", "GET /trip", 1500, 2400, factor=1.4),
        C("busy_host", "node-5", 1449, threads=4),
        C("smaller_pool", "rider-api", 1928.1, to="dispatch", size=3),
        C("more_calls", "dispatch", 612.4, 959.2, op="match", call="tracking.near", n=9.0),
        C("colder_cache", "tiles-cache", 1942.7, ttl={"tiles": 61.1}),
        C("slower_network", "mem-5", 1913.6, ms=1.01),
    ], load=FLAT, log=[(1990, "release", "rider-api"), (1215, "config", "surge")], forgotten="maps-2"),
    # a smaller cache was no problem as long as the disk behind it was fast
    "outage_02": Outage("travel", 3, [
        C("colder_cache", "fare-cache", 842, capacity=12500),
        C("slower_disk", "fares-db", 2391, factor=1.46),
    ], [
        C("more_traffic", "GET /trips", 2064, factor=1.4),
        C("slower_code", "hotel-search", 2355, factor=1.3),
        C("slower_partner", "airlines", 1300, 2010, factor=1.4),
        C("slower_disk", "booking-db", 1620, factor=1.4),
        C("leak", "booking", 524, kb=4.94),
        C("busy_host", "db-2", 2410.1, threads=2),
        C("colder_cache", "hotel-cache", 2161.8, 2367.4, capacity=837),
        C("slower_network", "db-1", 1266.3, ms=1.49),
        C("slower_network", "node-4", 2401.2, ms=1.67),
        C("slower_network", "mem-5", 2381.7, ms=3.2),
    ], load=FLAT, log=[(2384, "release", "fares"), (1433, "release", "customers")]),
    # three workers are enough for payments if the bank of the card is fast
    "outage_03": Outage("shop", 3, [
        C("smaller_pool", "payments", 655, size=3),
        C("slower_partner", "card-processor", 2700, factor=2.0),
    ], [
        C("slower_code", "orders-db", 2706, op="insert payment", factor=3.0),
        C("slower_code", "checkout", 2711, factor=1.8),
        C("more_calls", "web", 2310, op="home", call="catalog-db.select page", n=5.0),
        C("slower_code", "cart", 1480, factor=2.0),
        C("slower_network", "zone a - zone c", 2674.6, ms=2.94),
        C("busy_host", "node-6", 1328.9, threads=2),
        C("more_traffic", "GET /orders", 2646.9, factor=3.19),
    ], load=FLAT, log=[(2705, "release", "payments"), (2040, "config", "web")]),
    # a list that asks another service for every line one by one
    "outage_04": Outage("social", 3, [
        C("more_calls", "messages", 3010, op="inbox", call="users.read", n=18.0),
    ], [
        C("errors", "ads", 2951, share=0.4),
        C("slower_code", "moderation", 3015, factor=1.25),
        C("slower_disk", "messages-db", 2600, factor=1.4),
        C("leak", "graph", 700, kb=2.0),
        C("smaller_pool", "posts", 2994.7, to="posts-db", size=2),
        C("leak", "ads", 213.6, kb=6.32),
        C("errors", "users", 2794.3, share=0.0472),
        C("slower_network", "zone a - zone b", 327.9, ms=2.52),
    ], load=HILL, log=[(3002, "release", "feed-api")]),
    # an instance that fails at once is always free, and gets most of the requests
    "outage_05": Outage("bank", 3, [
        C("errors", "accounts-1", 1730, share=1.0),
    ], [
        C("errors", "offers", 1752, share=0.7),
        C("slower_code", "statements", 1512, factor=1.3),
        C("slower_partner", "sms", 1741, factor=1.4),
        C("colder_cache", "session-cache", 960, ttl={"sessions": 500.0}),
        C("leak", "fraud", 614.7, kb=6.79),
        C("slower_network", "zone b - zone c", 1212.2, ms=2.08),
        C("slower_code", "limits-2", 432.6, 826.4, factor=5.58),
        C("leak", "accounts", 613.6, kb=0.864),
        C("slower_disk", "ledger-db", 1746.7, factor=1.57),
        C("slower_code", "fraud", 1729.9, factor=2.0),
    ], load=FLAT, log=[(1722, "release", "mobile-api"), (905, "release", "ledger")]),
    # three connections and one millisecond, or ten milliseconds and ten connections, but not both
    "outage_06": Outage("video", 3, [
        C("smaller_pool", "rows", 1204, to="titles", size=3),
        C("slower_network", "zone a - zone b", 2630, ms=8.0),
    ], [
        C("slower_disk", "titles-db", 2262, factor=1.3),
        C("slower_code", "history", 2611, factor=1.8),
        C("busy_host", "node-4", 1510, 2100, threads=3),
        C("errors", "ranking", 2480, share=0.3),
        C("slower_partner", "cdn", 1986.4, 2436.4, factor=1.67),
        C("slower_disk", "accounts-db", 1024.2, 1352, factor=3.02),
        C("slower_network", "db-2", 166.6, loss=0.00355),
        C("leak", "rows", 297.8, kb=0.937),
        C("errors", "profiles", 387.5, share=0.0376),
    ], load=FLAT, log=[(2638, "release", "tv-api"), (1002, "release", "licenses")]),
    # memory runs out forty minutes after the release, and the last releases before the alarm are innocent
    "outage_07": Outage("shop", 9, [
        C("leak", "catalog", 330, kb=13.5),
    ], [
        C("leak", "orders", 210, kb=10.0),
        C("slower_code", "inventory", 2090, factor=2.4),
        C("more_calls", "web", 2005, op="home", call="catalog-db.select page", n=4.0),
        C("busy_host", "db-2", 1630, 2020, threads=3),
        C("smaller_pool", "catalog", 2111.5, size=2),
        C("smaller_pool", "orders", 2402.8, 2881.1, to="orders-db", size=2),
        C("busy_host", "node-9", 326.8, 549, threads=2),
        C("smaller_pool", "pricing", 2165.3, size=2),
    ], load=FLAT, log=[(2060, "release", "web"), (1444, "config", "search")], forgotten="inventory"),
    # errors that matter are quieter than errors that do not
    "outage_08": Outage("travel", 2, [
        C("errors", "customers", 2480, share=0.46),
    ], [
        C("errors", "currency", 2411, share=0.65),
        C("errors", "reviews", 2260, share=0.5),
        C("slower_partner", "cards", 2497, factor=1.4),
        C("colder_cache", "hotel-cache", 2004, capacity=6000),
        C("more_traffic", "GET /trips", 959.3, 1035.5, factor=2.01),
        C("slower_network", "db-1", 2489.3, ms=1.74),
        C("smaller_pool", "flight-search", 2415.2, to="fares", size=3),
        C("slower_code", "currency", 2257.1, 3084.2, factor=1.56),
        C("slower_network", "node-5", 2485.7, loss=0.00451),
        C("slower_network", "zone a - zone c", 1164.1, ms=1.82),
        C("leak", "fares", 576.6, kb=0.884),
    ], load=DOWN, log=[(2490, "release", "booking")], forgotten="customers"),
    # somebody else on the machine of the database, and then a query without its index
    "outage_09": Outage("tickets", 3, [
        C("busy_host", "db-2", 1210, threads=10),
        C("slower_code", "seats-db", 2404, op="select section", factor=2.9),
    ], [
        C("slower_disk", "events-db", 2370, factor=1.4),
        C("slower_partner", "card-acquirer", 2411, factor=1.3),
        C("slower_code", "mailer", 1810, factor=2.0),
        C("busy_host", "node-2", 1950, 2300, threads=3),
        C("leak", "seating", 565.5, kb=1.56),
        C("more_calls", "artists", 2397.7, 2776.1, op="read", call="events-db.select artist", n=3.0),
    ], load=FLAT, log=[(2398, "release", "seating"), (1702, "release", "artists")]),
    # four workers were enough in the afternoon; the service itself reports that it is as fast as ever
    "outage_10": Outage("rides", 4, [
        C("smaller_pool", "rider-api", 905, size=4),
    ], [
        C("slower_code", "accounts", 1984, factor=2.6),
        C("slower_code", "billing", 1815, factor=1.6),
        C("slower_network", "db-2", 1502, 1900, ms=2.0),
        C("colder_cache", "tiles-cache", 1310, capacity=10000),
        C("busy_host", "db-1", 187.6, 893.6, threads=15),
        C("slower_network", "node-5", 1937.8, 2033.6, ms=2.2),
        C("more_calls", "trips", 1915.9, op="open", call="trips-db.update driver", n=7.0),
        C("leak", "dispatch", 269.1, kb=8.18),
        C("slower_network", "mem-5", 1346.1, ms=0.96),
    ], load=[(0, 0.6), (30, 0.64), (40, 1.2), (60, 1.3)], log=[(1951, "release", "dispatch"), (2070, "release", "tracking")]),
    # one connection is enough until everybody looks where his dinner is
    "outage_11": Outage("food", 5, [
        C("smaller_pool", "couriers", 960, to="orders-db", size=1),
        C("more_traffic", "GET /track", 2246, factor=3.2),
    ], [
        C("slower_code", "wallet", 2250, factor=2.0),
        C("more_traffic", "GET /kitchen", 1880, factor=1.4),
        C("slower_disk", "places-db", 2212, factor=1.4),
        C("errors", "ratings", 1500, share=0.4),
        C("leak", "restaurants", 414.1, kb=1.18),
        C("busy_host", "node-5", 346.4, threads=5),
        C("smaller_pool", "ordering", 2258.1, 2834.1, to="wallet", size=3),
    ], load=FLAT, log=[(2238, "release", "couriers"), (1240, "release", "app-api")], forgotten="couriers"),
    # items are kept for eight seconds instead of fifteen minutes
    "outage_12": Outage("shop", 8, [
        C("colder_cache", "redis", 1601, ttl={"products": 6.0, "pages": 3.0}),
    ], [
        C("slower_code", "catalog-db", 1540, op="select product", factor=1.15),
        C("more_calls", "cart", 1571, op="read", call="orders-db.select cart", n=5.0),
        C("smaller_pool", "web", 840, size=14),
        C("errors", "recommendations", 1380, share=0.3),
        C("slower_code", "cart", 280.4, 581.4, factor=2.01),
        C("slower_code", "checkout", 1607.1, 2242.1, factor=1.93),
        C("leak", "orders", 201.6, kb=2.08),
        C("slower_network", "node-6", 1080.5, ms=8.06),
        C("slower_code", "orders-db", 1617.8, 1946.4, op="select cart", factor=3.18),
    ], load=UP, log=[(1612, "release", "catalog"), (1330, "config", "orders")]),
    # nothing is wrong, there are only too many customers
    "outage_13": Outage("travel", 6, [], [
        C("slower_code", "customers", 2020, factor=3.0),
        C("errors", "currency", 2090, share=0.4),
        C("slower_partner", "cards", 1760, factor=1.5),
        C("colder_cache", "hotel-cache", 1405, capacity=10000),
        C("slower_network", "db-1", 1950, ms=1.5),
        C("leak", "booking", 517.2, kb=4.2),
        C("slower_partner", "airlines", 2228.5, factor=2.22),
        C("slower_network", "zone b - zone c", 2031.2, ms=1.45),
        C("leak", "fares", 545.4, kb=0.782),
        C("more_calls", "customers", 2117.8, op="read", call="booking-db.select customer", n=3.0),
        C("smaller_pool", "customers", 2253, to="booking-db", size=2),
        C("slower_network", "node-7", 2241.1, 2692.3, ms=1.29),
    ], load=[(0, 0.95), (15, 1.0), (45, 2.25), (60, 2.6)], log=[(2110, "release", "flight-search"), (1120, "release", "reviews")], forgotten="currency"),
    # the disk that got slower by less had less to spare, but it held out until the evening
    "outage_14": Outage("bank", 4, [
        C("slower_disk", "ledger-db", 1205, factor=2.5),
    ], [
        C("slower_disk", "auth-db", 2418, factor=1.6),
        C("slower_code", "ledger-db", 2150, op="sum day", factor=1.5),
        C("slower_code", "offers", 2482, factor=1.15),
        C("smaller_pool", "fraud", 2210, to="sanctions", size=6),
        C("smaller_pool", "mobile-api", 1691.5, to="fraud", size=4),
        C("slower_network", "node-2", 2054.1, 2172.9, ms=2.34),
        C("slower_network", "node-5", 899, ms=1.51),
        C("smaller_pool", "ledger", 2598.9, to="ledger-db", size=2),
        C("leak", "accounts", 314.8, kb=1.62),
        C("slower_network", "db-2", 725.6, loss=0.00398),
        C("slower_network", "zone b - zone c", 1945.2, ms=4.36),
    ], load=[(0, 0.65), (25, 0.7), (58, 1.4), (60, 1.45)], log=[(2510, "release", "mobile-api"), (2470, "config", "statements")]),
    # two releases of two teams, a quarter of an hour apart
    "outage_15": Outage("travel", 5, [
        C("more_calls", "flight-search", 1420, op="search", call="fares.quote", n=5.0),
        C("slower_code", "fares", 2310, factor=2.45),
    ], [
        C("slower_code", "booking", 2318, factor=1.7),
        C("slower_code", "booking-db", 2288, op="select legs", factor=1.8),
        C("more_traffic", "GET /hotel", 1720, factor=1.5),
        C("slower_disk", "hotels-db", 900, 1650, factor=1.5),
        C("slower_network", "zone b - zone c", 2302.8, ms=8.41),
        C("leak", "booking", 425.3, kb=2.52),
    ], load=FLAT, busy=0.42, log=[(2325, "release", "flight-search"), (1977, "release", "hotels")], forgotten="fares"),
    # a migration holds a table for fifty seconds
    "outage_16": Outage("food", 3, [
        C("blocked_table", "orders-db", 2716, 2772, table="couriers"),
    ], [
        C("slower_code", "couriers", 2724, factor=2.0),
        C("more_traffic", "GET /kitchen", 2510, factor=1.4),
        C("slower_disk", "orders-db", 2205, factor=1.4),
        C("errors", "ratings", 2690, share=0.5),
        C("leak", "restaurants", 273.4, kb=0.461),
        C("slower_partner", "bank-gateway", 2723.9, factor=1.55),
        C("colder_cache", "menu-cache", 2671.5, 3445.7, capacity=3104),
    ], load=DOWN, log=[(2708, "release", "wallet"), (1919, "config", "promotions")]),
    # a statement got slower long ago, and now something goes viral
    "outage_17": Outage("social", 4, [
        C("slower_code", "posts-db", 1022, op="update likes", factor=2.8),
        C("more_traffic", "POST /like", 2563, factor=3.4),
    ], [
        C("slower_code", "ads", 2530, factor=1.25),
        C("slower_disk", "messages-db", 2491, factor=1.5),
        C("errors", "ads", 1885, share=0.3),
        C("leak", "graph", 505, kb=3.0),
        C("slower_network", "zone a - zone c", 2551, ms=4.79),
        C("busy_host", "node-6", 460.5, threads=3),
    ], load=FLAT, log=[(2551, "release", "reactions"), (2210, "release", "posts")]),
    # somebody else is busy on the machine of one of the instances
    "outage_18": Outage("bank", 2, [
        C("busy_host", "node-1", 2560, threads=26),
    ], [
        C("slower_code", "statements", 2581, factor=1.4),
        C("slower_network", "node-5", 2440, ms=1.2),
        C("slower_partner", "sanctions", 2574, factor=1.5),
        C("errors", "offers", 2100, 2700, share=0.35),
        C("more_traffic", "POST /transfer", 1820.3, factor=1.86),
        C("smaller_pool", "mobile-api", 2462.2, to="auth", size=2),
        C("leak", "fraud", 519.7, kb=11.1),
        C("errors", "accounts-3", 2556, share=0.212),
        C("colder_cache", "session-cache", 2553.2, 2979.5, ttl={"sessions": 114.0}),
        C("slower_code", "ledger-db", 496.5, 834.4, op="select recent", factor=12.3),
    ], load=FLAT, log=[(2551, "release", "auth"), (1666, "release", "limits")], forgotten="statements"),
    # everybody watches at the same time, on a disk that has been slow for half an hour
    "outage_19": Outage("video", 5, [
        C("slower_disk", "history-db", 1130, factor=2.6),
        C("more_traffic", "POST /progress", 2855, factor=2.9),
    ], [
        C("slower_code", "ranking", 2857, factor=1.3),
        C("slower_code", "history", 2790, factor=1.5),
        C("slower_partner", "cdn", 2467, factor=2.0),
        C("colder_cache", "session-cache", 1520, ttl={"profiles": 900.0}),
        C("busy_host", "db-1", 405.7, 1037.8, threads=2),
        C("leak", "rows", 510.8, kb=0.615),
        C("slower_code", "rows", 965.2, factor=1.52),
        C("slower_partner", "drm-vendor", 929.5, factor=1.8),
    ], load=FLAT, log=[(2848, "release", "history"), (2300, "release", "titles")]),
    # one packet in seventy is lost at the cache
    "outage_20": Outage("video", 2, [
        C("slower_network", "mem-4", 2805, loss=0.018),
    ], [
        C("slower_network", "db-2", 2750, ms=5.0),
        C("colder_cache", "title-cache", 2411, capacity=7000),
        C("slower_code", "playback", 2766, factor=1.5),
        C("more_traffic", "POST /play", 2120, 2690, factor=1.4),
        C("leak", "rows", 547.4, kb=1.1),
        C("slower_network", "zone a - zone c", 2797.6, ms=4.58),
        C("slower_partner", "drm-vendor", 1829.3, 2219.3, factor=1.5),
    ], load=UP, log=[(2790, "release", "rows"), (2300, "release", "titles")]),
    # nobody needs the answer of this partner, but everybody waits for it
    "outage_21": Outage("rides", 2, [
        C("slower_partner", "push", 2370, factor=9.0),
    ], [
        C("slower_disk", "trips-db", 2384, factor=2.0),
        C("errors", "surge", 2379, share=0.5),
        C("slower_code", "accounts", 2288, factor=2.4),
        C("more_traffic", "POST /ride", 1890, factor=1.2),
        C("more_calls", "dispatch", 317.4, op="match", call="maps.route", n=8.0),
        C("more_traffic", "GET /receipt", 2371.1, 2696, factor=1.63),
        C("more_calls", "billing", 2357.4, op="receipt", call="trips.read", n=4.0),
        C("colder_cache", "tiles-cache", 2289, ttl={"tiles": 29.1}),
        C("slower_network", "mem-4", 2351.4, ms=4.12),
    ], load=FLAT, log=[(2362, "release", "trips"), (1500, "config", "dispatch")]),
    # the page that loads item by item met the disk that had been slow since the morning
    "outage_22": Outage("shop", 5, [
        C("slower_disk", "orders-db", 488, factor=2.4),
        C("more_calls", "orders", 1973, op="history", call="orders-db.select items", n=13.0),
    ], [
        C("slower_disk", "catalog-db", 1712, factor=1.6),
        C("more_calls", "checkout", 1985, op="place", call="pricing.quote", n=4.0),
        C("slower_code", "search", 1911, factor=1.3),
        C("busy_host", "db-1", 600, 1500, threads=3),
        C("leak", "orders", 576.5, kb=2.66),
        C("slower_code", "cart", 1985.7, factor=3.15),
        C("leak", "catalog", 537, kb=0.563),
    ], load=FLAT, log=[(1981, "release", "payments"), (1240, "release", "search")], forgotten="orders"),
    # somebody tries passwords, and everybody who shares the processors gets slow
    "outage_23": Outage("bank", 5, [
        C("more_traffic", "POST /login", 2630, factor=4.0),
    ], [
        C("more_traffic", "GET /statement", 2560, factor=1.6),
        C("slower_code", "ledger", 2602, factor=2.0),
        C("slower_disk", "auth-db", 2611, factor=1.2),
        C("slower_network", "zone b - zone c", 1200, 2100, ms=1.5),
        C("colder_cache", "session-cache", 2168.2, ttl={"sessions": 9.05}),
        C("leak", "accounts", 508.9, kb=1.2),
        C("slower_code", "limits-1", 1797.3, factor=4.11),
        C("leak", "fraud", 309.2, kb=4.4),
        C("smaller_pool", "statements", 1741.2, to="ledger-db", size=2),
    ], load=FLAT, log=[(2619, "release", "auth"), (2077, "release", "offers")]),
    # the evening of the final
    "outage_24": Outage("video", 6, [], [
        C("slower_partner", "cdn", 2410, factor=1.8),
        C("slower_code", "licenses", 2288, factor=1.7),
        C("errors", "ranking", 1905, share=0.3),
        C("slower_disk", "accounts-db", 1330, factor=1.3),
        C("slower_network", "db-2", 2352, ms=2.0),
        C("smaller_pool", "playback", 2412.3, to="titles", size=1),
        C("leak", "rows", 348.9, kb=1.14),
        C("smaller_pool", "rows", 2427.5, to="ranking", size=2),
        C("colder_cache", "session-cache", 2409.7, ttl={"profiles": 22.9}),
        C("errors", "profiles", 2417.5, share=0.0576),
    ], load=[(0, 1.0), (10, 1.05), (45, 1.9), (60, 2.2)], log=[(2466, "release", "rows"), (1710, "release", "profiles")]),
    # three connections to the bank of the cards are plenty, until the tickets for the final go on sale
    "outage_25": Outage("tickets", 11, [
        C("smaller_pool", "sales", 1180, to="card-acquirer", size=3),
        C("more_traffic", "POST /buy", 2520, factor=3.0),
    ], [
        C("smaller_pool", "seating", 1516.8, to="price-list", size=2),
        C("slower_code", "seats-db", 2168.8, op="insert hold", factor=5.95),
        C("slower_code", "sales", 2528.5, factor=1.54),
        C("slower_network", "node-6", 1359.6, ms=4.89),
        C("leak", "seating", 377.6, kb=2.31),
        C("leak", "price-list", 600.3, kb=1.65),
    ], load=FLAT, log=[(2476, "release", "seating"), (1650, "config", "entry")]),
    # a query lost its index, and nobody noticed before the cache got smaller
    "outage_26": Outage("food", 12, [
        C("slower_code", "places-db", 1310, op="select place", factor=3.0),
        C("colder_cache", "places-cache", 2230, capacity=1500),
    ], [
        C("more_calls", "ordering", 2025.4, op="submit", call="couriers.assign", n=3.0),
        C("leak", "restaurants", 335.4, kb=0.318),
        C("more_traffic", "POST /order", 1419.7, 1565.1, factor=2.47),
        C("smaller_pool", "ordering", 1217.2, to="couriers", size=2),
        C("busy_host", "node-1", 1068.4, 1855.2, threads=2),
        C("errors", "menus-2", 399.3, share=0.625),
        C("slower_partner", "bank-gateway", 2248.4, factor=1.77),
        C("slower_code", "wallet", 813.9, factor=3.01),
        C("errors", "ratings", 2215.3, share=0.0624),
    ], load=DOWN, log=[(2262, "release", "app-api"), (1833, "release", "wallet")]),
    # one connection to the database is enough as long as the cache has the answers
    "outage_27": Outage("social", 13, [
        C("smaller_pool", "posts", 740, to="posts-db", size=1),
        C("colder_cache", "post-cache", 2680, capacity=1500),
    ], [
        C("leak", "ads", 571.3, kb=15.6),
        C("leak", "graph", 313.8, kb=4.16),
        C("busy_host", "node-3", 2665.3, threads=1),
        C("slower_network", "db-3", 2595.7, loss=0.00685),
        C("slower_code", "reactions-1", 1638.3, factor=2.67),
        C("slower_code", "graph", 2569.9, factor=1.82),
        C("smaller_pool", "feed-api", 2660.1, 3397.7, to="graph", size=2),
        C("smaller_pool", "ads", 2690.6, size=6),
        C("smaller_pool", "reactions", 1429.7, 1646.4, to="posts-db", size=1),
    ], load=FLAT, log=[(2641, "release", "graph"), (2694, "release", "feed-api")], forgotten="graph"),
    # three workers are enough if nobody has to wait for a message to a phone
    "outage_28": Outage("rides", 14, [
        C("smaller_pool", "trips", 1520, size=3),
        C("slower_partner", "push", 2360, factor=4.5),
    ], [
        C("colder_cache", "tiles-cache", 2292.8, 2830, ttl={"tiles": 55.0}),
        C("slower_code", "billing", 2151.1, factor=4.08),
        C("smaller_pool", "billing", 2359.7, to="trips", size=2),
        C("smaller_pool", "dispatch", 2294.7, to="surge", size=1),
        C("smaller_pool", "tracking", 1552.5, 2113.3, size=4),
        C("leak", "dispatch", 217.6, kb=4.53),
        C("errors", "accounts-1", 1052.7, share=0.445),
        C("colder_cache", "geo-cache", 290.3, ttl={"drivers": 41.0}),
        C("slower_network", "node-6", 1623.1, ms=7.14),
        C("errors", "surge-2", 2273.2, 2999, share=0.21),
    ], load=HILL, log=[(2385, "release", "trips"), (1024, "release", "surge")]),
    # a slow sum over all entries, and then only two connections to ask for it
    "outage_29": Outage("bank", 15, [
        C("slower_code", "ledger-db", 980, op="sum entries", factor=2.5),
        C("smaller_pool", "accounts", 2140, to="ledger-db", size=2),
    ], [
        C("more_traffic", "GET /statement", 1903.4, factor=1.56),
        C("slower_network", "mem-3", 1689.6, ms=3.71),
        C("smaller_pool", "auth", 1577.7, to="auth-db", size=4),
        C("leak", "accounts", 593.8, kb=1.11),
        C("smaller_pool", "fraud", 2074.8, 2135.6, size=6),
        C("colder_cache", "session-cache", 924.7, ttl={"sessions": 42.7}),
        C("more_calls", "mobile-api", 852.5, op="transfer", call="auth.verify", n=3.0),
        C("leak", "fraud", 620.3, kb=4.26),
    ], load=FLAT, log=[(2151, "release", "ledger"), (1420, "release", "auth")]),
    # every film needs a licence, and three can be asked for at a time
    "outage_30": Outage("video", 16, [
        C("smaller_pool", "licenses", 860, to="drm-vendor", size=3),
        C("more_traffic", "POST /play", 2950, factor=2.5),
    ], [
        C("colder_cache", "title-cache", 2296, ttl={"titles": 32.4}),
        C("colder_cache", "session-cache", 2737.7, ttl={"profiles": 51.4}),
        C("smaller_pool", "playback", 2930.1, to="profiles", size=2),
        C("slower_code", "licenses", 2838.4, factor=2.54),
        C("busy_host", "db-3", 2949, threads=4),
        C("leak", "rows", 486.5, kb=0.522),
    ], load=UP, log=[(2934, "release", "playback"), (2210, "config", "titles")]),
    # the sale of the year
    "outage_31": Outage("tickets", 17, [], [
        C("smaller_pool", "sales", 1720.5, 2330.6, to="card-acquirer", size=3),
        C("slower_disk", "seats-db", 879.8, factor=1.68),
        C("errors", "fraud-check-1", 371.7, share=0.399),
        C("leak", "price-list", 525.2, kb=1.13),
        C("leak", "seating", 571.5, kb=1.67),
        C("busy_host", "db-1", 1631.5, threads=2),
        C("smaller_pool", "artists", 717.1, size=5),
        C("smaller_pool", "mailer", 1159.4, 1969.5, to="mail-relay", size=5),
        C("errors", "artists", 1725.5, share=0.0945),
    ], load=[(0, 0.9), (10, 1.0), (40, 2.3), (60, 2.8)], log=[(1880, "release", "events"), (1220, "release", "sales")]),
    # it rains, and everybody wants to eat at home
    "outage_32": Outage("food", 18, [], [
        C("slower_code", "orders-db", 432.1, op="insert dish", factor=9.73),
        C("leak", "restaurants", 334.4, kb=0.506),
        C("colder_cache", "menu-cache", 463.5, ttl={"promos": 9.96}),
        C("more_calls", "wallet", 2434.8, op="charge", call="orders-db.insert payment", n=6.0),
        C("more_calls", "restaurants", 1310, op="read", call="places-db.select place", n=3.0),
        C("slower_partner", "bank-gateway", 2461.7, factor=1.94),
        C("smaller_pool", "kitchens", 2466.2, size=4),
        C("busy_host", "db-1", 2461.5, threads=3),
    ], load=[(0, 1.0), (20, 1.05), (50, 2.2), (60, 2.5)], log=[(2450, "release", "menus"), (1640, "config", "ordering")]),
    # something has happened in the world
    "outage_33": Outage("social", 19, [], [
        C("smaller_pool", "messages", 1879.8, 2416.8, size=6),
        C("leak", "ads", 541.7, kb=10.8),
        C("errors", "ads", 1839.9, 2549.8, share=0.286),
        C("leak", "graph", 334.9, kb=5.69),
        C("smaller_pool", "moderation", 2010.8, size=3),
        C("busy_host", "node-1", 550.4, threads=3),
        C("smaller_pool", "feed-api", 1722.8, to="posts", size=10),
        C("slower_code", "messages", 1978.4, factor=2.79),
        C("errors", "messages-2", 1737, 2190, share=0.147),
        C("errors", "reactions-2", 1564, share=0.147),
        C("slower_network", "node-4", 1978.5, ms=0.778),
        C("smaller_pool", "posts", 1818.3, to="moderation", size=2),
    ], load=[(0, 0.65), (15, 0.7), (45, 1.5), (60, 1.9)], log=[(1790, "release", "users"), (900, "release", "messages")]),
    # a migration holds the seats for a minute
    "outage_34": Outage("tickets", 20, [
        C("blocked_table", "seats-db", 2350, 2405, table="seats"),
    ], [
        C("busy_host", "db-2", 2357.7, threads=9),
        C("slower_network", "mem-3", 1874.9, 2267, ms=5.58),
        C("slower_network", "db-1", 952.5, 1488.6, ms=0.814),
        C("smaller_pool", "seating", 2360.4, to="seats-db", size=2),
        C("slower_partner", "mail-relay", 1704.9, factor=3.49),
        C("busy_host", "node-2", 1346.2, threads=4),
        C("errors", "artists", 920.9, share=0.0842),
        C("colder_cache", "event-cache", 828.3, 1660.3, capacity=2229),
    ], load=FLAT, log=[(2329, "release", "sales"), (2366, "release", "seating")]),
    # the same at a bank, where only transfers need the table
    "outage_35": Outage("bank", 21, [
        C("blocked_table", "ledger-db", 1610, 1668, table="accounts"),
    ], [
        C("more_traffic", "POST /transfer", 1596.2, factor=2.32),
        C("smaller_pool", "mobile-api", 1597, 2112.2, size=19),
        C("more_calls", "accounts", 1501.6, op="list", call="ledger-db.select accounts", n=4.0),
        C("slower_network", "node-1", 371.7, loss=0.0268),
        C("slower_code", "ledger-db", 770.8, op="lock account", factor=2.39),
        C("colder_cache", "session-cache", 1362.6, ttl={"sessions": 10.1}),
        C("smaller_pool", "fraud", 1590.8, 1904.6, to="ledger-db", size=1),
        C("slower_code", "ledger-1", 1625.5, factor=3.58),
    ], load=UP, log=[(1599, "release", "ledger"), (1185, "release", "fraud")]),
    # memory leaks for half an hour, and the collector keeps up until the crowd comes
    "outage_36": Outage("tickets", 22, [
        C("leak", "price-list", 420, kb=8.0),
        C("more_traffic", "GET /event", 2540, factor=2.6),
    ], [
        C("smaller_pool", "entry", 1530.2, 1821.2, size=2),
        C("slower_network", "node-7", 2545.3, ms=10.2),
        C("colder_cache", "event-cache", 693.1, 950.8, ttl={"artists": 164.0}),
        C("smaller_pool", "events", 276, size=3),
        C("errors", "fraud-check-1", 2581.2, share=0.127),
        C("slower_network", "zone a - zone c", 2559.9, 2825, ms=1.89),
        C("slower_partner", "mail-relay", 1068.4, factor=3.52),
        C("more_calls", "sales", 2547.8, op="buy", call="seats-db.insert ticket", n=5.0),
    ], load=[(0, 0.88)], busy=0.42, log=[(2521, "release", "site"), (1990, "release", "artists")]),
}
