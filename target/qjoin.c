/* qjoin.c - read a QNX 8.0 kernel trace (.kev, recorded by `tracelogger -w`, wide mode) and write, as JSON Lines:
 *   ipc     one record per received message: client pid/tid -> the exact server pid/tid that received it,
 *           ClockCycles at receive and at reply, the message priority, and the server thread's priority at
 *           receive and its min/max during the service (priority inheritance shows here)
 *   oncpu   at every qps round event: which thread was running on each CPU at that instant
 *   summary counters, dropped-buffer events, parse errors
 *
 * The server thread is the thread that was RUNNING on the CPU where the MsgReceive kernel call exited.
 * usage: qjoin [-p PID[,PID...]] [-S] [-o out.jsonl] FILE.kev   (-p: only messages received by these server pids;
 *        -S: with -p, also every state change of their threads, for the per-request time breakdown)
 *
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <stdint.h>
#include <inttypes.h>
#include <unistd.h>
#include <sys/neutrino.h>
#include <sys/states.h>
#include <sys/trace.h>
#include <sys/traceparser.h>
#include <sys/kercalls.h>

#define MAXCPU 64
#define QPS_TRACE_EVENT (_NTO_TRACE_USERFIRST + 7)
#define HSIZE 8192   /* open messages, keyed by server (pid, tid); power of two */

static FILE *out;
static struct { int pid, tid, prio; } cur[MAXCPU], prev[MAXCPU];   /* running now / running before it, per CPU */
static int ncpu_seen;
static uint64_t msb; static unsigned last_lsb; static int have_msb;
static int filt[64], nfilt, want_states;
static long n_rp_other_thread;
static uint64_t max_svc; static int max_svc_spid, max_svc_stid, max_svc_cpid, max_svc_ctid;   /* slowest request (qperf watch) */
static long n_th, n_rx, n_rx_pulse, n_rx_nocur, n_rp, n_rp_unmatched, n_rx_overwrite, n_drop, n_usr, n_clk_bad;

typedef struct {
    int used, spid, stid;
    int rcvid, cpid, ctid, msgprio, prio_rcv, pmin, pmax, nev;
    uint64_t t_rcv;
} openmsg_t;
static openmsg_t H[HSIZE];

/* last known priority of each thread (from thread events), for "priority at receive" */
typedef struct { int used, pid, tid, prio, state; uint64_t cyc_on; } lastprio_t;   /* per thread: last prio/state, cycles on CPU */
static uint64_t cur_since[MAXCPU], t_first, t_last;
static lastprio_t LP[HSIZE];

static unsigned hkey(int pid, int tid) { uint32_t k = (uint32_t)pid * 2654435761u ^ (uint32_t)tid * 40503u; return k & (HSIZE - 1); }
static int Hidx[HSIZE], nH;   /* the slots of H handed out so far, in order: scans visit only these */
static long n_om_full;        /* receives that found the open-message table full */
static openmsg_t *om_find(int pid, int tid, int create) {
    unsigned h = hkey(pid, tid);
    for (int i = 0; i < HSIZE; i++, h = (h + 1) & (HSIZE - 1)) {
        /* one slot per server thread, kept for the whole trace; `used` marks an open message */
        if (H[h].spid == pid && H[h].stid == tid) return &H[h];
        if (H[h].spid == 0) { if (!create) return NULL; H[h].spid = pid; H[h].stid = tid; Hidx[nH++] = (int)h; return &H[h]; }
    }
    return NULL;
}
static long n_lp_full;   /* thread events that found the per-thread table full (long traces with many threads) */
static lastprio_t *lp_find(int pid, int tid, int create) {
    unsigned h = hkey(pid, tid);
    for (int i = 0; i < HSIZE; i++, h = (h + 1) & (HSIZE - 1)) {
        if (LP[h].used && LP[h].pid == pid && LP[h].tid == tid) return &LP[h];
        if (!LP[h].used) { if (!create) return NULL; LP[h].used = 1; LP[h].pid = pid; LP[h].tid = tid; LP[h].prio = -1; LP[h].state = -1; return &LP[h]; }
    }
    if (create) n_lp_full++;
    return NULL;
}
static int wanted(int pid) { if (!nfilt) return 1; for (int i = 0; i < nfilt; i++) if (filt[i] == pid) return 1; return 0; }

