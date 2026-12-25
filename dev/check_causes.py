"""Proves the answers by running every hour again with other sets of changes.

    python dev/check_causes.py [NAME ...]

- the causes alone bring the alarm within two minutes of the time at which it was, and also at some time of the hour with a
  tenth less and with a tenth more traffic;
- all changes but one of the causes do not, also with a tenth less and with a tenth more traffic: never more than 5 % bad
  requests at any endpoint;
- if there is no cause, the alarm goes off at the same time without any change.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "simulation"))

from changes import alarm, worst  # noqa: E402
from outages import AFTER, EXAMPLES, HIDDEN, Outage  # noqa: E402

LESS, MORE, HARMLESS = 0.9, 1.1, 0.05


def proof(o: Outage, enough: tuple = (LESS, 1.0, MORE), harmless: tuple = (MORE, 1.0, LESS)) -> Iterator[tuple[bool, str]]:
    """One line for every run: is it as it has to be, and what was seen? With these factors on the traffic."""
    first = alarm(o.run())
    if first is None:
        yield False, "NO ALARM"
        return
    t, endpoint, _ = first
    # the causes come before the alarm, and everything else before the files end
    yield (
        all(c.at <= t for c in o.causes) and all(c.at < t + AFTER for c in o.changes),
        f"{o.domain}: alarm at {t:.0f} s, {endpoint}",
    )

    def again(what: str, factor: float, changes: list, end: float, good) -> tuple[bool, str]:
        r = o.scaled(factor).run(changes, end)
        a, w = alarm(r), worst(r)
        return good(
            a, w
        ), f"{what:46s} traffic x {factor:.1f}   {f'alarm at {a[0]:.0f} s' if a else 'no alarm':18s} most bad requests {w:.3f}"

    soon = min(o.end, t + AFTER)
    if not o.causes:
        yield again("no change at all", 1.0, [], soon, lambda a, w: a is not None and abs(a[0] - t) <= 60)
        return
    for factor in enough:  # at the same traffic it is the same alarm
        yield again(
            "causes alone",
            factor,
            o.causes,
            soon if factor == 1.0 else o.end,
            lambda a, w: a is not None and (factor != 1.0 or abs(a[0] - t) <= 120),
        )  # noqa: B023
    for c in o.causes:
        for factor in harmless:
            yield again(
                f"without {c.what} {c.where}",
                factor,
                [x for x in o.changes if x is not c],
                soon,
                lambda a, w: a is None and w < HARMLESS,
            )


def lines(o: Outage) -> list[tuple[bool, str]]:
    return list(proof(o))


def main() -> int:
    everything = {**EXAMPLES, **HIDDEN}
    names, wrong = sys.argv[1:] or list(everything), 0
    with ProcessPoolExecutor() as pool:
        for name, seen in zip(names, pool.map(lines, [everything[n] for n in names])):
            wrong += not all(ok for ok, _ in seen)
            print(
                "\n".join([f"{name}  {seen[0][1]}"] + [f"   {'ok   ' if ok else 'WRONG'} {text}" for ok, text in seen[1:]]),
                flush=True,
            )
    print(f"{len(names)} outages, {wrong} wrong")
    return wrong > 0


if __name__ == "__main__":
    sys.exit(main())
