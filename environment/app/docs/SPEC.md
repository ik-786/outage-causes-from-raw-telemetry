# What caused the outage?

Many services work together to answer the users of a company. In the middle of an hour an alarm goes off: too many
requests of one endpoint fail or take too long. In the same hour about ten things have changed: releases, settings, a
busy neighbour on a host, a slower disk, more customers. Often one of these changes caused the outage. Sometimes it took
two that would have done no harm alone. And sometimes it was none of them, there was simply more traffic than the system
could stand. The program gets what monitoring kept of the hour and says which.

## 1. The system

**Requests.** Users send requests to *endpoints* at random, independently of each other. Traffic rises and falls over the
hour, for all endpoints alike; that is not a change, however strong it is. An endpoint is an operation of the service
`gateway`. An operation needs CPU time and calls operations of other services, statements of databases and partners
(services of other companies), in the order given in `system.json`; calls with the same number under `parallel` are all
made at the same time, also if one of them is made several times. How often a call is made for one request is not written
down: some are made several times, one after the other, and some only by a part of the requests. A request fails if the
service itself runs into an error, or if a call fails for good that is not `optional`.

**Instances and workers.** A service runs as several instances, each on a host. An instance has a fixed number of
`workers`. A worker takes one request and keeps it from its beginning to its end, also while the request waits for the
calls it makes. A request that finds no free worker waits in the queue of the instance. The instance knows nothing about
this wait: its own numbers and its spans begin when a worker takes the request.

**Connections.** Every instance (except those of `gateway`) has a limited number of `connections` to each service,
database, cache or partner that it calls. A call needs one from the moment it is sent to its end. If all are in use the
call waits for one, for at most 5 s, then it has failed for good. What the caller measures begins when the call has its
connection.

**Timeouts and retries.** A caller waits `timeout_s` for an answer. Then it gives up, gives the connection back and, if
there are `retries` left, tries again after about 50 ms (about 100 ms the next time), at the instance whose turn it is
then. A failed answer is treated in the same way. The called instance does not notice that nobody is waiting any more and
does the work to its end.

**Balancing.** `in turn`: every caller goes round the instances. `fewest open`: it takes the instance to which it has the
fewest open calls itself.

**Hosts.** All threads that have something to compute share the cores of their host equally; a thread uses one core at
most.

**Databases.** A database is one instance with more workers than anybody needs. A statement needs CPU time and reads from
the disk, one read after the other. The disk does `disk_channels` reads at the same time, the others wait in a queue.
Between `begin` and `commit` a request keeps one connection. A statement with `locks_row_of` has to have a row of that
table for itself, until the `commit`, or until its own end if there is no transaction. Mostly it is a row that nobody else
wants; the `hot_share` of these statements want one of a few `hot_rows`.

**Caches.** A cache keeps the `capacity` items that were used last, each for `ttl_s` at most. For a call with
`unless_in_cache` the service first asks the cache for a key; only if the cache does not have it (or does not answer in
time) is the call made, and its answer is stored in the cache. An operation can also write to a cache directly (`"call":
"geo-cache.set"`); such an item replaces the old one.

**Garbage collection.** Services with `garbage_collection` use up memory with every request. When the heap is full the
instance stands still for `pause_ms` + `pause_ms_per_live_gb` × (memory that is still needed, in GB), while `threads`
threads of the collector run on the host.

**Network.** A message takes some tenths of a millisecond within a zone, a little more between zones and next to nothing
within a host. If a packet is lost it is sent again after 200 ms, then after another 400 ms, and so on.

CPU times, reads and the times of partners differ from request to request: they are gamma distributed with shape 2 (some
CPU times with shape 3, those of partners on top of a fixed part), and what one request needs does not depend on what else
is going on.

## 2. What can change

| `what` | `where` | the change |
|---|---|---|
| `slower_code` | a service, one of its instances, or a database | its requests need more CPU time; at a database it is one of the statements |
| `more_calls` | the service that makes the calls | an operation makes one of its calls more often than before |
| `errors` | a service or one of its instances | a part of the requests fails at once, through no fault of others |
| `leak` | a service | every request leaves some memory behind that is never given back |
| `smaller_pool` | a service | its instances have fewer workers, or fewer connections to one of the services that they call |
| `colder_cache` | a cache | it was emptied, or has less room, or keeps items for a shorter time |
| `blocked_table` | a database | something holds a whole table: statements with `locks_row_of` this table wait for its end |
| `slower_disk` | a database | every read takes longer |
| `busy_host` | a host | something else runs on its cores all the time |
| `slower_network` | a host, or two zones as `zone a - zone b` | messages to and from this host, or between these zones, take longer or get lost more often |
| `slower_partner` | a partner | its answers take longer |
| `more_traffic` | an endpoint | more requests of users to this endpoint only |

The first seven are the work of people and belong in the log of the hour (section 5): changes of code (`slower_code`,
`more_calls`, `errors`, `leak`) as a `release`, or a `migration` if it is a database; `smaller_pool` and `colder_cache` as a
change of `config`, or a `restart` if the cache was emptied; `blocked_table` as a `migration`. Now and then somebody forgets
to write down a release. The other five are in no log.