/* 64-bit timestamp: the trace stores the low 32 bits; the parser tracks the high part */
static uint64_t full_ts(struct traceparser_state *s, unsigned ts) {
    const uint64_t *c = traceparser_get_info(s, _TRACEPARSER_INFO_CLK, NULL);
    if (!have_msb) { const uint64_t *m = traceparser_get_info(s, _TRACEPARSER_INFO_CLK_MSB, NULL); if (m) { msb = *m; have_msb = 1; } }
    if (have_msb && ts < last_lsb && last_lsb - ts > 0x80000000u) msb++;
    last_lsb = ts;
    if (c) { if ((uint32_t)*c == ts) return *c; n_clk_bad++; }
    return (msb << 32) | ts;
}

static int cb_time(struct traceparser_state *s, void *u, unsigned h, unsigned ts, unsigned *d, unsigned n) {
    (void)s; (void)u; (void)h; (void)ts; if (n >= 2) { msb = d[0]; last_lsb = d[1]; have_msb = 1; } return 0; }
static int cb_drop(struct traceparser_state *s, void *u, unsigned h, unsigned ts, unsigned *d, unsigned n) {
    (void)s; (void)u; (void)h; (void)ts; (void)d; (void)n; n_drop++; return 0; }

static int cb_th(struct traceparser_state *s, void *u, unsigned h, unsigned ts, unsigned *d, unsigned n) {
    (void)s; (void)u; (void)ts;
    unsigned cpu = _NTO_TRACE_GETCPU(h), st = _NTO_TRACE_GETEVENT(h);
    if (n < 2) return 0;
    int pid = (int)d[0], tid = (int)d[1], prio = n >= 3 ? (int)d[2] : -1;
    n_th++;
    if (st == STATE_RUNNING && cpu < MAXCPU) {
        uint64_t t = full_ts(s, ts);
        if (cur[cpu].pid != pid || cur[cpu].tid != tid) {
            /* the thread that was running on this CPU stops here: add its interval */
            if (cur[cpu].pid > 0 && cur_since[cpu]) {
                lastprio_t *o = lp_find(cur[cpu].pid, cur[cpu].tid, 1);
                if (o) o->cyc_on += t - cur_since[cpu];
                /* one record per RUNNING interval of a sampled process, with the state the thread left in
                 * (READY = preempted, a blocking state = it blocked) */
                if (nfilt && wanted(cur[cpu].pid))
                    fprintf(out, "{\"type\":\"run\",\"pid\":%d,\"tid\":%d,\"cpu\":%u,\"t0\":%" PRIu64 ",\"t1\":%" PRIu64 ",\"left\":%d}\n",
                            cur[cpu].pid, cur[cpu].tid, cpu, cur_since[cpu], t, o ? o->state : -1);
            }
            prev[cpu] = cur[cpu]; cur_since[cpu] = t;
        }
        cur[cpu].pid = pid; cur[cpu].tid = tid; cur[cpu].prio = prio; if ((int)cpu + 1 > ncpu_seen) ncpu_seen = cpu + 1;
    }
    { uint64_t t = full_ts(s, ts); if (!t_first) t_first = t; t_last = t; }
    lastprio_t *l = lp_find(pid, tid, 1);
    if (l) { l->state = (int)st; if (prio >= 0) l->prio = prio; }
    /* every state change off the CPU of a sampled process: a thread can change state while it is not running
     * (MUTEX -> READY when the mutex is handed over), so the gap between two RUNNING intervals is labelled from
     * these events, not only from the state it left the CPU in */
    if (want_states && st != STATE_RUNNING && nfilt && wanted(pid))
        fprintf(out, "{\"type\":\"st\",\"pid\":%d,\"tid\":%d,\"t\":%" PRIu64 ",\"s\":%u}\n", pid, tid, full_ts(s, ts), st);
    if (prio >= 0) {
        openmsg_t *o = om_find(pid, tid, 0);
        if (o && o->used) { if (prio < o->pmin) o->pmin = prio; if (prio > o->pmax) o->pmax = prio; o->nev++; }
    }
    return 0;
}

