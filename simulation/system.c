/* A system of services, event by event.
 *
 * Hosts share their cores equally among all runnable threads. An instance of a service has a fixed number of workers; a
 * worker keeps one request from start to end and waits with it for whatever the request waits for. Requests that find no
 * free worker wait in the instance's queue. Every instance has a limited number of connections to each service it calls.
 * A caller gives up after its timeout and may try again; the callee does not notice and goes on working.
 *
 * Time is counted in integer nanoseconds. Random numbers belong to requests, not to the order of events: the third
 * database query of a request takes the same CPU time whatever else happens, so two runs differ only by what was changed.
 * Nothing but + - * / is done with floating point numbers, so every machine gives the same result.
 */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef int64_t i64;
typedef uint64_t u64;
typedef int32_t i32;
typedef uint32_t u32;

/* ---- what Python passes ------------------------------------------------------------------------------------------ */

enum { APP, DATABASE, CACHE, EXTERNAL };
enum { S_CPU, S_WAIT, S_DISK, S_LOCK, S_CALL, S_CACHED, S_BEGIN, S_COMMIT };
enum { OK, OWN_ERROR, DOWNSTREAM, REJECTED, GAVE_UP };
enum { C_BACKGROUND, C_INST_CPU, C_OP_CPU, C_COUNT, C_WORKERS, C_CONNECTIONS, C_CAPACITY, C_TTL, C_FLUSH, C_DISK, C_BLOCK,
       C_LEAK, C_DELAY, C_LOSS, C_ZONE_DELAY, C_EXTERNAL, C_TRAFFIC, C_ERRORS, C_INST_ERRORS };

typedef struct { i32 cores, zone; } Host;
typedef struct {
    i32 kind, first_inst, n_inst, balance; /* balance: 0 in turn, 1 fewest open requests */
    i32 queue_limit, gc_threads, channels, pad; /* channels: reads the disk can do at the same time */
    double heap, live, alloc, gc_base, gc_per;  /* bytes, bytes, bytes per request, s, s per byte that is alive */
    double disk_read;                           /* s */
} Service;
typedef struct { i32 service, host, workers, pad; } Inst;
typedef struct { i32 service, first_step, n_steps, pad; double own_error; } Op;
typedef struct {
    i32 type, group, target, link; /* target: op; link: whose connections it uses */
    i32 shape, retries, optional, table;
    i32 space, cache_get, cache_set, cache_link;
    double prob, count, mean, base; /* mean, base: s */
    double timeout, backoff, hot;   /* s, s, chance that the row is one of the hot ones */
} Step;
typedef struct { i32 caller, target, size, pad; double patience; } Link; /* size: per instance of the caller */
typedef struct { i32 db, hot_rows; } Table;
typedef struct { i32 cache, first_key, n_keys, pad; double ttl, rate; } Space; /* rate: gets per s, to fill the cache before the start */
typedef struct { i32 service, capacity; } Store;
typedef struct { i32 op, pad; double rate, objective; } Endpoint;
typedef struct { i64 time; i32 type, index; double value; } Change;

typedef struct {
    i32 n_hosts, n_services, n_insts, n_ops, n_steps, n_links, n_tables, n_spaces, n_stores, n_endpoints, n_changes, n_zones;
    const Host *hosts; const Service *services; const Inst *insts; const Op *ops; const Step *steps; const Link *links;
    const Table *tables; const Space *spaces; const Store *stores; const Endpoint *endpoints; const Change *changes;
    const double *zone_delay;                          /* [zone][zone], s, one way */
    const double *zipf_prob; const i32 *zipf_alias;    /* per key */
    const double *load; i32 n_load, pad;               /* [endpoint][minute], factor on the rate */
    double jitter, resend; /* mean random part of the delay, s; time until a lost packet is sent again, s */
    u64 seed;
    i64 start, end, scrape; /* ns; users come from 0 on, scrapes from start */
    double trace_share;
} Config;

typedef struct {
    i64 max_roots, max_spans, max_scrapes;
    i64 n_roots, n_spans, n_events;
    i32 *root_endpoint, *root_status; i64 *root_time, *root_latency;
    i64 *span_trace, *span_id, *span_parent, *span_start, *span_end;
    i32 *span_op, *span_inst, *span_kind, *span_status, *span_attempt;
    double *samples; i64 *sample_time;              /* targets: hosts, then instances */
    const i64 *sample_first; const i32 *sample_width; i32 *sample_count;
} Output;

/* ---- random numbers and the logarithm ---------------------------------------------------------------------------- */

static u64 mix(u64 z) {
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}
static u64 draw(u64 *s) { return mix(*s += 0x9e3779b97f4a7c15ULL); }
static double uniform(u64 *s) { return (double)(draw(s) >> 11) * (1.0 / 9007199254740992.0); }
static u64 child(u64 s, u64 k) { return mix(s ^ mix(k * 0x9e3779b97f4a7c15ULL + 0x1234567)); }

static double ln(double x) { /* x > 0 */
    union { double d; u64 u; } v = { x };
    int e = (int)((v.u >> 52) & 2047) - 1022;
    v.u = (v.u & 0xfffffffffffffULL) | 0x3fe0000000000000ULL; /* 0.5 <= d < 1 */
    if (v.d < 0.70710678118654752) { v.d *= 2; e--; }
    double s = (v.d - 1) / (v.d + 1), q = s * s, t = 0;
    for (int k = 19; k >= 1; k -= 2) t = t * q + 1.0 / k;
    return 2 * s * t + e * 0.69314718055994531;
}
static double erlang(u64 *s, double mean, int shape) { /* the sum of `shape` exponential times */
    double p = 1;
    for (int k = 0; k < shape; k++) p *= 1 - uniform(s);
    return -ln(p) * mean / shape;
}
static int whole(u64 *s, double x) { /* a whole number with mean x */
    int n = (int)x;
    return n + (uniform(s) < x - n);
}

/* ---- state ------------------------------------------------------------------------------------------------------- */

enum { E_USER, E_CPU, E_ARRIVE, E_REPLY, E_TIMEOUT, E_AGAIN, E_FRAME, E_DISK, E_GC, E_CHANGE, E_SCRAPE };
typedef struct { i64 t; u64 seq; i32 type, a, b, c; u32 gen; i32 pad; } Event;

typedef struct { /* a request at an instance */
    i32 op, inst, step, left, pending, failed;
    i32 call; u32 call_gen;   /* the call it answers, -1: a user's request */
    i32 prev, next;           /* in a queue, or among the instance's threads that run */
    i32 frozen; double work;  /* the instance stands still: CPU time left, or -1 */
    i32 txn; u32 txn_gen; i32 owns_txn;
    i32 key, drawn, hit;
    i64 t_arrive, t_begin, t_read;
    double v_end; u32 job;
    u64 seed, rng;
    i64 trace, span, parent;
    i32 endpoint; u32 gen; i32 used;
} Frame;

enum { P_CALL, P_GET, P_FILL, P_SET, P_BEGIN, P_COMMIT };
typedef struct { /* a call, from the wish for it to its answer */
    i32 frame, step, phase, attempt, link, holds, inst, op, key, txn;
    i32 prev, next, waiting; u32 gen; i32 used, first;
    i64 t_sent, span; u64 seed;
} Call;