A release reaches the instances of a service one after the other, all of them within four minutes. If only one instance of
a service gets it, `where` is the name of the instance (`search-2`), otherwise the name of the service (`search`). All other
changes happen at one moment. A change lasts to the end of the hour or is taken back before.

## 3. The alarm

Every 15 s and for every endpoint monitoring looks at all requests that ended in the last two minutes. A request is bad if
it failed or took longer than the objective of its endpoint. The alarm goes off when a tenth of them is bad.

## 4. The causes

Between eight and twelve changes happen in every hour. The causes are the smallest set of them that is enough for the alarm.
They are defined by experiment: the same hour with the same users was run again with other sets of changes, and

- with the causes alone, the alarm goes off;
- with all changes except one of the causes, whichever it is, it does not, and no endpoint ever has more than 5 % bad
  requests.

There are one or two causes, or none: then the alarm goes off at the same time (within a minute) without any change. No
outage is a close call: if there are causes, both statements are also true with a tenth less and with a tenth more traffic
in the whole hour.

The other changes are just as real. They can be bigger, they can be closer to the alarm, and they can be right where the
bad requests pass. What follows from a change, such as queues, timeouts, retries and slow answers elsewhere, is not another
change.

## 5. The files of a case

All times are in seconds since the beginning of the hour. The files end five minutes after the alarm.

**`alarm.json`** – `endpoint`, `time` and `share` of bad requests when the alarm went off.

**`system.json`** – the system, with the words of section 1. It was written down a week ago. Since then two or three
instances of services have been moved to another host, none of them of the service that writes no spans (see below);
everything else is still right at the beginning of the hour. `services`: `instances` with their hosts, `workers`,
`balancing`, `connections`, `garbage_collection`, and for every operation the calls in their order. `databases`: `host`,
`disk_channels`, `statements`, `hot_rows` per table. `caches`: `host`, `capacity`, `ttl_s` per kind of item (`null`: for
ever). `partners`, `hosts` with `cores` and `zone`, and `endpoints` with their operation and objective. Changes of the
hour are not in it.

**`changes.csv`** – the log of what people did, or took back: every `release`, change of `config`, `migration` and
`restart`, with its `time` (up to 20 s before the first effect), the `component` and the `version`. What it changed is not in
the log, some entries changed nothing that anybody could notice, and a release can be missing.

**`metrics.jsonl.gz`** – one line per host, instance, database and cache: `target`, `time` of its scrapes, and its series
with one value per scrape. Every target is scraped every 15 s, each at its own moment; some scrapes are missing. Counters
only grow, except that they begin again at zero when the instance gets a release or a restart. Everything below is a
counter unless it is marked with (now), which is the value at the moment of the scrape. CPU time is known for whole hosts
only, not for the instances on them.

- hosts: `cpu_ms` used on all cores together, by whatever runs there; `threads_running` (now), threads that want to
  compute;
- all others: `requests` per operation (or statement, with `commit`; `get` and `set` for caches): `ok`, `failed`, and `ms`,
  the sum of the times from the beginning of the work to its end; for `gateway` also `too_slow`, those among `ok` that took
  longer than the objective;
- services: `workers_busy` (now); `calls` per called service: number of attempts that were `ok`, `failed`, or ended with a
  `timeout`, `ms`, the sum of their times as the caller sees them, and connections `open` (now); with garbage collection:
  `gc_ms` spent standing still, `heap_live_mb` (now), memory that was still needed at the last collection;
- databases: `reads` from the disk, `read_ms`, the sum of their times including the queue of the disk; `waiting_for_rows`
  (now), statements that wait for a row or a table;
- caches: `gets`, `hits`, `evicted`, `items` (now).

**`spans.csv.gz`** – complete traces of a random sample of the requests, about 80 a minute. A row is either a request at an
instance (`kind` = `server`) or one attempt of a call that it makes (`client`): `trace`, `span`, `parent` (0: the request of
a user), `instance` that wrote the row, `operation` that was called, `start_ms`, `duration_ms`, `status` (`ok`, `failed`,
and for calls `timeout`). Databases, caches and partners write no spans, and calls to caches are left out. One of the services
writes no spans either. It passes the number of the trace on, so what it calls is there: the `parent` of such a row is the
call to the service without spans, as if its caller had made the calls itself. A span is written when it ends; what had not
ended with the file is missing. `start_ms` is the time on the clock of the host. These clocks are off by up to half a second,
each by another amount (they differ by 5 ms or more), and keep their error all the time. Durations are right, and so are the
times in the other files.

## 6. The output

```json
{"causes": [{"where": "search-2", "what": "slower_code", "since": 1834}]}
```

`causes` is a list with none, one or two entries, in any order. `where` and `what` are as in section 2; `since` is the
moment of the change, also if it did no harm for a while; of a release, the moment at which the first instance got it. It
may be off by 60 s.

## 7. Grading

The program is run on 36 outages of other systems: other companies, services, hosts and traffic. Its answer is meant to be
part of the alarm, so a run may take 10 s on one core. It sees nothing but the files of the case. All 36 answers have to be
right: every cause, and nothing else.