static void emit_ipc(const openmsg_t *o, uint64_t t_rep, int open) {
    int pmin = o->prio_rcv, pmax = o->prio_rcv;
    if (o->nev) { if (o->pmin < pmin || pmin < 0) pmin = o->pmin; if (o->pmax > pmax) pmax = o->pmax; }
    fprintf(out, "{\"type\":\"ipc\",\"rcvid\":%d,\"client_pid\":%d,\"client_tid\":%d,\"server_pid\":%d,\"server_tid\":%d,"
                 "\"msg_prio\":%d,\"server_prio_rcv\":%d,\"server_prio_min\":%d,\"server_prio_max\":%d,\"t_rcv\":%" PRIu64 ",",
            o->rcvid, o->cpid, o->ctid, o->spid, o->stid, o->msgprio, o->prio_rcv, pmin, pmax, o->t_rcv);
    if (open) fputs("\"t_rep\":null,\"open\":true}\n", out);
    else fprintf(out, "\"t_rep\":%" PRIu64 "}\n", t_rep);
    if (!open && t_rep > o->t_rcv && t_rep - o->t_rcv > max_svc) {   /* the slowest request so far (qperf watch) */
        max_svc = t_rep - o->t_rcv; max_svc_spid = o->spid; max_svc_stid = o->stid; max_svc_cpid = o->cpid; max_svc_ctid = o->ctid;
    }
}

static int cb_rx(struct traceparser_state *s, void *u, unsigned h, unsigned ts, unsigned *d, unsigned n) {
    (void)u; unsigned cpu = _NTO_TRACE_GETCPU(h);
    if (n < 8) return 0;
    int rcvid = (int)d[0];
    if (rcvid == 0) { n_rx_pulse++; return 0; }   /* pulse: no client thread waits for it */
    if (rcvid == -1) return 0;                     /* failed receive */
    if (cpu >= MAXCPU || cur[cpu].pid == 0) { n_rx_nocur++; return 0; }
    int spid = cur[cpu].pid, stid = cur[cpu].tid;
    if (!wanted(spid)) return 0;
    openmsg_t *o = om_find(spid, stid, 1); if (!o) { n_om_full++; return 0; }
    if (o->used) { n_rx_overwrite++; emit_ipc(o, 0, 1); }   /* receive without a reply in between (e.g. MsgError, unblock) */
    lastprio_t *l = lp_find(spid, stid, 0);
    o->used = 1; o->rcvid = rcvid; o->cpid = (int)d[6]; o->ctid = (int)d[7];
    o->msgprio = n >= 18 ? (int)d[17] : -1;
    o->prio_rcv = l ? l->prio : cur[cpu].prio;
    o->pmin = 9999; o->pmax = -1; o->nev = 0;
    o->t_rcv = full_ts(s, ts); n_rx++;
    return 0;
}

static int cb_rp(struct traceparser_state *s, void *u, unsigned h, unsigned ts, unsigned *d, unsigned n) {
    (void)u; unsigned cpu = _NTO_TRACE_GETCPU(h);
    if (n < 1 || cpu >= MAXCPU || cur[cpu].pid == 0) return 0;
    int spid = cur[cpu].pid, stid = cur[cpu].tid;
    if (!wanted(spid)) return 0;
    openmsg_t *o = om_find(spid, stid, 0);
    if (!o || !o->used || o->rcvid != (int)d[0]) {
        /* a server may reply (or MsgError) from another thread than the one that received: match by rcvid
         * among the open messages of this server process */
        o = NULL;
        for (int k = 0; k < nH; k++) { openmsg_t *x = &H[Hidx[k]];
            if (x->used && x->spid == spid && x->rcvid == (int)d[0]) { o = x; n_rp_other_thread++; break; } }
        if (!o) {   /* usually a message received before the trace started: say so instead of dropping it */
            n_rp_unmatched++;
            fprintf(out, "{\"type\":\"reply_without_receive\",\"server_pid\":%d,\"server_tid\":%d,\"rcvid\":%d,\"t_rep\":%" PRIu64 "}\n",
                    spid, stid, (int)d[0], full_ts(s, ts));
            return 0;
        }
    }
    emit_ipc(o, full_ts(s, ts), 0);
    o->used = 0; n_rp++;
    return 0;
}