typedef struct { i32 link, inst, n, locks[4]; u32 gen; i32 used; } Txn;
typedef struct { i32 size, in_use, head, tail; } Pool;
typedef struct { i32 holder, head, tail; } Lock;
typedef struct { double v; i32 frame; u32 job; } Job;
typedef struct {
    double v, busy; i64 last; int n, background; u32 version;
    Job *heap; int size, room;
    double delay, loss;
} HostState;
typedef struct {
    i32 workers, busy, head, tail, queued, paused, run, frozen_head, frozen_tail, waiting;
    double cpu, cpu_factor, gc, live, alloc, leak, own_error, read_time;
    i64 rejected, reads, hits, gets, evicted;
    i32 disk_busy, disk_head, disk_tail;
    i64 *ok, *bad, *slow; double *secs;                /* per op of the service */
    i64 *link_ok, *link_bad, *link_late; double *link_secs; /* per link of the service */
} InstState;
typedef struct { i32 head, tail, count, capacity; } StoreState;

#define MAX_FRAMES 1500000
#define MAX_CALLS 1500000
#define MAX_TXNS 400000

static const Config *cf;
static Output *out;
static i64 now;
static u64 seq;
static Event *heap; static i64 heap_n, heap_room;
static Frame *frames; static Call *calls; static Txn *txns;
static i32 *free_frames, *free_calls, *free_txns; static i32 n_free_frames, n_free_calls, n_free_txns;
static HostState *hosts; static InstState *insts; static Pool *pools; static i32 *pool_first;
static Lock *locks; static i32 *lock_first; static i32 *table_blocked, *table_head, *table_tail;
static StoreState *stores; static i32 *store_of; static i32 *key_prev, *key_next, *key_in; static i64 *key_until;
static double *op_cpu, *op_error, *step_count; /* one value for every instance of the service, see place() */
static double *space_ttl, *disk_factor, *zone_extra, *external_factor;
static i32 *op_local, *link_local; static i32 *turn, *open_calls;
static double *extra; static u64 *user_count, *extra_count, *user_rng, *extra_rng; static double *load_max;
static i64 span_count, trace_count;
static int broken;

#define SPREAD 64 /* no service has more instances */
static i32 place(i32 k, i32 inst) { return k * SPREAD + inst - cf->services[cf->insts[inst].service].first_inst; }

/* ---- events ------------------------------------------------------------------------------------------------------- */

static int before(const Event *a, const Event *b) { return a->t < b->t || (a->t == b->t && a->seq < b->seq); }

static void push(i64 t, int type, i32 a, i32 b, i32 c, u32 gen) {
    if (heap_n == heap_room) { heap_room *= 2; heap = realloc(heap, heap_room * sizeof(Event)); }
    Event e = { t, seq++, type, a, b, c, gen, 0 };
    i64 i = heap_n++;
    while (i > 0) {
        i64 p = (i - 1) / 4;
        if (!before(&e, &heap[p])) break;
        heap[i] = heap[p];
        i = p;
    }
    heap[i] = e;
}

static Event pop(void) {
    Event top = heap[0], e = heap[--heap_n];
    i64 i = 0;
    for (;;) {
        i64 c = 4 * i + 1, best = c;
        if (c >= heap_n) break;
        for (i64 k = c + 1; k < c + 4 && k < heap_n; k++) if (before(&heap[k], &heap[best])) best = k;
        if (!before(&heap[best], &e)) break;
        heap[i] = heap[best];
        i = best;
    }
    heap[i] = e;
    return top;
}

static i64 ns(double s) { return (i64)(s * 1e9 + 0.5); }

/* ---- hosts: all runnable threads share the cores ------------------------------------------------------------------- */

static void advance(HostState *h, int cores) {
    int n = h->n + h->background;
    double dt = (double)(now - h->last);
    if (n > 0) {
        h->busy += dt * (n < cores ? n : cores);
        h->v += n <= cores ? dt : dt * cores / n;
    }
    h->last = now;
}

static void job_push(HostState *h, Job j) {
    if (h->size == h->room) { h->room = h->room ? 2 * h->room : 64; h->heap = realloc(h->heap, h->room * sizeof(Job)); }
    int i = h->size++;
    while (i > 0 && h->heap[(i - 1) / 2].v > j.v) { h->heap[i] = h->heap[(i - 1) / 2]; i = (i - 1) / 2; }
    h->heap[i] = j;
}
static void job_pop(HostState *h) {
    Job j = h->heap[--h->size];
    int i = 0;
    for (;;) {
        int c = 2 * i + 1;
        if (c >= h->size) break;
        if (c + 1 < h->size && h->heap[c + 1].v < h->heap[c].v) c++;
        if (h->heap[c].v >= j.v) break;
        h->heap[i] = h->heap[c];
        i = c;
    }
    h->heap[i] = j;
}
static int job_valid(const Job *j) { return frames[j->frame].used && frames[j->frame].job == j->job; }

static void schedule(int hi) { /* the next thread of this host that is done */
    HostState *h = &hosts[hi];
    int cores = cf->hosts[hi].cores, n = h->n + h->background;
    h->version++;
    while (h->size && !job_valid(&h->heap[0])) job_pop(h);
    if (!h->size) return;
    double dv = h->heap[0].v - h->v;
    if (dv < 0) dv = 0;
    i64 dt = (i64)(n <= cores ? dv : dv * n / cores) + 1;
    push(now + dt, E_CPU, hi, 0, 0, h->version);
}

static u32 job_number;
static void run_on_cpu(i32 f, double work) { /* work: ns of one core */
    Frame *g = &frames[f];
    InstState *in = &insts[g->inst];
    if (in->paused) {
        g->frozen = 1; g->work = work; g->next = -1;
        if (in->frozen_tail >= 0) frames[in->frozen_tail].next = f; else in->frozen_head = f;
        in->frozen_tail = f;
        return;
    }
    int hi = cf->insts[g->inst].host;
    HostState *h = &hosts[hi];
    advance(h, cf->hosts[hi].cores);
    h->n++;
    g->v_end = h->v + work;
    g->job = ++job_number;
    g->work = work;
    g->prev = -1; g->next = in->run;
    if (in->run >= 0) frames[in->run].prev = f;
    in->run = f;
    job_push(h, (Job){ g->v_end, f, g->job });
    schedule(hi);
}
static void leave_cpu(i32 f) { /* the host has been advanced */
    Frame *g = &frames[f];
    InstState *in = &insts[g->inst];
    HostState *h = &hosts[cf->insts[g->inst].host];
    h->n--;
    g->job = 0;
    if (g->prev >= 0) frames[g->prev].next = g->next; else in->run = g->next;
    if (g->next >= 0) frames[g->next].prev = g->prev;
}

