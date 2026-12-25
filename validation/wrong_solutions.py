"""Plausible but wrong programs, each one or two edits away from the reference solution.

Each is what a competent implementation looks like when it misses one property of the systems, the telemetry or the question.
scripts/run_local.py builds every variant from solution/find_causes.py and requires it to fail.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Wrong:
    name: str
    what: str
    edits: tuple[tuple[str, str], ...]

    def source(self, reference: str) -> str:
        for fixed, broken in self.edits:
            if reference.count(fixed) != 1:
                raise ValueError(f"{self.name}: this is not exactly once in the reference: {fixed}")
            reference = reference.replace(fixed, broken)
        return reference


PAIRS = "[(x, y) for x, y in combinations(found, 2) if x.until > y.since + CELL]"

WRONG = [
    # --- the question
    Wrong(
        "last_change",
        "Blames whatever changed last before the alarm.",
        (
            (
                "    small, large = [()] + [(x,) for x in found]",
                "    return (found[-1],)\n    small, large = [()] + [(x,) for x in found]",
            ),
        ),
    ),
    Wrong(
        "biggest_change",
        "Blames the parameter that changed by the largest factor.",
        (
            (
                "    small, large = [()] + [(x,) for x in found]",
                "    return (max(found, key=lambda x: abs(np.log(max(x.after, 1e-3) / max(x.before, 1e-3)))),)\n    small, large = [()] + [(x,) for x in found]",
            ),
        ),
    ),
    Wrong("one_cause", "Never thinks of two changes that are harmless alone and too much together.", ((PAIRS, "[]"),)),
    Wrong(
        "all_that_harms",
        "Blames the changes that do most harm together, also if one of them would have been enough.",
        (("    return max(stand, key=between)\n", "    return min(stand, key=stand.get)\n"),),
    ),
    Wrong(
        "somebody_did_it",
        "Always finds somebody to blame, also when there was simply too much traffic.",
        (("small, large = [()] + [(x,) for x in found]", "small, large = [(x,) for x in found]"),),
    ),
    Wrong(
        "traffic_as_always",
        "Asks what the change does at the usual traffic, not at the traffic there was.",
        (("    level = float(np.nanmedian(m.common[max(0, end - 4) : end]))\n", "    level = 1.0\n"),),
    ),
    Wrong(
        "limit_reached",
        "Reports when a lowered limit was first reached, not when it was lowered.",
        (
            (
                'self.changes.append(Change("smaller_pool", s, entries[-1], size',
                'self.changes.append(Change("smaller_pool", s, self.at(int(at[0])), size',
            ),
        ),
    ),
    # --- the telemetry
    Wrong(
        "inventory_is_right",
        "Looks for the instances where last week's inventory has them.",
        (("        self._spans(rows)\n        self._homes()\n", "        self._spans(rows)\n"),),
    ),
    Wrong(
        "log_is_complete",
        "Knows only the releases that somebody wrote down.",
        (('        for s in c.inventory["services"]:  # and those that nobody wrote down\n', "        for s in ():\n"),),
    ),
    Wrong(
        "traces_are_complete",
        "Believes that a service that writes no spans calls nobody.",
        (
            ("{**c.by_operation, **c.calls_to_dark}", "c.by_operation"),
            ("        if c.dark:\n            self._calls_in_the_dark()\n", ""),
        ),
    ),
    Wrong(
        "nobody_else",
        "Takes all CPU time of a host for that of the services on it.",
        (
            (
                "            if any(-20 < x.time - t < 40 for t in known)",
                "            if True or any(-20 < x.time - t < 40 for t in known)",
            ),
        ),
    ),
    Wrong(
        "waiting_is_work",
        "Believes that a request is busy when it only waits for a connection.",
        (
            (" * (8.0 if crowded > 0.55 or still > 0.02 else 1.0)", ""),
            ("            elif ratio > 0.2 and middle < 0.3 * ratio:", "            elif False:"),
        ),
    ),
    Wrong(
        "busy_disk_is_slow_disk",
        "Takes the time of a read including the queue of the disk for the speed of the disk.",
        (
            (
                "each[n > 20] = read_time(n[n > 20] / CELL / 1000, ms[n > 20] / CELL / 1000, k, most)",
                "each[n > 20] = ms[n > 20] / n[n > 20]",
            ),
        ),
    ),
    Wrong(
        "names_the_service",
        "Names the service, also if only one of its instances got the release.",
        (('found.append((e["component"], s, reached))', "found.append((s, s, reached))"),),
    ),
    Wrong(
        "errors_of_others",
        "Takes a failed request for an error of the service, also if a call that it made had failed.",
        (
            (
                'own = [k for k in spans if c.duration[k] < 4 and not any(c.status[q] != "ok" for q in c.children[k])]',
                "own = spans",
            ),
        ),
    ),
    Wrong(
        "misses_are_more_calls",
        "Takes the queries that a colder cache lets through for calls that a release has added.",
        (
            (
                '            if not any(t == x.more["call"] for _, _, t in self.cached.get((s, op), [])):\n                keep.append(x)\n',
                "            keep.append(x)\n",
            ),
        ),
    ),
    Wrong(
        "loss_is_delay",
        "Takes lost packets for a longer way: the mean is the same, but not the requests that wait 200 ms.",
        (("lost=bool(scatter > 0.35)", "lost=False"),),
    ),
    Wrong(
        "queue_is_network",
        "Takes the time that a request waits for a free worker for a slower network, because nobody has measured it.",
        (('c.status[p] != "timeout" and free[j][cell] and', 'c.status[p] != "timeout" and'),),
    ),
    # --- the system
    Wrong(
        "workers_never_run_out",
        "Forgets that a request keeps its worker while it waits for others.",
        (("        z.queue = (z.queue + w) / 2\n", ""),),
    ),
    Wrong(
        "connections_never_run_out",
        "Forgets that calls wait for a connection.",
        (("        z.wait = (z.wait + np.minimum(w, PATIENCE)) / 2\n", ""),),
    ),
    Wrong(
        "cores_not_shared",
        "Forgets that whoever is busy on a host makes all others on it slower.",
        (("            z.slow = (z.slow + slowdown(z.load, shared, guests)) / 2\n", ""),),
    ),
    Wrong(
        "balancing_ignored",
        "Assumes that every instance gets its turn, also where the free ones are preferred.",
        (("idle = n > 1 and self.prefers_idle.get(t)", "idle = False"),),
    ),
    Wrong(
        "every_call_matters",
        "Lets a request fail with a call that is optional.",
        (("            if q.optional:\n                gone = np.zeros_like(gone)\n", ""),),
    ),
    Wrong(
        "disk_never_busy",
        "Forgets that reads wait for the disk.",
        (
            (
                "            z.disk = (\n                z.disk + (slowdown(reads * p.read, at_once, readers) - 1) * p.read * 0.75\n"
                "            ) / 2  # reads vary less than exponential times\n",
                "",
            ),
        ),
    ),
]