static int cb_usr(struct traceparser_state *s, void *u, unsigned h, unsigned ts, unsigned *d, unsigned n) {
    (void)u;
    if (n < 2) return 0;
    unsigned cpu = _NTO_TRACE_GETCPU(h);
    uint64_t cc = (uint64_t)d[0] | ((uint64_t)d[1] << 32);
    n_usr++;
    fprintf(out, "{\"type\":\"oncpu\",\"cc\":%" PRIu64 ",\"t\":%" PRIu64 ",\"cpu\":%u,\"sampler_pid\":%d,\"running\":[",
            cc, full_ts(s, ts), cpu, cpu < MAXCPU ? cur[cpu].pid : -1);
    for (int i = 0; i < ncpu_seen; i++) fprintf(out, "%s[%d,%d,%d]", i ? "," : "", cur[i].pid, cur[i].tid, cur[i].prio);
    /* On the sampler's own CPU the running thread is the sampler. The thread it displaced is reported as
     * "preempted" if that thread is still READY (it was taken off the CPU, not blocked). */
    fputs("]", out);
    if (cpu < MAXCPU && prev[cpu].pid > 0) {
        lastprio_t *l = lp_find(prev[cpu].pid, prev[cpu].tid, 0);
        if (l && l->state == STATE_READY) fprintf(out, ",\"preempted\":[%d,%d,%d]", prev[cpu].pid, prev[cpu].tid, l->prio);
    }
    fputs("}\n", out);
    return 0;
}