static void step_done(i32 f);
static void cpu_event(int hi, u32 version) {
    HostState *h = &hosts[hi];
    if (h->version != version) return;
    advance(h, cf->hosts[hi].cores);
    i32 done[64]; int n = 0;
    while (h->size && n < 64) {
        Job j = h->heap[0];
        if (!job_valid(&j)) { job_pop(h); continue; }
        if (j.v > h->v + 0.5) break;
        job_pop(h);
        leave_cpu(j.frame);
        insts[frames[j.frame].inst].cpu += frames[j.frame].work;
        done[n++] = j.frame;
    }
    schedule(hi);
    for (int k = 0; k < n; k++) step_done(done[k]);
}

/* ---- the network --------------------------------------------------------------------------------------------------- */

static i64 delay(int from, int to, u64 *rng) {
    int a = from >= 0 ? cf->insts[from].host : -1, b = to >= 0 ? cf->insts[to].host : -1;
    double u = uniform(rng), loss = 0, d = 0;
    if (a == b) return ns(2e-5 - ln(1 - u) * 5e-6);
    if (a >= 0) { d += hosts[a].delay; loss += hosts[a].loss; }
    if (b >= 0) { d += hosts[b].delay; loss += hosts[b].loss; }
    if (a >= 0 && b >= 0) {
        int z = cf->hosts[a].zone * cf->n_zones + cf->hosts[b].zone;
        d += cf->zone_delay[z] + zone_extra[z];
    }
    d -= ln(1 - u) * cf->jitter;
    double again = cf->resend;
    while (uniform(rng) < loss) { d += again; again *= 2; }
    return ns(d);
}

/* ---- frames, calls, transactions ------------------------------------------------------------------------------------ */

static i32 new_frame(void) {
    if (!n_free_frames) { broken = 1; return 0; }
    i32 f = free_frames[--n_free_frames];
    u32 gen = frames[f].gen + 1;
    memset(&frames[f], 0, sizeof(Frame));
    frames[f].gen = gen; frames[f].used = 1;
    frames[f].txn = frames[f].next = frames[f].prev = frames[f].call = frames[f].key = -1;
    frames[f].trace = -1;
    return f;
}
static void free_frame(i32 f) { frames[f].used = 0; frames[f].gen++; free_frames[n_free_frames++] = f; }
static i32 new_call(void) {
    if (!n_free_calls) { broken = 2; return 0; }
    i32 c = free_calls[--n_free_calls];
    u32 gen = calls[c].gen + 1;
    memset(&calls[c], 0, sizeof(Call));
    calls[c].gen = gen; calls[c].used = 1;
    calls[c].prev = calls[c].next = calls[c].txn = calls[c].link = calls[c].key = -1;
    return c;
}
static void free_call(i32 c) { calls[c].used = 0; calls[c].gen++; free_calls[n_free_calls++] = c; }

static void run(i32 f);
static void go(i32 c);
static void finish(i32 f, int status);

static Pool *pool_of(i32 link, i32 inst) { return &pools[pool_first[link] + inst - cf->services[cf->links[link].caller].first_inst]; }

static void give_back(i32 link, i32 inst) { /* a connection is free again */
    Pool *p = pool_of(link, inst);
    p->in_use--;
    while (p->head >= 0 && p->in_use < p->size) {
        i32 c = p->head;
        p->head = calls[c].next;
        if (p->head >= 0) calls[p->head].prev = -1; else p->tail = -1;
        calls[c].waiting = 0;
        calls[c].gen++; /* it has not run out of patience */
        p->in_use++;
        calls[c].holds = 1;
        go(c);
    }
}

static void grant(i32 id) { /* the next one in the queue for a row */
    Lock *l = &locks[id];
    l->holder = -1;
    while (l->head >= 0) {
        i32 f = l->head;
        l->head = frames[f].next;
        if (l->head < 0) l->tail = -1;
        insts[frames[f].inst].waiting--;
        Txn *t = &txns[frames[f].txn];
        if (!t->used || t->gen != frames[f].txn_gen) { /* the caller has given up and rolled back */
            frames[f].txn = -1;
            frames[f].failed = 1;
            push(now, E_FRAME, f, 0, 0, frames[f].gen);
            continue;
        }
        l->holder = frames[f].txn;
        t->locks[t->n++] = id;
        frames[f].step++;
        frames[f].drawn = 0;
        push(now, E_FRAME, f, 0, 0, frames[f].gen);
        return;
    }
}

static i32 new_txn(i32 link, i32 inst) {
    if (!n_free_txns) { broken = 3; return 0; }
    i32 t = free_txns[--n_free_txns];
    txns[t].gen++; txns[t].used = 1; txns[t].n = 0; txns[t].link = link; txns[t].inst = inst;
    return t;
}
static void end_txn(i32 t) {
    Txn x = txns[t];
    txns[t].used = 0; txns[t].gen++;
    free_txns[n_free_txns++] = t;
    for (int k = 0; k < x.n; k++) grant(x.locks[k]);
    if (x.link >= 0) give_back(x.link, x.inst);
}

/* ---- telemetry ------------------------------------------------------------------------------------------------------ */

static void span(i64 trace, i64 id, i64 parent, i32 op, i32 inst, int kind, i64 a, i64 b, int status, int attempt) {
    i64 k = out->n_spans;
    if (now < cf->start) return;
    if (k >= out->max_spans) { broken = 4; return; }
    out->n_spans++;
    out->span_trace[k] = trace; out->span_id[k] = id; out->span_parent[k] = parent;
    out->span_op[k] = op; out->span_inst[k] = inst; out->span_kind[k] = kind;
    out->span_start[k] = a; out->span_end[k] = b; out->span_status[k] = status; out->span_attempt[k] = attempt;
}

/* ---- calls ----------------------------------------------------------------------------------------------------------- */

static int choose(i32 from, i32 service) { /* the instance that gets the request */
    const Service *s = &cf->services[service];
    i32 *t = &turn[from * cf->n_services + service];
    int k = (*t)++ % s->n_inst;
    if (*t >= 1 << 30) *t = 0;
    if (s->balance == 1) {
        int best = -1, least = 1 << 30;
        for (int j = 0; j < s->n_inst; j++) {
            int i = (k + j) % s->n_inst, o = open_calls[from * cf->n_insts + s->first_inst + i];
            if (o < least) { least = o; best = i; }
        }
        k = best;
    }
    return s->first_inst + k;
}

static void start_call(i32 f, i32 si, int phase, int first, i32 key) {
    const Step *st = &cf->steps[si];
    i32 c = new_call();
    Call *k = &calls[c];
    k->frame = f; k->step = si; k->phase = phase; k->key = key; k->first = first;
    k->seed = child(frames[f].seed, (u64)si * 4096 + first * 8 + phase);
    k->op = phase == P_GET ? st->cache_get : phase == P_SET ? st->cache_set : st->target;
    k->link = phase == P_GET || phase == P_SET ? st->cache_link : st->link;
    if (frames[f].txn >= 0 && txns[frames[f].txn].link == k->link && phase != P_BEGIN) k->txn = frames[f].txn;
    if (k->link >= 0 && k->txn < 0) {
        Pool *p = pool_of(k->link, frames[f].inst);
        if (p->in_use >= p->size) {
            k->waiting = 1;
            k->prev = p->tail; k->next = -1;
            if (p->tail >= 0) calls[p->tail].next = c; else p->head = c;
            p->tail = c;
            double patience = cf->links[k->link].patience;
            if (patience > 0) push(now + ns(patience), E_TIMEOUT, c, 0, 0, k->gen);
            return;
        }
        p->in_use++;
        k->holds = 1;
    }
    go(c);
}

