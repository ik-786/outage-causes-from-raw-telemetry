"""Compares an answer with the truth."""

from __future__ import annotations

TOLERANCE = 60.0  # s


def name(c: dict) -> str:
    return f"{c['what']} at {c['where']} since {c['since']:.0f} s"


def check(answer, truth: dict) -> str | None:
    """What is wrong with the answer, or None."""
    if not isinstance(answer, dict) or not isinstance(answer.get("causes"), list):
        return f"the output has to be an object with a list of causes, not {str(answer)[:200]}"
    left = []
    for c in answer["causes"]:
        since = c.get("since") if isinstance(c, dict) else None
        if isinstance(since, bool) or not isinstance(since, (int, float)) or not {"where", "what"} <= set(c):
            return f"every cause needs where, what and since: {str(c)[:200]}"
        left.append(c)
    missing = []
    for t in truth["causes"]:
        hit = next(
            (
                c
                for c in left
                if (c["where"], c["what"]) == (t["where"], t["what"]) and abs(c["since"] - t["since"]) <= TOLERANCE
            ),
            None,
        )
        if hit:
            left.remove(hit)
        else:
            missing.append(t)
    problems = [f"missing: {name(t)}" for t in missing] + [f"not a cause: {name(c)}" for c in left]
    return "; ".join(problems) or None