int main(int argc, char **argv) {
    const char *in = NULL, *opath = NULL; int c;
    while ((c = getopt(argc, argv, "p:o:Sh")) != -1) switch (c) {
        case 'p': for (char *t = strtok(optarg, ","); t && nfilt < 64; t = strtok(NULL, ",")) filt[nfilt++] = atoi(t); break;
        case 'o': opath = optarg; break;
        case 'S': want_states = 1; break;
        default: fprintf(stderr, "usage: qjoin [-p PID[,PID...]] [-S] [-o out.jsonl] FILE.kev\n"); return c == 'h' ? 0 : 2;
    }
    if (optind >= argc) { fprintf(stderr, "usage: qjoin [-p PID[,PID...]] [-S] [-o out.jsonl] FILE.kev\n"); return 2; }
    in = argv[optind];
    out = opath ? fopen(opath, "w") : stdout;
    if (!out) { perror(opath); return 2; }
    setvbuf(out, NULL, _IOFBF, 1 << 16);   /* many small records: write them in 64 KB blocks */
    struct traceparser_state *s = traceparser_init(NULL);
    if (!s) { fprintf(stderr, "qjoin: traceparser_init failed\n"); return 2; }
    traceparser_sort(s, _TRACEPARSER_SORT);
    int r = 0;
    r |= traceparser_cs(s, NULL, cb_time, _NTO_TRACE_CONTROL, _NTO_TRACE_CONTROLTIME);
    r |= traceparser_cs(s, NULL, cb_drop, _NTO_TRACE_CONTROL, _NTO_TRACE_CONTROLDROPPED);
    r |= traceparser_cs_range(s, NULL, cb_th, _NTO_TRACE_THREAD, _NTO_TRACE_THFIRST, _NTO_TRACE_THLAST);
    r |= traceparser_cs(s, NULL, cb_rx, _NTO_TRACE_KERCALLEXIT, __KER_MSG_RECEIVEV);
    r |= traceparser_cs(s, NULL, cb_rx, _NTO_TRACE_KERCALLEXIT, __KER_MSG_RECEIVEV | _NTO_TRACE_KERCALL64);
    r |= traceparser_cs(s, NULL, cb_rp, _NTO_TRACE_KERCALLENTER, __KER_MSG_REPLYV);
    r |= traceparser_cs(s, NULL, cb_rp, _NTO_TRACE_KERCALLENTER, __KER_MSG_REPLYV | _NTO_TRACE_KERCALL64);
    r |= traceparser_cs(s, NULL, cb_rp, _NTO_TRACE_KERCALLENTER, __KER_MSG_ERROR);          /* MsgError ends a message too */
    r |= traceparser_cs(s, NULL, cb_rp, _NTO_TRACE_KERCALLENTER, __KER_MSG_ERROR | _NTO_TRACE_KERCALL64);
    r |= traceparser_cs(s, NULL, cb_usr, _NTO_TRACE_USER, QPS_TRACE_EVENT);
    if (r) fprintf(stderr, "qjoin: warning: a traceparser callback could not be registered (rc %d)\n", r);
    int fsafe = 1; for (const char *q = in; *q; q++) if (*q == '"' || *q == '\\' || (unsigned char)*q < 0x20 || (unsigned char)*q >= 0x80) fsafe = 0;
    fprintf(out, "{\"type\":\"qjoin_meta\",\"version\":1,\"file\":\"%s\",\"filter\":%d}\n", fsafe ? in : "?", nfilt);
    int rc = traceparser(s, NULL, in);
    long n_open = 0;
    for (int k = 0; k < nH; k++) if (H[Hidx[k]].used) { emit_ipc(&H[Hidx[k]], 0, 1); n_open++; }
    /* close the running intervals at the end of the trace, then one cputime record per thread (filtered pids only) */
    for (int c = 0; c < ncpu_seen; c++) if (cur[c].pid > 0 && cur_since[c]) {
        lastprio_t *o = lp_find(cur[c].pid, cur[c].tid, 1); if (o) o->cyc_on += t_last - cur_since[c];
        if (nfilt && wanted(cur[c].pid))
            fprintf(out, "{\"type\":\"run\",\"pid\":%d,\"tid\":%d,\"cpu\":%d,\"t0\":%" PRIu64 ",\"t1\":%" PRIu64 ",\"left\":-1}\n",
                    cur[c].pid, cur[c].tid, c, cur_since[c], t_last);
    }
    for (int i = 0; i < HSIZE; i++) if (LP[i].used && LP[i].cyc_on && wanted(LP[i].pid))
        fprintf(out, "{\"type\":\"cputime\",\"pid\":%d,\"tid\":%d,\"cycles\":%" PRIu64 ",\"span\":%" PRIu64 ",\"t_first\":%" PRIu64 "}\n", LP[i].pid, LP[i].tid, LP[i].cyc_on, t_last - t_first, t_first);
    const unsigned *err = traceparser_get_info(s, _TRACEPARSER_INFO_ERROR, NULL);
    fprintf(out, "{\"type\":\"qjoin_summary\",\"rc\":%d,\"parse_error\":%u,\"thread_events\":%ld,\"received\":%ld,\"pulses\":%ld,"
                 "\"no_running_thread\":%ld,\"replied\":%ld,\"replied_by_other_thread\":%ld,\"reply_unmatched\":%ld,\"receive_without_reply\":%ld,\"open_at_end\":%ld,"
                 "\"qps_rounds\":%ld,\"dropped_buffers\":%ld,\"clock_mismatch\":%ld,\"cpus\":%d,\"thread_table_full\":%ld,\"open_table_full\":%ld}\n",
            rc, err ? *err : 0, n_th, n_rx, n_rx_pulse, n_rx_nocur, n_rp, n_rp_other_thread, n_rp_unmatched, n_rx_overwrite, n_open, n_usr, n_drop, n_clk_bad, ncpu_seen, n_lp_full, n_om_full);
    fprintf(stderr, "QJOIN-MAX max_service_cycles=%" PRIu64 " server_pid=%d server_tid=%d client_pid=%d client_tid=%d\n",
            max_svc, max_svc_spid, max_svc_stid, max_svc_cpid, max_svc_ctid);
    fprintf(stderr, "QJOIN-RESULT rc=%d parse_error=%u received=%ld replied=%ld reply_unmatched=%ld open_at_end=%ld no_running_thread=%ld qps_rounds=%ld dropped_buffers=%ld\n",
            rc, err ? *err : 0, n_rx, n_rp, n_rp_unmatched, n_open, n_rx_nocur, n_usr, n_drop);
    int werr = ferror(out) || (out != stdout ? fclose(out) : fflush(out));
    if (werr) fprintf(stderr, "qjoin: ERROR: writing the output failed (%s); the file is incomplete\n", strerror(errno));
    traceparser_destroy(&s);
    return (rc != 0 || n_drop || werr) ? 1 : 0;
}