static void again(i32 c) { /* another attempt: needs a connection again */
    Call *k = &calls[c];
    if (k->link >= 0 && k->txn < 0) {
        Pool *p = pool_of(k->link, frames[k->frame].inst);
        if (p->in_use >= p->size) {
            k->waiting = 1;
            k->prev = p->tail; k->next = -1;
            if (p->tail >= 0) calls[p->tail].next = c; else p->head = c;
            p->tail = c;
            double patience = cf->links[k->link].patience;
            if (patience > 0) push(now + ns(patience), E_TIMEOUT, c, 0, 0, k->gen);
            return;
        }
        p->in_use++;
        k->holds = 1;
    }
    go(c);
}

static void resume(i32 f);
static void go(i32 c) { /* the call has a connection */
    Call *k = &calls[c];
    i32 f = k->frame;
    const Step *st = &cf->steps[k->step];
    if (k->phase == P_BEGIN) { /* the connection stays with the transaction */
        i32 t = new_txn(k->link, frames[f].inst);
        frames[f].txn = t; frames[f].txn_gen = txns[t].gen; frames[f].owns_txn = 1;
        free_call(c);
        frames[f].step++;
        frames[f].left = 0;
        resume(f);
        return;
    }
    i32 from = frames[f].inst;
    k->t_sent = now;
    k->inst = choose(from, cf->ops[k->op].service);
    open_calls[from * cf->n_insts + k->inst]++;
    if (frames[f].trace >= 0) k->span = ++span_count;
    i32 g = new_frame();
    Frame *q = &frames[g];
    k = &calls[c];
    q->op = k->op; q->inst = k->inst; q->call = c; q->call_gen = k->gen; q->key = k->key;
    q->seed = child(k->seed, 1000 + k->attempt); q->rng = child(q->seed, 7);
    q->endpoint = frames[f].endpoint;
    if (frames[f].trace >= 0) { q->trace = frames[f].trace; q->span = ++span_count; q->parent = k->span; }
    if (k->txn >= 0) { q->txn = k->txn; q->txn_gen = txns[k->txn].gen; }
    push(now + delay(from, k->inst, &q->rng), E_ARRIVE, g, 0, 0, q->gen);
    if (st->timeout > 0 && k->phase != P_COMMIT) push(now + ns(st->timeout), E_TIMEOUT, c, 0, 0, k->gen);
}

static void answered(i32 c, int ok, int hit) { /* the call is over, for better or worse */
    Call k = calls[c];
    i32 f = k.frame;
    const Step *st = &cf->steps[k.step];
    free_call(c);
    if (k.phase == P_GET && !(ok && hit)) { start_call(f, k.step, P_FILL, k.first, k.key); return; }
    if (k.phase == P_FILL && ok) { start_call(f, k.step, P_SET, k.first, k.key); return; }
    if (k.phase == P_SET) ok = 1;
    if (k.phase == P_COMMIT) {
        i32 t = frames[f].txn;
        frames[f].txn = -1; frames[f].owns_txn = 0;
        end_txn(t);
    }
    if (!ok && !st->optional) frames[f].failed = 1;
    if (st->group) { if (--frames[f].pending) return; }
    else if (--frames[f].left == 0) frames[f].step++;
    resume(f);
}

static void close_attempt(i32 c, int status) {
    Call *k = &calls[c];
    Frame *f = &frames[k->frame];
    InstState *in = &insts[f->inst];
    int l = k->link >= 0 ? link_local[k->link] : -1;
    if (l >= 0) {
        if (status == OK) in->link_ok[l]++; else if (status == GAVE_UP) in->link_late[l]++; else in->link_bad[l]++;
        in->link_secs[l] += (double)(now - k->t_sent);
    }
    if (f->trace >= 0) span(f->trace, k->span, f->span, k->op, f->inst, 1, k->t_sent, now, status, k->attempt);
    open_calls[f->inst * cf->n_insts + k->inst]--;
    k->gen++;
    if (k->holds) { k->holds = 0; give_back(k->link, f->inst); }
}

static void failed_attempt(i32 c) {
    Call *k = &calls[c];
    const Step *st = &cf->steps[k->step];
    if ((k->phase == P_CALL || k->phase == P_FILL) && k->attempt < st->retries) {
        u64 r = child(k->seed, 2000 + k->attempt);
        double wait = st->backoff * (0.5 + uniform(&r));
        for (int j = 0; j < k->attempt; j++) wait *= 2;
        k->attempt++;
        push(now + ns(wait), E_AGAIN, c, 0, 0, k->gen);
    } else answered(c, 0, 0);
}

static void reply_event(i32 c, u32 gen, int status, int hit) {
    if (!calls[c].used || calls[c].gen != gen) return;
    close_attempt(c, status);
    if (status == OK) answered(c, 1, hit); else failed_attempt(c);
}

static void timeout_event(i32 c, u32 gen) {
    Call *k = &calls[c];
    if (!k->used || k->gen != gen) return;
    if (k->waiting) { /* no connection became free */
        Pool *p = pool_of(k->link, frames[k->frame].inst);
        if (k->prev >= 0) calls[k->prev].next = k->next; else p->head = k->next;
        if (k->next >= 0) calls[k->next].prev = k->prev; else p->tail = k->prev;
        k->waiting = 0;
        k->gen++;
        if (k->phase == P_BEGIN) {
            i32 f = k->frame;
            free_call(c);
            frames[f].failed = 1;
            resume(f);
            return;
        }
        answered(c, 0, 0);
        return;
    }
    close_attempt(c, GAVE_UP);
    failed_attempt(c);
}

/* ---- instances --------------------------------------------------------------------------------------------------------- */

static void begin(i32 f) {
    Frame *g = &frames[f];
    double e = op_error[place(g->op, g->inst)] + insts[g->inst].own_error;
    u64 r = child(g->seed, 13);
    g->t_begin = now;
    if (e > 0 && uniform(&r) < e) finish(f, OWN_ERROR); else run(f);
}

static void collect_garbage(i32 i) {
    InstState *in = &insts[i];
    const Service *s = &cf->services[cf->insts[i].service];
    int hi = cf->insts[i].host;
    HostState *h = &hosts[hi];
    advance(h, cf->hosts[hi].cores);
    in->paused = 1;
    while (in->run >= 0) {
        i32 f = in->run;
        double left = frames[f].v_end - h->v;
        if (left < 0) left = 0;
        in->cpu += frames[f].work - left;
        leave_cpu(f);
        frames[f].frozen = 1; frames[f].work = left; frames[f].next = -1;
        if (in->frozen_tail >= 0) frames[in->frozen_tail].next = f; else in->frozen_head = f;
        in->frozen_tail = f;
    }
    h->background += s->gc_threads;
    schedule(hi);
    push(now + ns(s->gc_base + s->gc_per * in->live), E_GC, i, 0, 0, 0);
}
static void garbage_collected(i32 i) {
    InstState *in = &insts[i];
    const Service *s = &cf->services[cf->insts[i].service];
    int hi = cf->insts[i].host;
    HostState *h = &hosts[hi];
    advance(h, cf->hosts[hi].cores);
    h->background -= s->gc_threads;
    schedule(hi);
    double t = (s->gc_base + s->gc_per * in->live) * 1e9;
    in->gc += t;
    in->cpu += t * s->gc_threads;
    in->paused = 0;
    in->alloc = 0;
    i32 f = in->frozen_head;
    in->frozen_head = in->frozen_tail = -1;
    while (f >= 0) {
        i32 next = frames[f].next;
        frames[f].frozen = 0;
        if (frames[f].work >= 0) run_on_cpu(f, frames[f].work); else push(now, E_FRAME, f, 0, 0, frames[f].gen);
        f = next;
    }
}

