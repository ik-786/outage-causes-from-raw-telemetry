# outage-causes-from-raw-telemetry

[![CI](https://github.com/ik-786/outage-causes-from-raw-telemetry/actions/workflows/ci.yml/badge.svg)](https://github.com/ik-786/outage-causes-from-raw-telemetry/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11-blue) ![format](https://img.shields.io/badge/format-Terminal--Bench%20%2F%20Harbor-lightgrey) ![license](https://img.shields.io/badge/license-MIT-lightgrey)

**The alarm goes off, and ten things have changed in the last hour. Which of them did it? Write a program that
finds out from metrics and traces, in systems it has never seen. The answer can be one change, two that would have done no
harm alone, or none of them.**

An agent benchmark task in the [Terminal-Bench](https://www.tbench.ai/) / Harbor format, from site reliability
engineering. This is the question that every on-call engineer has at three in the morning. The agent gets a description of
the systems, three outages with their answers, and four hours. Its program is then run on 36 other outages in other
systems, ten seconds each, and all 36 answers have to be right.

![An outage spreads through a system of services](docs/outage.gif)

One of the three examples, with eleven changes in 40 minutes. The release of `site` at minute 18 did no harm, and neither
would have the one of `price-list` at minute 37, had it been the only one. `artists` changed in the same way as
`price-list`, half a minute before, and has nothing to do with it. Nor have the other eight.

**90 percent are quick, the rest is not.** A frontier agent (Opus 5.6) had the task description, the three examples and
four hours. It wrote a simulator of such systems, a queueing model, and 28 versions of its program, and tested them on some
90 outages of its own. Measured afterwards on the 36, the versions had 34 right after an hour and a half, and in the two and
a half hours that followed never more. It handed in 33.

![What each version of the agent's program gets right](docs/agent.png)

All 36 are needed. An alarm that accuses the wrong team one time in twelve is worse than none.

## Why it is hard

- **The loudest component is seldom the guilty one.** A service that waits for a slow database looks slow itself, one
  behind a limit that is too low looks healthy, and an instance that runs out of workers reports that it is as fast as
  ever, because its own numbers begin when a worker takes the request.
- **Harmless changes are everywhere.** Every hour has eight to twelve changes of twelve kinds. Most of them did no harm, also
  not together. Many are bigger than the cause, and most outages have one within seconds of it.
- **Being different is not being guilty.** 16 of the 36 outages took two changes, a quarter of an hour to half an hour apart,
  each of them harmless alone. In five outages nothing was wrong at all, there were only too many customers. To tell these
  cases apart a program has to know what *would have* happened, so it needs a model of the whole system.
- **The telemetry is what one really has**, and it leaves out just what one would like to know:

| What is missing | How one can know it all the same |
|---|---|
| Which service uses the processors: CPU time is known per host only | from the requests of everybody on the host, over all hosts |
| Where the instances are: the inventory is a week old, and two or three have been moved since | every host has its own clock, and the clocks do not agree |
| The traces of one of the services | what a database was asked, less what all the others asked |
| Now and then a release in the log | the counters of its instances begin again at zero, one after the other |
| Slow disks, busy neighbours, lost packets, slow partners: they are in no log | only their effect on everybody who has to do with them |

![The clocks in the traces show where the instances are](docs/clocks.png)

The first example. All instances of a host keep the same time, right or wrong. Three of them keep the time of another host
than the one where the inventory has them.

The usual rules of thumb do not get far, even if it is enough to name one guilty component and nothing else is asked
([`dev/rules_of_thumb.py`](dev/rules_of_thumb.py)):

| Rule of thumb | names one of the causes in |
|---|---|
| the last entry in the log before the alarm | 6 of 36 outages |
| the component with the most errors | 3 |
| the component that got slower than all others | 9 |
| the first component that got slower | 10 |
| the busiest host | 1 |
| down the traces of the bad requests to the slowest call | 14 |

## The answers are experiments

"Root cause" is usually an opinion. Here it is a measurement. The hour is a simulation, so it can be run again with the
same users and other changes ([`dev/check_causes.py`](dev/check_causes.py), repeated in CI):

- with nothing but the causes the alarm goes off, less than two minutes before or after the time at which it did;
- with everything but one of the causes, whichever it is, it does not: never more than 5 % bad requests at any endpoint;
- if there is no cause, it goes off at the same time without any change.

There is an alarm with the causes, and none without one of them, with a tenth less and with a tenth more traffic as well. So
no answer is a close call.

![The same hour with four sets of changes](docs/experiment.png)

## The 36 outages

15 have one cause, 16 have two, and five have none. The causes were chosen by hand, and in 24 outages three or four
harmless changes near the alarm as well. All others were drawn by [`dev/random_outages.py`](dev/random_outages.py), which
keeps only what does no harm together with everything else. Each of the twelve kinds of change is a cause at least twice.

A few of them:

| | What happened | What makes it hard |
|---|---|---|
| 03 | `payments` got three workers instead of ten, and 34 minutes later the bank of the cards needed twice as long | three are enough if the bank is fast |
| 05 | one instance of `accounts` fails at once | it is always free, so it gets most of the requests |
| 07 | since a release `catalog` leaks memory | it runs out 33 minutes later, and the releases just before the alarm are innocent |
| 08 | half of the answers of `customers` are errors | the errors of `currency` are more, and matter less |
| 10 | the service in front has four workers instead of twenty | it reports that it is as fast as ever |
| 11 | `couriers` got a single connection to its database, and 21 minutes later everybody looked where his dinner is | one is enough until then |
| 13 | nothing | twelve harmless changes, and too many customers |

An answer is right if every cause is there, with the right component, the right kind of change and the moment it
happened to within a minute, and nothing else. [`SPEC.md`](environment/app/docs/SPEC.md) tells the agent all of this.

## Where the telemetry comes from

[`simulation/`](simulation) follows every request through the system, event by event, 30 to 60 million events for an hour:
workers, queues, connection pools, timeouts and retries, transactions with row locks, disks, caches that forget the least
recently used, garbage collection, cores shared by everybody on a host, lost packets. It describes eight companies (a shop, a
bank, a ride service, a video platform and so on) with 14 to 16 components each, 24 to 32 instances of services on 9 to 14
hosts; a seed decides how many instances there are, where they run and how much everything takes. What a request needs does
not depend on what else happens, so two runs of an hour differ only by what was changed, and every machine gets the same
numbers. [`simulation/telemetry.py`](simulation/telemetry.py) then keeps what monitoring would keep, with its gaps.

The simulation is checked against results of queueing theory that it knows nothing about
([`dev/check_theory.py`](dev/check_theory.py), repeated in CI):

| | simulation | theory | |
|---|---|---|---|
| waiting for one of 12 workers | 14.26 ms | 14.01 ms | Erlang C |
| four cores shared by all threads, time per request | 19.15 ms | 19.17 ms | Erlang C |
| one core shared by all threads, time per request | 49.86 ms | 50.00 ms | D / (1 − utilization) |
| waiting for the disk | 1.735 ms | 1.750 ms | Pollaczek–Khinchine |
| waiting for a row | 11.25 ms | 11.25 ms | Pollaczek–Khinchine |
| hits of an LRU cache | 59.25 % | 59.28 % | Che's approximation |
| attempts per call with two retries | 1.559 | 1.560 | 1 + p + p² |
| busy workers | 17.71 | 17.34 | Little's law |

## The reference solution

[`solution/find_causes.py`](solution/find_causes.py) needs numpy and scipy and a few seconds per outage. It does not use
the order of events, and not how bad anything looks.

1. **What is missing** is worked out first: where the instances are, from the clocks; the releases that nobody wrote down,
   from the counters; and what the service without traces calls, from what the others did not call.
2. **Symptoms travel, parameters do not.** Whatever breaks, the CPU time that a request needs, the calls it makes, the
   share of hits of a cache and the time of a disk read without its queue stay what they are, unless something changed
   exactly them. So it measures these parameters for every component over the whole hour, and every step in one of them is a
   change.
3. **Who was busy?** Monitoring has CPU time per host only. It is the sum over the instances on the host: requests, times
   the CPU time that each needs, and whatever else runs there. How long a request is busy with itself is known from its
   times, and that is its CPU time times what it costs to share the cores. Both together, over all hosts, tell slower code
   from a busy neighbour, and both from a service that only waits.
4. **What would have happened?** A model of the whole system, layer by layer, with a queue for every pool of workers,
   connections, cores, disks and rows, is set up with the parameters from the beginning of the hour. For no change, for
   every single one and for every pair that could matter it calculates how much traffic the system would stand.
5. The causes are the changes with which it does not stand the traffic there was, while with a part of them it does.

![How much traffic the systems stand with the causes, and with a part of them](docs/margins.png)

One row per outage. Blue: the traffic that the system stands with the causes, by the model. Grey: with a part of them only.

How far does this reach beyond the 36? After the last change of the program, `dev/random_outages.py` drew 72 new outages on
GitHub's machines and proved them. The program gets 69 of them right. Once it takes added calls for slower code, and twice it
misses that a release which added calls did harm only when much more traffic came.

## Validation

The reference scores 1, an empty submission 0. 24 wrong programs, each of them the reference with one or two small edits
([`validation/wrong_solutions.py`](validation/wrong_solutions.py), repeated in CI), all score 0:

| Program | What it misses | wrong on |
|---|---|---|
| `last_change` | Blames whatever changed last before the alarm. | 33 of 36 |
| `biggest_change` | Blames the parameter that changed by the largest factor. | 30 of 36 |
| `one_cause` | Never thinks of two changes that are harmless alone and too much together. | 16 of 36 |
| `all_that_harms` | Blames the changes that do most harm together, also if one of them would have been enough. | 9 of 36 |
| `somebody_did_it` | Always finds somebody to blame, also when there was simply too much traffic. | 5 of 36 |
| `traffic_as_always` | Asks what the change does at the usual traffic, not at the traffic there was. | 1 of 36 |
| `limit_reached` | Reports when a lowered limit was first reached, not when it was lowered. | 8 of 36 |
| `inventory_is_right` | Looks for the instances where last week's inventory has them. | 4 of 36 |
| `log_is_complete` | Knows only the releases that somebody wrote down. | 4 of 36 |
| `traces_are_complete` | Believes that a service that writes no spans calls nobody. | 6 of 36 |
| `nobody_else` | Takes all CPU time of a host for that of the services on it. | 2 of 36 |
| `waiting_is_work` | Believes that a request is busy when it only waits for a connection. | 10 of 36 |
| `busy_disk_is_slow_disk` | Takes the time of a read including the queue of the disk for the speed of the disk. | 9 of 36 |
| `names_the_service` | Names the service, also if only one of its instances got the release. | 1 of 36 |
| `errors_of_others` | Takes a failed request for an error of the service, also if a call that it made had failed. | 2 of 36 |
| `misses_are_more_calls` | Takes the queries that a colder cache lets through for calls that a release has added. | 1 of 36 |
| `loss_is_delay` | Takes lost packets for a longer way: the mean is the same, but not the requests that wait 200 ms. | 1 of 36 |
| `queue_is_network` | Takes the time that a request waits for a free worker for a slower network, because nobody has measured it. | 1 of 36 |
| `workers_never_run_out` | Forgets that a request keeps its worker while it waits for others. | 2 of 36 |
| `connections_never_run_out` | Forgets that calls wait for a connection. | 3 of 36 |
| `cores_not_shared` | Forgets that whoever is busy on a host makes all others on it slower. | 7 of 36 |
| `balancing_ignored` | Assumes that every instance gets its turn, also where the free ones are preferred. | 2 of 36 |
| `every_call_matters` | Lets a request fail with a call that is optional. | 4 of 36 |
| `disk_never_busy` | Forgets that reads wait for the disk. | 3 of 36 |

## Layout

```text
instruction.md                  the task statement the agent sees
task.toml                       metadata and limits
environment/Dockerfile          python:3.11-slim with numpy and scipy
environment/app/docs/SPEC.md    systems, changes, alarm, files, output, grading
environment/app/examples/       three outages with their answers
solution/find_causes.py         reference solution (oracle)
tests/outages/                  the 36 hidden outages, one zip archive each
tests/test_outputs.py           runs and grades
tests/check.py                  compares an answer with the truth
tests/sandbox.py                the case, the standard library, numpy and scipy, nothing else
simulation/                     event simulation (C and Python), the eight companies, the changes, the outages, the telemetry
validation/wrong_solutions.py   the wrong programs, as exact edits of the reference
dev/                            proofs, checks against theory, random outages, rules of thumb, figures
scripts/run_local.py            runs the task, the wrong programs and other outages without Docker
```

## Running it

With Docker:

```bash
docker build -t task-env environment
# reference solution, expect 1
docker run --rm -v "$PWD/tests:/tests" -v "$PWD/solution:/solution" task-env \
  bash -c "bash /solution/solve.sh && bash /tests/test.sh; cat /logs/verifier/reward.txt"
# no program, expect 0
docker run --rm -v "$PWD/tests:/tests" task-env bash -c "bash /tests/test.sh; cat /logs/verifier/reward.txt"
```

Without Docker (Python 3.11, numpy, scipy, pytest; gcc for the simulation), from the repository root:

```bash
python scripts/run_local.py --oracle
python scripts/run_local.py --solution my_program.py
python solution/find_causes.py environment/app/examples/example_2 --explain    # what the reference finds, and what would have happened
python dev/check_causes.py outage_06                       # the experiments that prove the answer
python dev/random_outages.py random 1000 20                # 20 new outages that nobody has seen ...
python scripts/run_local.py --score my_program.py random   # ... and how a program does on them
```

## Notes

- The answers are public in this repository, so the 36 outages suit demonstration and agent development. For a private
  benchmark let `dev/random_outages.py` draw new ones: it proves every answer in the same way.
- Real outages have more kinds of causes, real systems have more kinds of queues, and some real changes are gradual. The
  task keeps to what can be stated completely on a few pages.

## Related work

- [RCAEval](https://arxiv.org/abs/2412.17015) (735 failures injected into three demo applications) and
  [OpenRCA](https://github.com/microsoft/OpenRCA) are widely used benchmarks for root cause analysis with telemetry.
- [Fang et al., 2025](https://arxiv.org/abs/2510.04711) show that simple rules do as well as published methods on four public
  benchmarks of this kind, because most faults are easiest to see in the component into which they were injected.

This task is different in three ways: the answer is a program that has to work in systems it has never seen, most of the
changes are innocent, and what is a cause is not declared but measured, by running the hour again.

## License

MIT
