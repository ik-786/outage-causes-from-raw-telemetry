# Find what caused an outage

It is the middle of the night, an alarm says that customers get errors or wait too long, and in the last hour about ten
things have changed. Which of them did it? The loudest graph usually belongs to somebody else: a slow query makes the
services in front of it look broken, a limit that is too low makes everything behind it look healthy, and the release that
went out one minute before the alarm may have nothing to do with it. Often it was one change. Sometimes it took two that
would have done no harm alone, and sometimes it was none of them, only more traffic than the system could stand.

Write `/app/find_causes.py`, a program that finds out:

```
python /app/find_causes.py CASE_DIR OUTPUT.json
```

It gets one hour of metrics, a sample of traces, the log of changes and the inventory of the system, and writes the
smallest set of changes that was enough for the alarm: which component changed, what changed about it, and since when.

- `/app/docs/SPEC.md` describes the systems, the twelve kinds of change, the files and what is missing in them, the output
  and the grading.
- `/app/examples` has three outages, each with the correct output in `expected.json`.

Your program will be run on 36 other outages in other systems. The answers are not opinions: every hour was run again
without the causes, and there was no alarm, and with nothing but the causes, and there was one. All 36 have to be right.

Use a single file, Python 3.11, and nothing but the standard library, numpy and scipy. A run may take ten seconds.