static void next_request(i32 i) {
    InstState *in = &insts[i];
    while (in->head >= 0 && in->busy < in->workers) {
        i32 f = in->head;
        in->head = frames[f].next;
        if (in->head < 0) in->tail = -1;
        in->queued--;
        in->busy++;
        push(now, E_FRAME, f, 1, 0, frames[f].gen);
    }
}

static void answer(i32 f, int status) { /* the reply goes out, the frame is gone */
    Frame *g = &frames[f];
    if (g->call < 0) {
        i64 k = out->n_roots, latency = now - g->t_arrive;
        if (k >= out->max_roots) { broken = 5; return; }
        out->n_roots++;
        out->root_endpoint[k] = g->endpoint; out->root_status[k] = status;
        out->root_time[k] = g->t_arrive; out->root_latency[k] = latency;
        if (status == OK && (double)latency > cf->endpoints[g->endpoint].objective * 1e9) insts[g->inst].slow[op_local[g->op]]++;
    } else if (calls[g->call].used && calls[g->call].gen == g->call_gen) {
        u64 r = child(g->seed, 11);
        push(now + delay(g->inst, frames[calls[g->call].frame].inst, &r), E_REPLY, g->call, status, g->hit, g->call_gen);
    }
    free_frame(f);
}

static void finish(i32 f, int status) {
    Frame *g = &frames[f];
    i32 i = g->inst;
    InstState *in = &insts[i];
    const Service *s = &cf->services[cf->insts[i].service];
    if (g->txn >= 0 && g->owns_txn) { i32 t = g->txn; g->txn = -1; end_txn(t); }
    int o = op_local[g->op];
    if (status == OK) in->ok[o]++; else in->bad[o]++;
    in->secs[o] += (double)(now - g->t_begin);
    if (g->trace >= 0 && s->kind == APP) span(g->trace, g->span, g->parent, g->op, i, 0, g->t_begin, now, status, 0);
    answer(f, status);
    in->busy--;
    next_request(i);
    if (s->heap > 0) {
        in->alloc += s->alloc;
        in->live += in->leak;
        if (in->live > 0.97 * s->heap) in->live = 0.97 * s->heap;
        if (!in->paused && in->alloc + in->live > s->heap) collect_garbage(i);
    }
}

static void arrive(i32 f) {
    Frame *g = &frames[f];
    InstState *in = &insts[g->inst];
    g->t_arrive = now;
    if (in->busy < in->workers) { in->busy++; begin(f); return; }
    if (in->queued >= cf->services[cf->insts[g->inst].service].queue_limit) { in->rejected++; answer(f, REJECTED); return; }
    g->next = -1;
    if (in->tail >= 0) frames[in->tail].next = f; else in->head = f;
    in->tail = f;
    in->queued++;
}

/* ---- databases and caches ------------------------------------------------------------------------------------------------ */

static void start_read(i32 f) {
    Frame *g = &frames[f];
    i32 s = cf->insts[g->inst].service;
    insts[g->inst].disk_busy++;
    push(now + ns(erlang(&g->rng, cf->services[s].disk_read * disk_factor[s], 2)), E_DISK, f, 0, 0, g->gen);
}
static void read_disk(i32 f) {
    Frame *g = &frames[f];
    InstState *in = &insts[g->inst];
    g->t_read = now;
    if (in->disk_busy < cf->services[cf->insts[g->inst].service].channels) { start_read(f); return; }
    g->next = -1;
    if (in->disk_tail >= 0) frames[in->disk_tail].next = f; else in->disk_head = f;
    in->disk_tail = f;
}
static void disk_event(i32 f) {
    InstState *in = &insts[frames[f].inst];
    in->reads++;
    in->read_time += (double)(now - frames[f].t_read);
    in->disk_busy--;
    if (in->disk_head >= 0) {
        i32 w = in->disk_head;
        in->disk_head = frames[w].next;
        if (in->disk_head < 0) in->disk_tail = -1;
        start_read(w);
    }
    if (--frames[f].left > 0) read_disk(f);
    else { frames[f].step++; run(f); }
}

static int space_of(i32 k) {
    int q = 0;
    while (k >= cf->spaces[q].first_key + cf->spaces[q].n_keys) q++;
    return q;
}
static void unlink_key(StoreState *s, i32 k) {
    if (key_prev[k] >= 0) key_next[key_prev[k]] = key_next[k]; else s->head = key_next[k];
    if (key_next[k] >= 0) key_prev[key_next[k]] = key_prev[k]; else s->tail = key_prev[k];
    key_in[k] = 0;
    s->count--;
}
static void to_front(StoreState *s, i32 k) {
    key_prev[k] = -1; key_next[k] = s->head;
    if (s->head >= 0) key_prev[s->head] = k; else s->tail = k;
    s->head = k;
    key_in[k] = 1;
    s->count++;
}
static int look_up(i32 store, i32 k) {
    StoreState *s = &stores[store];
    if (!key_in[k]) return 0;
    unlink_key(s, k);
    if (key_until[k] <= now) return 0;
    to_front(s, k);
    return 1;
}
static i64 insert(i32 store, i32 k, double ttl) {
    StoreState *s = &stores[store];
    i64 evicted = 0;
    if (key_in[k]) unlink_key(s, k);
    while (s->count >= s->capacity && s->tail >= 0) { unlink_key(s, s->tail); evicted++; }
    key_until[k] = ttl > 0 ? now + ns(ttl) : (i64)1 << 62;
    to_front(s, k);
    return evicted;
}

/* ---- the steps of a request ------------------------------------------------------------------------------------------------ */

static void resume(i32 f) { /* something the request waited for has come */
    Frame *g = &frames[f];
    InstState *in = &insts[g->inst];
    if (in->paused) {
        g->frozen = 1; g->work = -1; g->next = -1;
        if (in->frozen_tail >= 0) frames[in->frozen_tail].next = f; else in->frozen_head = f;
        in->frozen_tail = f;
        return;
    }
    if (g->failed && g->pending == 0) { finish(f, DOWNSTREAM); return; }
    if (g->left > 0) {
        const Step *st = &cf->steps[cf->ops[g->op].first_step + g->step];
        i32 si = cf->ops[g->op].first_step + g->step;
        i32 key = -1;
        if (st->type == S_CACHED) {
            const Space *sp = &cf->spaces[st->space];
            u64 r = child(g->seed, 500000 + (u64)si * 4096 + g->left);
            i32 k = (i32)(uniform(&r) * sp->n_keys);
            key = sp->first_key + (uniform(&r) < cf->zipf_prob[sp->first_key + k] ? k : cf->zipf_alias[sp->first_key + k]);
        }
        start_call(f, si, st->type == S_CACHED ? P_GET : P_CALL, g->left, key);
        return;
    }
    run(f);
}

static void step_done(i32 f) { frames[f].step++; run(f); }

static void run(i32 f) {
    Frame *g = &frames[f];
    const Op *op = &cf->ops[g->op];
    i32 sv = cf->insts[g->inst].service;
    for (;;) {
        if (g->failed && g->pending == 0) { finish(f, DOWNSTREAM); return; }
        if (g->step >= op->n_steps) { finish(f, OK); return; }
        i32 si = op->first_step + g->step;
        const Step *st = &cf->steps[si];
        switch (st->type) {
        case S_CPU: {
            double w = erlang(&g->rng, st->mean, st->shape) * 1e9 * op_cpu[place(g->op, g->inst)] * insts[g->inst].cpu_factor;
            if (cf->services[sv].kind == CACHE && g->key >= 0) { /* one thread: what it does happens at once */
                InstState *in = &insts[g->inst];
                i32 store = store_of[sv];
                if (st->hot > 0) in->evicted += insert(store, g->key, space_ttl[space_of(g->key)]);
                else { in->gets++; g->hit = look_up(store, g->key); in->hits += g->hit; }
            }
            run_on_cpu(f, w);
            return;
        }
        case S_WAIT: {
            double w = (st->base + erlang(&g->rng, st->mean, st->shape)) * external_factor[g->op];
            g->step++;
            push(now + ns(w), E_FRAME, f, 0, 0, g->gen);
            return;
        }
        case S_DISK:
            g->left = whole(&g->rng, st->count);
            if (g->left == 0) { g->step++; break; }
            read_disk(f);
            return;
        case S_LOCK: {
            if (!g->drawn) {
                double u = uniform(&g->rng), w = uniform(&g->rng);
                g->key = u < st->hot ? lock_first[st->table] + (i32)(w * cf->tables[st->table].hot_rows) : -1;
                g->drawn = 1;
            }
            InstState *in = &insts[g->inst];
            if (table_blocked[st->table]) {
                g->next = -1;
                if (table_tail[st->table] >= 0) frames[table_tail[st->table]].next = f; else table_head[st->table] = f;
                table_tail[st->table] = f;
                in->waiting++;
                return;
            }
            if (g->key >= 0) {
                if (g->txn >= 0 && (!txns[g->txn].used || txns[g->txn].gen != g->txn_gen)) { g->txn = -1; finish(f, OWN_ERROR); return; }
                if (g->txn < 0) { g->txn = new_txn(-1, -1); g->txn_gen = txns[g->txn].gen; g->owns_txn = 1; }
                Lock *l = &locks[g->key];
                if (l->holder >= 0 && l->holder != g->txn) {
                    g->next = -1;
                    if (l->tail >= 0) frames[l->tail].next = f; else l->head = f;
                    l->tail = f;
                    in->waiting++;
                    return;
                }
                if (l->holder < 0 && txns[g->txn].n < 4) { l->holder = g->txn; txns[g->txn].locks[txns[g->txn].n++] = g->key; }
            }
            g->drawn = 0;
            g->step++;
            break;
        }
        case S_BEGIN:
            if (uniform(&g->rng) >= st->prob) { g->step++; break; }
            g->left = 0;
            start_call(f, si, P_BEGIN, 0, -1);
            return;
        case S_COMMIT:
            if (g->txn < 0) { g->step++; break; }
            g->left = 1;
            start_call(f, si, P_COMMIT, 0, -1);
            return;
        default: { /* calls */
            if (!st->group) {
                int go_on = uniform(&g->rng) < st->prob, n = whole(&g->rng, step_count[place(si, g->inst)]);
                if (!go_on || n == 0) { g->step++; break; }
                g->left = n;
                resume(f);
                return;
            }
            int first = g->step, last = first, n = 0, group = st->group;
            i32 todo[32];
            while (last < op->n_steps && cf->steps[op->first_step + last].group == group) {
                const Step *q = &cf->steps[op->first_step + last];
                int go_on = uniform(&g->rng) < q->prob, m = whole(&g->rng, step_count[place(op->first_step + last, g->inst)]);
                for (int k = 0; go_on && k < m && n < 32; k++) todo[n++] = op->first_step + last;
                last++;
            }
            g->step = last;
            g->left = 0;
            if (n == 0) break;
            g->pending = n;
            for (int k = 0; k < n; k++) {
                const Step *q = &cf->steps[todo[k]];
                i32 key = -1;
                if (q->type == S_CACHED) {
                    const Space *sp = &cf->spaces[q->space];
                    u64 r = child(frames[f].seed, 700000 + (u64)todo[k] * 4096 + k);
                    i32 j = (i32)(uniform(&r) * sp->n_keys);
                    key = sp->first_key + (uniform(&r) < cf->zipf_prob[sp->first_key + j] ? j : cf->zipf_alias[sp->first_key + j]);
                }
                start_call(f, todo[k], q->type == S_CACHED ? P_GET : P_CALL, k, key);
            }
            return;
        }
        }
    }
}

/* ---- users, changes, scrapes ------------------------------------------------------------------------------------------------- */

static double load_at(int e, i64 t) {
    double x = (double)t / 6e10;
    int k = (int)x;
    const double *l = cf->load + (i64)e * cf->n_load;
    if (k >= cf->n_load - 1) return l[cf->n_load - 1];
    return l[k] + (l[k + 1] - l[k]) * (x - k);
}

static void user(int e, int more) {
    const Endpoint *ep = &cf->endpoints[e];
    u64 *rng = more ? &extra_rng[e] : &user_rng[e];
    if (more && extra[e] <= 0) return;
    if (uniform(rng) * load_max[e] < load_at(e, now)) {
        u64 k = more ? extra_count[e]++ : user_count[e]++;
        i32 f = new_frame();
        Frame *g = &frames[f];
        i32 s = cf->ops[ep->op].service;
        g->op = ep->op; g->endpoint = e;
        g->seed = child(child(cf->seed, 100 + 2 * e + more), k);
        g->rng = child(g->seed, 7);
        g->inst = cf->services[s].first_inst + (i32)(child(g->seed, 5) % (u64)cf->services[s].n_inst);
        u64 r = child(g->seed, 99);
        if (uniform(&r) < cf->trace_share) { g->trace = ++trace_count; g->span = ++span_count; g->parent = 0; }
        arrive(f);
    }
    double rate = ep->rate * load_max[e] * (more ? extra[e] : 1);
    push(now + ns(-ln(1 - uniform(rng)) / rate), E_USER, e, more, 0, 0);
}

static void apply(const Change *c) {
    i32 k = c->index;
    double v = c->value;
    switch (c->type) {
    case C_BACKGROUND: advance(&hosts[k], cf->hosts[k].cores); hosts[k].background += (int)v; schedule(k); break;
    case C_INST_CPU: insts[k].cpu_factor = v; break;
    case C_OP_CPU: op_cpu[k] = v; break;
    case C_COUNT: step_count[k] = v; break;
    case C_WORKERS: insts[k].workers = (int)v; next_request(k); break;
    case C_CONNECTIONS: {
        int s = cf->links[k].caller;
        for (int j = 0; j < cf->services[s].n_inst; j++) {
            Pool *p = &pools[pool_first[k] + j];
            p->size = (int)v;
            p->in_use++;
            give_back(k, cf->services[s].first_inst + j);
        }
        break;
    }
    case C_CAPACITY: {
        StoreState *s = &stores[k];
        s->capacity = (int)v;
        while (s->count > s->capacity) unlink_key(s, s->tail);
        break;
    }
    case C_TTL: space_ttl[k] = v; break;
    case C_FLUSH: while (stores[k].tail >= 0) unlink_key(&stores[k], stores[k].tail); break;
    case C_DISK: disk_factor[k] = v; break;
    case C_BLOCK:
        table_blocked[k] = v > 0;
        if (v <= 0) {
            i32 f = table_head[k];
            table_head[k] = table_tail[k] = -1;
            while (f >= 0) {
                i32 next = frames[f].next;
                insts[frames[f].inst].waiting--;
                push(now, E_FRAME, f, 0, 0, frames[f].gen);
                f = next;
            }
        }
        break;
    case C_LEAK: insts[k].leak = v; break;
    case C_DELAY: hosts[k].delay = v; break;
    case C_LOSS: hosts[k].loss = v; break;
    case C_ZONE_DELAY: zone_extra[k] = v; break;
    case C_EXTERNAL: external_factor[k] = v; break;
    case C_TRAFFIC: { double old = extra[k]; extra[k] = v; if (old <= 0 && v > 0) push(now, E_USER, k, 1, 0, 0); break; }
    case C_ERRORS: op_error[k] = v; break;
    case C_INST_ERRORS: insts[k].own_error = v; break;
    }
}

static void scrape(i32 t, i32 round) {
    i64 n = out->sample_count[t];
    if (n < out->max_scrapes) {
        double *x = out->samples + out->sample_first[t] + n * out->sample_width[t];
        out->sample_time[(i64)t * out->max_scrapes + n] = now;
        if (t < cf->n_hosts) {
            advance(&hosts[t], cf->hosts[t].cores);
            x[0] = hosts[t].busy;
            x[1] = hosts[t].n + hosts[t].background;
            schedule(t);
        } else {
            i32 i = t - cf->n_hosts, s = cf->insts[i].service;
            InstState *in = &insts[i];
            int k = 0;
            x[k++] = in->cpu; x[k++] = in->busy; x[k++] = in->rejected; x[k++] = in->gc; x[k++] = in->live;
            x[k++] = in->reads; x[k++] = in->read_time; x[k++] = in->waiting; x[k++] = in->gets; x[k++] = in->hits; x[k++] = in->evicted;
            x[k++] = cf->services[s].kind == CACHE ? stores[store_of[s]].count : 0;
            for (int o = 0; o < cf->n_ops; o++) if (cf->ops[o].service == s) {
                int j = op_local[o];
                x[k++] = in->ok[j]; x[k++] = in->bad[j]; x[k++] = in->slow[j]; x[k++] = in->secs[j];
            }
            for (int l = 0; l < cf->n_links; l++) if (cf->links[l].caller == s) {
                int j = link_local[l];
                x[k++] = in->link_ok[j]; x[k++] = in->link_bad[j]; x[k++] = in->link_late[j]; x[k++] = in->link_secs[j];
                x[k++] = pool_of(l, i)->in_use;
            }
        }
        out->sample_count[t]++;
    }
    u64 r = child(child(cf->seed, 31), (u64)t * 100000 + round);
    i64 base = cf->start + (i64)(child(child(cf->seed, 32), t) % (u64)cf->scrape) + (i64)(round + 1) * cf->scrape;
    push(base + (i64)(uniform(&r) * 4e7), E_SCRAPE, t, round + 1, 0, 0);
}

/* What a cache holds after hours of the usual traffic, which is played in advance. */
static void fill(int store) {
    double total = 0, past = 1800;
    for (int q = 0; q < cf->n_spaces; q++) if (cf->spaces[q].cache == store) {
        total += cf->spaces[q].rate;
        if (4 * cf->spaces[q].ttl > past) past = 4 * cf->spaces[q].ttl; /* long enough to forget that it began empty */
    }
    if (total <= 0) return;
    if (past * total > 4e6) past = 4e6 / total;
    u64 r = child(child(cf->seed, 43), store);
    i64 start = -ns(past);
    now = start;
    while (now < 0) {
        double u = uniform(&r) * total;
        int q = -1, last = -1;
        for (int k = 0; k < cf->n_spaces && q < 0; k++) if (cf->spaces[k].cache == store) {
            last = k;
            if (u < cf->spaces[k].rate) q = k; else u -= cf->spaces[k].rate;
        }
        const Space *sp = &cf->spaces[q < 0 ? last : q];
        i32 j = (i32)(uniform(&r) * sp->n_keys);
        i32 key = sp->first_key + (uniform(&r) < cf->zipf_prob[sp->first_key + j] ? j : cf->zipf_alias[sp->first_key + j]);
        if (!look_up(store, key)) insert(store, key, sp->ttl);
        now += ns(-ln(1 - uniform(&r)) / total);
    }
    now = 0;
}

/* ---- the run --------------------------------------------------------------------------------------------------------------------- */

#define NEW(p, n) p = calloc((size_t)(n) + 1, sizeof(*(p)))

int simulate(const Config *config, Output *output) {
    cf = config; out = output;
    now = 0; seq = 0; broken = 0; span_count = trace_count = 0; job_number = 0;
    heap_n = 0; heap_room = 1 << 16; heap = malloc(heap_room * sizeof(Event));
    NEW(frames, MAX_FRAMES); NEW(calls, MAX_CALLS); NEW(txns, MAX_TXNS);
    NEW(free_frames, MAX_FRAMES); NEW(free_calls, MAX_CALLS); NEW(free_txns, MAX_TXNS);
    n_free_frames = MAX_FRAMES; n_free_calls = MAX_CALLS; n_free_txns = MAX_TXNS;
    for (i32 k = 0; k < MAX_FRAMES; k++) free_frames[k] = MAX_FRAMES - 1 - k;
    for (i32 k = 0; k < MAX_CALLS; k++) free_calls[k] = MAX_CALLS - 1 - k;
    for (i32 k = 0; k < MAX_TXNS; k++) free_txns[k] = MAX_TXNS - 1 - k;
    NEW(hosts, cf->n_hosts); NEW(insts, cf->n_insts); NEW(pool_first, cf->n_links);
    int n_pools = 0;
    for (int l = 0; l < cf->n_links; l++) { pool_first[l] = n_pools; n_pools += cf->services[cf->links[l].caller].n_inst; }
    NEW(pools, n_pools);
    for (int l = 0; l < cf->n_links; l++)
        for (int j = 0; j < cf->services[cf->links[l].caller].n_inst; j++) pools[pool_first[l] + j] = (Pool){ cf->links[l].size, 0, -1, -1 };
    NEW(lock_first, cf->n_tables); NEW(table_blocked, cf->n_tables); NEW(table_head, cf->n_tables); NEW(table_tail, cf->n_tables);
    int n_locks = 0;
    for (int t = 0; t < cf->n_tables; t++) { lock_first[t] = n_locks; n_locks += cf->tables[t].hot_rows; table_head[t] = table_tail[t] = -1; }
    NEW(locks, n_locks);
    for (int k = 0; k < n_locks; k++) locks[k] = (Lock){ -1, -1, -1 };
    NEW(stores, cf->n_stores); NEW(store_of, cf->n_services);
    for (int k = 0; k < cf->n_stores; k++) { stores[k] = (StoreState){ -1, -1, 0, cf->stores[k].capacity }; store_of[cf->stores[k].service] = k; }
    int n_keys = 0;
    for (int k = 0; k < cf->n_spaces; k++) n_keys += cf->spaces[k].n_keys;
    NEW(key_prev, n_keys); NEW(key_next, n_keys); NEW(key_in, n_keys); NEW(key_until, n_keys);
    NEW(op_cpu, cf->n_ops * SPREAD); NEW(op_error, cf->n_ops * SPREAD); NEW(external_factor, cf->n_ops); NEW(op_local, cf->n_ops);
    NEW(step_count, cf->n_steps * SPREAD); NEW(space_ttl, cf->n_spaces); NEW(disk_factor, cf->n_services);
    NEW(zone_extra, cf->n_zones * cf->n_zones); NEW(link_local, cf->n_links);
    NEW(turn, cf->n_insts * cf->n_services); NEW(open_calls, (i64)cf->n_insts * cf->n_insts);
    NEW(extra, cf->n_endpoints); NEW(user_count, cf->n_endpoints); NEW(extra_count, cf->n_endpoints);
    NEW(user_rng, cf->n_endpoints); NEW(extra_rng, cf->n_endpoints); NEW(load_max, cf->n_endpoints);
    i32 *n_local, *n_llocal;
    NEW(n_local, cf->n_services); NEW(n_llocal, cf->n_services);
    for (int o = 0; o < cf->n_ops; o++) {
        external_factor[o] = 1;
        for (int j = 0; j < SPREAD; j++) { op_cpu[o * SPREAD + j] = 1; op_error[o * SPREAD + j] = cf->ops[o].own_error; }
        op_local[o] = n_local[cf->ops[o].service]++;
    }
    for (int k = 0; k < cf->n_steps * SPREAD; k++) step_count[k] = cf->steps[k / SPREAD].count;
    for (int k = 0; k < cf->n_spaces; k++) space_ttl[k] = cf->spaces[k].ttl;
    for (int s = 0; s < cf->n_services; s++) disk_factor[s] = 1;
    for (int l = 0; l < cf->n_links; l++) link_local[l] = n_llocal[cf->links[l].caller]++;
    for (int i = 0; i < cf->n_insts; i++) {
        InstState *in = &insts[i];
        i32 s = cf->insts[i].service;
        in->workers = cf->insts[i].workers;
        in->head = in->tail = in->run = in->frozen_head = in->frozen_tail = in->disk_head = in->disk_tail = -1;
        in->cpu_factor = 1;
        in->live = cf->services[s].live;
        in->alloc = (double)(child(child(cf->seed, 41), i) % 1000) / 1000 * (cf->services[s].heap - in->live);
        NEW(in->ok, n_local[s]); NEW(in->bad, n_local[s]); NEW(in->slow, n_local[s]); NEW(in->secs, n_local[s]);
        NEW(in->link_ok, n_llocal[s]); NEW(in->link_bad, n_llocal[s]); NEW(in->link_late, n_llocal[s]); NEW(in->link_secs, n_llocal[s]);
        for (int t = 0; t < cf->n_services; t++) turn[i * cf->n_services + t] = (i32)(child(child(cf->seed, 42), i * 1000 + t) % 1000);
    }
    for (int k = 0; k < cf->n_stores; k++) fill(k);
    for (int e = 0; e < cf->n_endpoints; e++) {
        for (int m = 0; m < cf->n_load; m++) if (cf->load[e * cf->n_load + m] > load_max[e]) load_max[e] = cf->load[e * cf->n_load + m];
        user_rng[e] = child(cf->seed, 11 + 2 * e); extra_rng[e] = child(cf->seed, 5000 + e);
        push(ns(-ln(1 - uniform(&user_rng[e])) / (cf->endpoints[e].rate * load_max[e])), E_USER, e, 0, 0, 0);
    }
    for (int k = 0; k < cf->n_changes; k++) push(cf->changes[k].time, E_CHANGE, k, 0, 0, 0);
    for (int t = 0; t < cf->n_hosts + cf->n_insts; t++)
        push(cf->start + (i64)(child(child(cf->seed, 32), t) % (u64)cf->scrape), E_SCRAPE, t, 0, 0, 0);

    i64 events = 0;
    while (heap_n && !broken) {
        Event e = pop();
        if (e.t > cf->end) break;
        now = e.t;
        events++;
        switch (e.type) {
        case E_USER: user(e.a, e.b); break;
        case E_CPU: cpu_event(e.a, e.gen); break;
        case E_ARRIVE: arrive(e.a); break;
        case E_REPLY: reply_event(e.a, e.gen, e.b, e.c); break;
        case E_TIMEOUT: timeout_event(e.a, e.gen); break;
        case E_AGAIN: if (calls[e.a].used && calls[e.a].gen == e.gen) again(e.a); break;
        case E_FRAME:
            if (!frames[e.a].used || frames[e.a].gen != e.gen) break;
            if (e.b) begin(e.a); else resume(e.a);
            break;
        case E_DISK: disk_event(e.a); break;
        case E_GC: garbage_collected(e.a); break;
        case E_CHANGE: apply(&cf->changes[e.a]); break;
        case E_SCRAPE: scrape(e.a, e.b); break;
        }
    }
    out->n_events = events;

    for (int h = 0; h < cf->n_hosts; h++) free(hosts[h].heap);
    for (int i = 0; i < cf->n_insts; i++) {
        InstState *in = &insts[i];
        free(in->ok); free(in->bad); free(in->slow); free(in->secs); free(in->link_ok); free(in->link_bad); free(in->link_late); free(in->link_secs);
    }
    free(heap); free(frames); free(calls); free(txns); free(free_frames); free(free_calls); free(free_txns);
    free(hosts); free(insts); free(pool_first); free(pools); free(lock_first); free(table_blocked); free(table_head); free(table_tail);
    free(locks); free(stores); free(store_of); free(key_prev); free(key_next); free(key_in); free(key_until);
    free(op_cpu); free(op_error); free(external_factor); free(op_local); free(step_count); free(space_ttl); free(disk_factor);
    free(zone_extra); free(link_local); free(turn); free(open_calls); free(extra); free(user_count); free(extra_count);
    free(user_rng); free(extra_rng); free(load_max); free(n_local); free(n_llocal);
    return broken;
}
