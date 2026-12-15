/* qps.c - qperf on-target stack sampler for QNX 8.0 (x86_64 and aarch64).
 *
 * Samples the threads of one or more unmodified processes. Default method (HOLD + wait), per thread:
 *   read status -> hold the one thread -> wait until it is off-CPU -> read status, registers and a copy of
 *   the top of its stack -> release it.
 * Only one thread is held at a time, for a short window that qps measures and reports at the end of the run.
 *
 * Real-time rules in the sampling loop (between hold and release):
 *   no stdio, no allocation, no file write, no message to any server other than procfs.
 *   Samples go into a preallocated ring; a second, lower-priority thread writes them out after release.
 *
 * usage:
 *   qps -p PID[,PID...] [-r HZ] [-d SECONDS] [-o FILE] [options]
 *   qps --release PID     release every thread of PID (after a qps that was killed with SIGKILL)
 *   qps --held PID        print how many threads of PID are stopped/held (exit 3 if any)
 *
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <stdint.h>
#include <inttypes.h>
#include <time.h>
#include <signal.h>
#include <getopt.h>
#include <pthread.h>
#include <sched.h>
#include <devctl.h>
#include <sys/mman.h>
#include <sys/neutrino.h>
#include <sys/procfs.h>
#include <sys/states.h>
#include <sys/debug.h>
#include <sys/trace.h>
#include <sys/syspage.h>

#define QPS_VERSION      "1.0"

/* ---------------------------------------------------------------- architecture: registers the host unwinder needs */
#if defined(__x86_64__)
#define QPS_ARCH "x86_64"
#define GREG_IP(g) ((g).x86_64.rip)
#define GREG_SP(g) ((g).x86_64.rsp)
#define GREG_FP(g) ((g).x86_64.rbp)
#define NCS 5    /* callee-saved registers kept for DWARF unwinding */
static const char *cs_name[NCS] = { "rbx", "r12", "r13", "r14", "r15" };
#define GREG_CS(g, i) ((i) == 0 ? (g).x86_64.rbx : (i) == 1 ? (g).x86_64.r12 : (i) == 2 ? (g).x86_64.r13 : (i) == 3 ? (g).x86_64.r14 : (g).x86_64.r15)
#elif defined(__aarch64__)
#define QPS_ARCH "aarch64"
#define GREG_IP(g) ((g).aarch64.elr)
#define GREG_SP(g) ((g).aarch64.gpr[AARCH64_REG_SP])
#define GREG_FP(g) ((g).aarch64.gpr[AARCH64_REG_X29])
#define NCS 11   /* lr and the callee-saved x19..x28 */
static const char *cs_name[NCS] = { "lr", "x19", "x20", "x21", "x22", "x23", "x24", "x25", "x26", "x27", "x28" };
#define GREG_CS(g, i) ((i) == 0 ? (g).aarch64.gpr[AARCH64_REG_LR] : (g).aarch64.gpr[18 + (i)])
#else
#error "qps supports x86_64 and aarch64"
#endif
#define MAX_PIDS         16
#define MAX_TIDS         512
#define QPS_TRACE_EVENT  (_NTO_TRACE_USERFIRST + 7)   /* one per round: ClockCycles lo/hi (on-CPU attribution) */

enum { M_HOLD, M_STOP };

/* ---------------------------------------------------------------- options */
static int opt_hz = 100, opt_dur = 10, opt_stack = 8192, opt_prio = -1, opt_ceiling = 30, opt_cpu = -1;
static int opt_mode = M_HOLD, opt_jitter = 1, opt_tev = 1, opt_ring = 512, opt_max_hold_us = 2000;
static int opt_quiet = 0;
static const char *opt_out = NULL;

/* ---------------------------------------------------------------- state */
typedef struct {
    int pid;
    int ctlfd, asfd;
    char comm[64];
    char path[256];
    int active;           /* still sampled */
    int gone;             /* target exited */
    int terming;          /* seen TERMING/ZOMBIE */
    long samples, gone_threads, read_fail;
} target_t;

static target_t tg[MAX_PIDS];
static int ntg;
static volatile sig_atomic_t quit_sig;

/* the thread currently held (for the crash handler; written only by the sampler thread) */
static volatile int held_pid = 0, held_tid = 0;
static volatile int stopped_pid_idx = -1;   /* STOP mode: index of the process currently stopped */

/* counters: errors are failures other than "thread/process went away" */
static long n_rounds, n_samples, n_gone_thr, e_hold, e_stat, e_greg, e_read, e_cont, e_stop, e_run, e_enum;
static long n_short, w_timeouts, ring_drops, over_hold, tev_fail, hold_refused, n_unstable, n_page_retry;
static long rfail_state[32];
static struct { int pid, tid, pre, post, err; uint64_t sp, ip, stkbase, stksize, sutime; uint32_t tflags; } rf[8]; static int nrf;
static struct { int pid, tid, state; uint64_t ip1, ip2, sp1, sp2, sutime; } us[4]; static int nus;
static long n_fresh, n_hold_retry;
static int cont_refused_pid, cont_refused_tid;
static struct { int pid, tid, err, state; uint64_t sutime; } hf[4]; static int nhf;
static int err_hold, err_stat, err_greg, err_read, err_cont, err_stop, err_run, err_enum, err_tev;
static double win_max, win_sum, late_max; static long nwin;
static const double hedges[] = { 25, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 1e30 };
#define NB 10
static long whist[NB], lhist[NB];
static void bucket(long *h, double v) { for (int i = 0; i < NB; i++) if (v < hedges[i]) { h[i]++; return; } }

/* ---------------------------------------------------------------- ring (single producer, single consumer) */
typedef struct {
    uint64_t cc;            /* ClockCycles() at the start of this thread's sample */
    uint64_t cc_read;       /* ClockCycles() right after the held thread's state was read (its state is frozen then) */
    uint64_t t_ns;          /* CLOCK_MONOTONIC */
    long round;
    int pidx, tid;
    int pre_state, post_state, prio, cpu;
    uint32_t flags;
    uint64_t ip, sp, fp, cs[NCS];
    int has_blocked;
    uint32_t b_nd; int b_pid, b_chid, b_scoid, b_coid; uint32_t b_flags;
    int recv_chid;
    uint32_t win_us;
    int stack_len;
    unsigned char *stack;   /* points into ring_stacks */
} slot_t;

static slot_t *ring;
static unsigned char *ring_stacks;
static volatile unsigned long ring_head, ring_tail;   /* head: next to write (producer), tail: next to read */
static volatile int writer_done;
static int warned_tids;   /* the MAX_TIDS warning, once per run */

/* ---------------------------------------------------------------- helpers */
static double mono_us(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1e6 + t.tv_nsec / 1e3; }
static uint64_t mono_ns(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (uint64_t)t.tv_sec * 1000000000ull + t.tv_nsec; }

static int dc(int fd, int cmd, void *p, size_t n) { int r = devctl(fd, cmd, p, n, NULL); if (r != EOK) { errno = r; return -1; } return 0; }
static int get_status(int fd, int tid, procfs_status *s) { memset(s, 0, sizeof *s); s->tid = tid; return dc(fd, DCMD_PROC_TIDSTATUS, s, sizeof *s); }
static int get_regs(int fd, int tid, procfs_greg *g) { pthread_t t = tid; if (dc(fd, DCMD_PROC_CURTHREAD, &t, sizeof t)) return -1; return dc(fd, DCMD_PROC_GETGREG, g, sizeof *g); }
static int t_hold(int pid, int tid) { int r = ThreadCtlExt_r(pid, tid, _NTO_TCTL_ONE_THREAD_HOLD, (void *)(uintptr_t)tid); errno = r; return r == EOK ? 0 : -1; }
static int t_cont(int pid, int tid) { int r = ThreadCtlExt_r(pid, tid, _NTO_TCTL_ONE_THREAD_CONT, (void *)(uintptr_t)tid); errno = r; return r == EOK ? 0 : -1; }
static int p_stop(int fd) { procfs_status s; memset(&s, 0, sizeof s); return dc(fd, DCMD_PROC_STOP, &s, sizeof s); }
static int p_run(int fd) { procfs_run r; memset(&r, 0, sizeof r); r.flags = _DEBUG_RUN_TRACE | _DEBUG_RUN_FAULT; return dc(fd, DCMD_PROC_RUN, &r, sizeof r); }
static int set_focus(int fd, int tid) { pthread_t t = tid; return dc(fd, DCMD_PROC_CURTHREAD, &t, sizeof t); }

/* a name or path written inside a JSON string: replace the bytes that would need escaping ('"', '\', < 0x20) and
 * every non-ASCII byte (a name cut at its length limit can end in half a UTF-8 character, which a JSON reader rejects) */
static void jsafe(char *p) { for (; *p; p++) if (*p == '"' || *p == '\\' || (unsigned char)*p < 0x20 || (unsigned char)*p >= 0x80) *p = '?'; }

static const char *stname(int s) {
    static const char *n[] = { "DEAD","RUNNING","READY","STOPPED","SEND","RECEIVE","REPLY","MQ_SEND","MQ_RECEIVE",
        "WAITPAGE","SIGSUSPEND","SIGWAITINFO","NANOSLEEP","MUTEX","CONDVAR","JOIN","INTR","SEM","WAITCTX",
        "RWLOCK_READ","RWLOCK_WRITE","BARRIER","PIPE","STATE23","CREATE","DESTROY","MUON_MUTEX","TRACEBUFFER","INTR_ATTACH_EV","TIMER_DELEGATE","SEND_NOTIFY" };
    return (s >= 0 && s < (int)(sizeof n / sizeof n[0])) ? n[s] : "UNKNOWN";
}

/* process state from procfs: 1 = alive, 0 = gone, 2 = exiting (TERMING/ZOMBIE) */
static int proc_state(target_t *t) {
    procfs_info pi; memset(&pi, 0, sizeof pi);
    if (dc(t->ctlfd, DCMD_PROC_INFO, &pi, sizeof pi)) return errno == ESRCH ? 0 : 1;
    if (pi.flags & (_NTO_PF_TERMING | _NTO_PF_ZOMBIE)) return 2;
    return 1;
}

/* Thread walk. TIDSTATUS returns the next thread with tid >= t and ESRCH after the last one. Under thread churn it
 * can fail with another errno on a thread being created or destroyed: skip that tid instead of ending the walk. */
static int enum_tids(int fd, int *tids, procfs_status *st, int max) {
    int n = 0, t = 1, skips = 0; procfs_status s;
    while (n < max && skips < 64) {
        if (get_status(fd, t, &s) == 0) { if (st) st[n] = s; tids[n++] = s.tid; t = s.tid + 1; continue; }
        if (errno == ESRCH) break;
        e_enum++; err_enum = errno; skips++; t++;
    }
    return n;
}

/* ---------------------------------------------------------------- error text: name the missing ability */
static void explain_open_fail(const char *what, int pid, int err, int rdwr) {
    fprintf(stderr, "qps: cannot open /proc/%d/%s: %s\n", pid, what, strerror(err));
    if (err == EPERM || err == EACCES) {
        if (!strcmp(what, "ctl"))
            fprintf(stderr, "qps:   missing ability: xprocess_query%s for the target's uid.\n"
                            "qps:   Run as root, or start qps (as root) with:\n"
                            "qps:     on -u <uid> -A nonroot,allow,inherit,xprocess_query:<uid>-<uid>"
                            " -A nonroot,allow,inherit,xprocess_mem_read:<uid>-<uid>\n"
                            "qps:        -A nonroot,allow,inherit,xprocess_debug:<uid>-<uid> -A nonroot,allow,inherit,signal:23-25 qps ...\n",
                    rdwr ? " and xprocess_debug (STOP mode opens it read-write)" : "");
        else
            fprintf(stderr, "qps:   missing ability: xprocess_mem_read for the target's uid (needed to copy the stack).\n");
    } else if (err == ENOENT) fprintf(stderr, "qps:   no such process\n");
}

/* ---------------------------------------------------------------- base64 for the writer */
static const char b64t[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
static char b64buf[(65536 / 3 + 1) * 4 + 4];   /* writer thread only */
static void b64(FILE *f, const unsigned char *p, size_t n) {
    char *o = b64buf;
    for (size_t i = 0; i < n; i += 3) {
        uint32_t v = (uint32_t)p[i] << 16 | (i + 1 < n ? (uint32_t)p[i + 1] << 8 : 0) | (i + 2 < n ? p[i + 2] : 0);
        *o++ = b64t[v >> 18 & 63]; *o++ = b64t[v >> 12 & 63];
        *o++ = i + 1 < n ? b64t[v >> 6 & 63] : '='; *o++ = i + 2 < n ? b64t[v & 63] : '=';
    }
    fwrite(b64buf, 1, (size_t)(o - b64buf), f);   /* one call per stack, not one per 4 bytes */
}

/* ---------------------------------------------------------------- writer thread */
static FILE *out;
static int write_err;   /* first output error (errno), checked at the end: a cut file must not look like a good run */
static void write_slot(const slot_t *s) {
    const target_t *t = &tg[s->pidx];
    fprintf(out, "{\"type\":\"sample\",\"round\":%ld,\"t_ns\":%" PRIu64 ",\"cc\":%" PRIu64 ",\"cc_read\":%" PRIu64 ",\"pid\":%d,\"tid\":%d,\"comm\":\"%s\","
                 "\"state\":\"%s\",\"held_state\":\"%s\",\"prio\":%d,\"cpu\":%d,\"ipinval\":%s,\"flags\":\"0x%x\",\"win_us\":%u,"
                 "\"regs\":{\"ip\":\"0x%" PRIx64 "\",\"sp\":\"0x%" PRIx64 "\",\"fp\":\"0x%" PRIx64 "\"",
            s->round, s->t_ns, s->cc, s->cc_read, t->pid, s->tid, t->comm, stname(s->pre_state), stname(s->post_state), s->prio, s->cpu,
            (s->flags & _DEBUG_FLAG_IPINVAL) ? "true" : "false", s->flags, s->win_us, s->ip, s->sp, s->fp);
    for (int i = 0; i < NCS; i++) fprintf(out, ",\"%s\":\"0x%" PRIx64 "\"", cs_name[i], s->cs[i]);
    fputs("},", out);
    fprintf(out, "\"stack\":{\"addr\":\"0x%" PRIx64 "\",\"b64\":\"", s->sp); b64(out, s->stack, (size_t)s->stack_len); fputs("\"}", out);
    if (s->has_blocked)
        fprintf(out, ",\"blocked\":{\"nd\":%u,\"pid\":%d,\"chid\":%d,\"scoid\":%d,\"coid\":%d,\"flags\":%u}",
                s->b_nd, s->b_pid, s->b_chid, s->b_scoid, s->b_coid, s->b_flags);
    if (s->recv_chid >= 0) fprintf(out, ",\"receive_chid\":%d", s->recv_chid);
    fputs("}\n", out);
}

static void *writer(void *arg) {
    (void)arg;
    for (;;) {
        unsigned long h = __atomic_load_n(&ring_head, __ATOMIC_ACQUIRE), t = ring_tail;
        if (t == h) {
            /* the sampler may commit its last slot after our head load and before it sets done: look once more */
            if (writer_done) { if (__atomic_load_n(&ring_head, __ATOMIC_ACQUIRE) == t) break; continue; }
            struct timespec ts = { 0, 2000000 }; nanosleep(&ts, NULL); continue;
        }
        while (t != h) { write_slot(&ring[t % (unsigned long)opt_ring]); t++; __atomic_store_n(&ring_tail, t, __ATOMIC_RELEASE); }
        if (ferror(out) && !write_err) { write_err = errno ? errno : EIO; quit_sig = SIGPIPE; }   /* e.g. a full file system: stop now */
    }
    if (fflush(out) && !write_err) write_err = errno;
    return NULL;
}

static slot_t *slot_get(void) {
    unsigned long h = ring_head, t = __atomic_load_n(&ring_tail, __ATOMIC_ACQUIRE);
    if (h - t >= (unsigned long)opt_ring) { ring_drops++; return NULL; }
    return &ring[h % (unsigned long)opt_ring];
}
static void slot_commit(void) { __atomic_store_n(&ring_head, ring_head + 1, __ATOMIC_RELEASE); }

/* ---------------------------------------------------------------- crash/termination safety */
static void on_quit(int s) { quit_sig = s; }
/* Fatal signal inside qps: release what we hold, then die with the default action. Only kernel calls here. */
static void on_fatal(int s) {
    if (held_tid) ThreadCtlExt_r(held_pid, held_tid, _NTO_TCTL_ONE_THREAD_CONT, (void *)(uintptr_t)held_tid);
    if (stopped_pid_idx >= 0) p_run(tg[stopped_pid_idx].ctlfd);
    signal(s, SIG_DFL); raise(s);
}

/* ---------------------------------------------------------------- sampling one held/stopped thread */
static uint32_t read_into(target_t *t, int pidx, int tid, const procfs_status *pre, slot_t *sl, uint64_t cc, double t0) {
    procfs_status s; procfs_greg g;
    /* a failure while the process is exiting or gone means "gone", not an error (seen: EINVAL during exit/kill) */
    if (get_status(t->ctlfd, tid, &s)) { if (errno == ESRCH || proc_state(t) != 1) n_gone_thr++; else { e_stat++; err_stat = errno; } return 0; }
    uint64_t cc_read = ClockCycles();
    if (s.tid != (pthread_t)tid) { n_gone_thr++; t->gone_threads++; return 0; }   /* the thread went away */
    if (get_regs(t->ctlfd, tid, &g)) {
        /* A thread that is being destroyed (its process killed or exiting) can fail with EINVAL a moment before the
         * process reports exiting: look again before calling it an error. */
        int e = errno; procfs_status s2;
        int gone = e == ESRCH || proc_state(t) != 1 || get_status(t->ctlfd, tid, &s2) != 0 || s2.tid != (pthread_t)tid
                   || s2.state == STATE_DEAD;
        if (!gone && e == EINVAL) { sched_yield(); gone = proc_state(t) != 1; }
        if (gone) n_gone_thr++; else if (s.sutime == 0) n_fresh++; else { e_greg++; err_greg = e; }
        return 0;
    }
    if (!sl) return 1;   /* ring full: counted as a drop, the thread is still released normally */
    ssize_t got = opt_stack ? pread(t->asfd, sl->stack, (size_t)opt_stack, (off_t)GREG_SP(g)) : 0;
    if (got < 0) {   /* retry up to the end of the page that holds sp (the range may cross into unmapped memory) */
        size_t inpage = 4096 - (size_t)(GREG_SP(g) & 4095);
        if (inpage > (size_t)opt_stack) inpage = (size_t)opt_stack;
        got = pread(t->asfd, sl->stack, inpage, (off_t)GREG_SP(g));
        if (got >= 0) n_page_retry++;
    }
    /* A thread that has not started yet has no usable context: sp is 0, or sp sits in the top page of a stack it
     * has never touched (so that page cannot be read). Such a thread gives no sample; it is counted as "fresh",
     * not as an error. Every other failure is an error. */
    uint64_t top = (uint64_t)s.stkbase + (uint64_t)s.stksize;
    int fresh = GREG_SP(g) == 0 || (GREG_SP(g) < top && top - GREG_SP(g) <= 4096);
    if (got < 0 && fresh && errno == ESRVRFAULT) { n_fresh++; return 0; }
    if (got < 0) { e_read++; err_read = errno; if (s.state < 32) rfail_state[s.state]++; t->read_fail++;
        if (nrf < 8) { rf[nrf].pid = t->pid; rf[nrf].tid = tid; rf[nrf].pre = pre ? pre->state : -1; rf[nrf].post = s.state;
                       rf[nrf].sp = GREG_SP(g); rf[nrf].ip = GREG_IP(g); rf[nrf].err = errno; rf[nrf].stkbase = s.stkbase; rf[nrf].stksize = s.stksize;
                       rf[nrf].tflags = s.flags; rf[nrf].sutime = s.sutime; nrf++; }
        got = 0; }
    else if (got < opt_stack) n_short++;      /* normal: the read stops at the end of the stack mapping */
    { procfs_greg g2;   /* the registers must not have moved while we read: proves the thread was really held */
      if (get_regs(t->ctlfd, tid, &g2) == 0 && (GREG_IP(g2) != GREG_IP(g) || GREG_SP(g2) != GREG_SP(g))) {
          if (fresh) { n_fresh++; return 0; }
          n_unstable++;
          if (nus < 4) { us[nus].pid = t->pid; us[nus].tid = tid; us[nus].state = s.state; us[nus].ip1 = GREG_IP(g); us[nus].ip2 = GREG_IP(g2);
                         us[nus].sp1 = GREG_SP(g); us[nus].sp2 = GREG_SP(g2); us[nus].sutime = s.sutime; nus++; }
          return 0;   /* do not emit a sample whose registers moved */
      } }
    sl->cc = cc; sl->cc_read = cc_read; sl->t_ns = (uint64_t)(t0 * 1000.0); sl->round = n_rounds; sl->pidx = pidx; sl->tid = tid;
    sl->pre_state = pre ? pre->state : s.state; sl->post_state = s.state; sl->prio = s.priority; sl->cpu = s.last_cpu;
    sl->flags = s.flags;
    sl->ip = GREG_IP(g); sl->sp = GREG_SP(g); sl->fp = GREG_FP(g);
    for (int i = 0; i < NCS; i++) sl->cs[i] = GREG_CS(g, i);
    /* blocking info: the held state if the thread is still SEND/REPLY-blocked, else the state before the hold */
    const procfs_status *bs = (s.state == STATE_SEND || s.state == STATE_REPLY) ? &s
                            : (pre && (pre->state == STATE_SEND || pre->state == STATE_REPLY)) ? pre : NULL;
    sl->has_blocked = bs != NULL;
    if (bs) { sl->b_nd = bs->blocked.connect.nd; sl->b_pid = bs->blocked.connect.pid; sl->b_chid = bs->blocked.connect.chid;
              sl->b_scoid = bs->blocked.connect.scoid; sl->b_coid = bs->blocked.connect.coid; sl->b_flags = bs->blocked.connect.flags; }
    sl->recv_chid = (s.state == STATE_RECEIVE) ? s.blocked.channel.chid : -1;
    sl->stack_len = (int)got;
    return 2;
}

static void end_window(double t0, slot_t *sl, uint32_t r) {
    double w = mono_us() - t0;
    nwin++; win_sum += w; if (w > win_max) win_max = w; bucket(whist, w);
    if (w > opt_max_hold_us) over_hold++;
    if (r == 2) { sl->win_us = (uint32_t)w; slot_commit(); n_samples++; }
}

/* HOLD + wait: one thread at a time */
static void sample_hold(target_t *t, int pidx, int tid, const procfs_status *pre) {
    uint64_t cc = ClockCycles(); double t0 = mono_us();
    /* stopped by someone else (debugger, SIGSTOP, its own program): read it as it is and never release it. The round's
     * snapshot can be a few ms old, so a thread not stopped then is checked again just before the hold. */
    procfs_status fs;
    int stopped = (pre && pre->state == STATE_STOPPED)
                  || (get_status(t->ctlfd, tid, &fs) == 0 && fs.tid == (pthread_t)tid && fs.state == STATE_STOPPED);
    slot_t *sl = slot_get();   /* before the hold: with a full ring the thread is not held at all (the drop is counted) */
    if (!sl) return;
    if (stopped) {
        uint32_t r0 = read_into(t, pidx, tid, pre, sl, cc, t0);
        end_window(t0, sl, r0); if (r0) t->samples++;
        return;
    }
    held_pid = t->pid; held_tid = tid;   /* before the hold: a crash right after it must still release this thread */
    if (t_hold(t->pid, tid)) {
        held_tid = 0;
        /* ESRCH means "thread gone" or "HOLD refused" (non-root without the signal ability). A thread that is being
         * created or destroyed can still be listed while the kernel already rejects the hold: count it as gone. For
         * any other state, retry once; only a second ESRCH on a live thread is a refusal. */
        int e = errno; procfs_status chk; memset(&chk, 0, sizeof chk);
        int listed = e == ESRCH && get_status(t->ctlfd, tid, &chk) == 0 && chk.tid == (pthread_t)tid;
        int dying = listed && (chk.state == STATE_DEAD || chk.state == STATE_DESTROY || chk.state == STATE_CREATE);
        if (e == ESRCH && (!listed || dying)) { n_gone_thr++; t->gone_threads++; return; }
        if (e == ESRCH) held_tid = tid;
        if (e == ESRCH && t_hold(t->pid, tid) == 0) { n_hold_retry++; goto held; }
        held_tid = 0;
        e = errno;
        if (e == ESRCH && (get_status(t->ctlfd, tid, &chk) != 0 || chk.tid != (pthread_t)tid)) { n_gone_thr++; t->gone_threads++; return; }
        if (e == ESRCH || e == EPERM) hold_refused++;   /* non-root: HOLD needs the signal ability for this target */
        if (chk.tid != (pthread_t)tid) get_status(t->ctlfd, tid, &chk);
        e_hold++; err_hold = e;
        if (nhf < 4) { hf[nhf].pid = t->pid; hf[nhf].tid = tid; hf[nhf].err = e; hf[nhf].state = chk.state; hf[nhf].sutime = chk.sutime; nhf++; }
        return;
    }
held:
    /* HOLD takes effect when a running thread next leaves its CPU: wait while it is RUNNING. A READY thread is not
     * on a CPU and, once held, cannot run user code, so its saved registers are already stable (the second register
     * read in read_into() checks this on every sample). */
    procfs_status s; long k = 0;
    if (get_status(t->ctlfd, tid, &s) == 0)
        while (s.state == STATE_RUNNING && s.tid == (pthread_t)tid && k < 20000) { k++; if (get_status(t->ctlfd, tid, &s)) break; }
    uint32_t r = 0;
    if (k >= 20000) w_timeouts++;   /* still RUNNING: its saved registers are stale, so no sample; release it */
    else r = read_into(t, pidx, tid, pre, sl, cc, t0);
    if (t_cont(t->pid, tid)) {
        if (errno != ESRCH) { e_cont++; err_cont = errno; }
        /* a release that is refused would leave threads held: stop sampling at once (the thread is reported) */
        if (errno == EPERM) { quit_sig = SIGABRT; cont_refused_pid = t->pid; cont_refused_tid = tid; }
    }
    held_tid = 0;
    end_window(t0, sl, r);
    if (r) t->samples++;
}

/* STOP: whole process per round (opt-in) */
static void sample_stop(target_t *t, int pidx, int *tids, procfs_status *pre, int nt) {
    double t0 = mono_us();
    set_focus(t->ctlfd, tids[0]);   /* the STOP/RUN reply describes the focus thread: focus a live one */
    if (p_stop(t->ctlfd)) { e_stop++; err_stop = errno; if (errno == ESRCH && proc_state(t) == 0) { t->gone = 1; t->active = 0; } return; }
    stopped_pid_idx = pidx;
    for (int i = 0; i < nt && !quit_sig; i++) {
        uint64_t cc = ClockCycles(); double ts = mono_us();
        slot_t *sl = slot_get();
        uint32_t r = read_into(t, pidx, tids[i], &pre[i], sl, cc, ts);
        if (r == 2) { sl->win_us = 0; slot_commit(); n_samples++; }
        if (r) t->samples++;
    }
    set_focus(t->ctlfd, tids[0]);
    int rr = p_run(t->ctlfd) ? errno : 0;
    for (int k = 0; rr == EBUSY && k < 3; k++) { usleep(100); rr = p_run(t->ctlfd) ? errno : 0; }
    if (rr == ESRCH && proc_state(t) != 0) {   /* focus thread died: retry with each live thread as focus */
        int n2 = enum_tids(t->ctlfd, tids, NULL, MAX_TIDS);
        for (int i = 0; i < n2 && rr; i++) { set_focus(t->ctlfd, tids[i]); rr = p_run(t->ctlfd) ? errno : 0; }
    }
    if (rr && rr != ESRCH) { e_run++; err_run = rr; }
    stopped_pid_idx = -1;
    double w = mono_us() - t0; nwin++; win_sum += w; if (w > win_max) win_max = w; bucket(whist, w);
    if (w > opt_max_hold_us) over_hold++;
}

/* ---------------------------------------------------------------- setup per target */
/* GNU build-id of the ELF object loaded at `base` in the target, read from target memory (ELF64 header ->
 * program headers -> PT_NOTE -> NT_GNU_BUILD_ID). The host compares it with its own copy of the file, so a
 * stale binary or .sym file is refused instead of giving wrong names. Returns 0 and a hex string, or -1. */
static int build_id(target_t *t, uint64_t base, char *hex, size_t hexlen) {
    unsigned char eh[64], ph[56], note[512];
    if (pread(t->asfd, eh, sizeof eh, (off_t)base) != (ssize_t)sizeof eh || memcmp(eh, "\177ELF", 4) || eh[4] != 2) return -1;
    uint64_t phoff; uint16_t phentsize, phnum;
    memcpy(&phoff, eh + 0x20, 8); memcpy(&phentsize, eh + 0x36, 2); memcpy(&phnum, eh + 0x38, 2);
    if (phentsize < sizeof ph || phnum > 64) return -1;
    for (unsigned i = 0; i < phnum; i++) {
        if (pread(t->asfd, ph, sizeof ph, (off_t)(base + phoff + (uint64_t)i * phentsize)) != (ssize_t)sizeof ph) return -1;
        uint32_t type; uint64_t vaddr, filesz; memcpy(&type, ph, 4); memcpy(&vaddr, ph + 0x10, 8); memcpy(&filesz, ph + 0x20, 8);
        if (type != 4 /* PT_NOTE */) continue;
        size_t len = filesz < sizeof note ? (size_t)filesz : sizeof note;
        if (pread(t->asfd, note, len, (off_t)(base + vaddr)) != (ssize_t)len) continue;
        for (size_t o = 0; o + 12 <= len; ) {
            uint32_t nsz, dsz, ntype; memcpy(&nsz, note + o, 4); memcpy(&dsz, note + o + 4, 4); memcpy(&ntype, note + o + 8, 4);
            size_t name = o + 12, desc = name + ((nsz + 3) & ~3u), next = desc + ((dsz + 3) & ~3u);
            if (next > len) break;
            if (ntype == 3 /* NT_GNU_BUILD_ID */ && nsz == 4 && !memcmp(note + name, "GNU", 4) && dsz * 2 + 1 <= hexlen) {
                for (uint32_t k = 0; k < dsz; k++) snprintf(hex + 2 * k, 3, "%02x", note[desc + k]);
                return 0;
            }
            o = next;
        }
    }
    return -1;
}

static void emit_maps(target_t *t) {
    procfs_mapinfo *mi = calloc(1024, sizeof *mi); int n = 0;
    if (!mi || devctl(t->ctlfd, DCMD_PROC_MAPINFO, mi, 1024 * sizeof *mi, &n) != EOK) { fprintf(stderr, "qps: pid %d: MAPINFO failed\n", t->pid); free(mi); return; }
    if (n > 1024) { fprintf(stderr, "qps: warning: pid %d has %d mappings; only the first 1024 are recorded\n", t->pid, n); n = 1024; }
    fprintf(out, "{\"type\":\"maps\",\"pid\":%d,\"comm\":\"%s\",\"path\":\"%s\",\"maps\":[", t->pid, t->comm, t->path);
    int first = 1;
    for (int i = 0; i < n; i++) {
        if (!(mi[i].flags & PROT_EXEC)) continue;
        struct { procfs_debuginfo d; char buf[512]; } dbg; memset(&dbg, 0, sizeof dbg); dbg.d.vaddr = mi[i].vaddr;
        if (devctl(t->ctlfd, DCMD_PROC_MAPDEBUG, &dbg, sizeof dbg - 1, NULL) != EOK) { memset(&dbg, 0, sizeof dbg); dbg.d.path[0] = '?'; }   /* the byte after it is 0 */
        jsafe(dbg.d.path);
        char bid[80] = "";
        if (build_id(t, (uint64_t)mi[i].vaddr - (uint64_t)dbg.d.vaddr, bid, sizeof bid)) bid[0] = 0;
        fprintf(out, "%s{\"start\":\"0x%" PRIx64 "\",\"end\":\"0x%" PRIx64 "\",\"offset\":\"0x%" PRIx64 "\",\"path\":\"%s\",\"perm\":\"r-x\",\"debug_vaddr\":\"0x%" PRIx64 "\",\"build_id\":\"%s\"}",
                first ? "" : ",", (uint64_t)mi[i].vaddr, (uint64_t)(mi[i].vaddr + mi[i].size), (uint64_t)mi[i].offset, dbg.d.path, (uint64_t)dbg.d.vaddr, bid);
        first = 0;
    }
    fputs("]}\n", out);
    free(mi);
}

static int exe_path(int fd, char *path, size_t n) {
    struct { procfs_debuginfo d; char buf[512]; } dbg; memset(&dbg, 0, sizeof dbg);
    if (devctl(fd, DCMD_PROC_MAPDEBUG_BASE, &dbg, sizeof dbg - 1, NULL) != EOK) return -1;   /* last byte stays NUL */
    snprintf(path, n, "%s", dbg.d.path); return 0;
}

/* Refuse targets that qps must never hold: procnto (pid 0/1), qps itself, and the console driver that qps's own
 * output may go through. Returns a reason string or NULL. */
static const char *refuse_reason(int pid, const char *base) {
    if (pid <= 1) return "pid 0/1 is the kernel/process manager";
    if (pid == getpid()) return "this is qps itself";
    if (!strncmp(base, "procnto", 7)) return "procnto is the kernel/process manager";
    if (!strncmp(base, "devc-", 5)) return "console/serial drivers (devc-*) carry qps's own output";
    return NULL;
}

static int open_target(target_t *t, int pid) {
    char p[64]; memset(t, 0, sizeof *t); t->pid = pid; t->ctlfd = t->asfd = -1;
    if (pid <= 1 || pid == getpid()) { fprintf(stderr, "qps: refusing pid %d: %s\n", pid, refuse_reason(pid, "")); return -2; }
    int rdwr = opt_mode == M_STOP;
    snprintf(p, sizeof p, "/proc/%d/ctl", pid);
    t->ctlfd = open(p, rdwr ? O_RDWR : O_RDONLY);
    if (t->ctlfd < 0) { explain_open_fail("ctl", pid, errno, rdwr); return -1; }
    if (exe_path(t->ctlfd, t->path, sizeof t->path)) snprintf(t->path, sizeof t->path, "?");
    const char *b = strrchr(t->path, '/'); b = b ? b + 1 : t->path;
    snprintf(t->comm, sizeof t->comm, "%s", b);
    jsafe(t->path); jsafe(t->comm);
    const char *why = refuse_reason(pid, t->comm);
    if (why) { fprintf(stderr, "qps: refusing pid %d (%s): %s\n", pid, t->comm, why); close(t->ctlfd); return -2; }
    snprintf(p, sizeof p, "/proc/%d/as", pid);
    t->asfd = open(p, O_RDONLY);
    if (t->asfd < 0) { explain_open_fail("as", pid, errno, 0); close(t->ctlfd); return -1; }
    t->active = 1;
    return 0;
}

/* ---------------------------------------------------------------- --release / --held */
static int release_or_query(int pid, int release) {
    char p[64]; snprintf(p, sizeof p, "/proc/%d/ctl", pid);
    int fd = open(p, O_RDONLY);
    if (fd < 0) { explain_open_fail("ctl", pid, errno, 0); return 2; }
    int tids[MAX_TIDS]; procfs_status st[MAX_TIDS];
    int n = enum_tids(fd, tids, st, MAX_TIDS), held = 0, ok = 0, bad = 0, lerr = 0;
    for (int i = 0; i < n; i++) {
        if (st[i].state == STATE_STOPPED) held++;
        if (release) { if (t_cont(pid, tids[i]) == 0) ok++; else { bad++; lerr = errno; } }
    }
    if (release) {
        int after = 0; n = enum_tids(fd, tids, st, MAX_TIDS);
        for (int i = 0; i < n; i++) if (st[i].state == STATE_STOPPED) after++;
        printf("QPS-RELEASE pid=%d threads=%d held_before=%d cont_ok=%d cont_err=%d last_errno=%d held_after=%d\n", pid, n, held, ok, bad, lerr, after);
        close(fd); return after ? 3 : 0;
    }
    printf("QPS-HELD pid=%d threads=%d held=%d\n", pid, n, held);
    close(fd); return held ? 3 : 0;
}

/* ---------------------------------------------------------------- main */
static void usage(void) {
    fprintf(stderr,
        "qps " QPS_VERSION " - stack sampler for QNX 8.0\n"
        "usage: qps -p PID[,PID...] [options]\n"
        "  -p, --pid LIST        processes to sample (up to %d)\n"
        "  -r, --rate HZ         sampling rounds per second (default 100)\n"
        "  -d, --duration S      seconds to sample; 0 = until SIGINT/SIGTERM (default 10)\n"
        "  -o, --output FILE     JSON Lines output (default: stdout)\n"
        "  -s, --stack BYTES     stack bytes copied per sample (default 8192; 0 = registers and state only)\n"
        "      --mode hold|stop  hold (default): one thread at a time; stop: whole process per round (see warning)\n"
        "      --prio N          SCHED_FIFO priority (default: one above the highest sampled thread, capped by --ceiling)\n"
        "      --ceiling N       highest automatic priority (default 30)\n"
        "      --cpu N           run qps on CPU N only (QNX 8.0 accepts single CPUs or startup-defined clusters)\n"
        "      --max-hold-us N   report windows longer than N us (default 2000)\n"
        "      --no-jitter       fixed period (default: period +-10%% random, avoids locking to the clock tick)\n"
        "      --no-trace-events do not log a user trace event per round\n"
        "      --ring N          ring slots between sampler and writer (default 512)\n"
        "  -q, --quiet           no summary on stderr\n"
        "  qps --release PID     release every thread of PID (use after a qps killed with SIGKILL)\n"
        "  qps --held PID        count held/stopped threads of PID (exit 3 if any)\n", MAX_PIDS);
}

int main(int argc, char **argv) {
    static struct option lo[] = {
        { "pid", 1, 0, 'p' }, { "rate", 1, 0, 'r' }, { "duration", 1, 0, 'd' }, { "output", 1, 0, 'o' }, { "stack", 1, 0, 's' },
        { "mode", 1, 0, 1 }, { "prio", 1, 0, 2 }, { "ceiling", 1, 0, 3 }, { "cpu", 1, 0, 4 }, { "max-hold-us", 1, 0, 5 },
        { "no-jitter", 0, 0, 6 }, { "no-trace-events", 0, 0, 7 }, { "ring", 1, 0, 8 }, { "release", 1, 0, 9 }, { "held", 1, 0, 10 },
        { "quiet", 0, 0, 'q' }, { "help", 0, 0, 'h' }, { "version", 0, 0, 11 }, { 0, 0, 0, 0 } };
    char *pidlist = NULL; int c; double t_main = mono_us();
    while ((c = getopt_long(argc, argv, "p:r:d:o:s:qh", lo, NULL)) != -1) switch (c) {
        case 'p': pidlist = optarg; break;
        case 'r': opt_hz = atoi(optarg); break;
        case 'd': opt_dur = atoi(optarg); break;
        case 'o': opt_out = optarg; break;
        case 's': opt_stack = atoi(optarg); break;
        case 'q': opt_quiet = 1; break;
        case 1: if (!strcmp(optarg, "hold")) opt_mode = M_HOLD; else if (!strcmp(optarg, "stop")) opt_mode = M_STOP;
                else { fprintf(stderr, "qps: --mode must be hold or stop\n"); return 2; } break;
        case 2: opt_prio = atoi(optarg); break;
        case 3: opt_ceiling = atoi(optarg); break;
        case 4: opt_cpu = atoi(optarg); break;
        case 5: opt_max_hold_us = atoi(optarg); break;
        case 6: opt_jitter = 0; break;
        case 7: opt_tev = 0; break;
        case 8: opt_ring = atoi(optarg); break;
        case 9: return release_or_query(atoi(optarg), 1);
        case 10: return release_or_query(atoi(optarg), 0);
        case 11: printf("qps %s\n", QPS_VERSION); return 0;
        default: usage(); return c == 'h' ? 0 : 2;
    }
    if (!pidlist) { usage(); return 2; }
    if (opt_hz < 1 || opt_hz > 1000 || (opt_stack != 0 && opt_stack < 256) || opt_stack > 65536 || opt_ring < 16 || opt_dur < 0
        || opt_cpu < -1 || opt_cpu > 31) {
        fprintf(stderr, "qps: bad option value (rate 1..1000, stack 256..65536, ring >= 16, cpu 0..31)\n"); return 2; }

    /* targets */
    int refused = 0, failed = 0;
    int ignored = 0;
    for (char *tok = strtok(pidlist, ","); tok; tok = strtok(NULL, ",")) {
        if (ntg >= MAX_PIDS) { ignored++; continue; }
        int r = open_target(&tg[ntg], atoi(tok));
        if (r == 0) ntg++; else if (r == -2) refused++; else failed++;
    }
    if (ignored) fprintf(stderr, "qps: warning: at most %d processes; %d more were not sampled\n", MAX_PIDS, ignored);
    if (refused || failed || ntg == 0) { fprintf(stderr, "qps: nothing sampled (%d refused, %d could not be opened)\n", refused, failed); return 2; }
    if (opt_mode == M_STOP)
        fprintf(stderr, "qps: WARNING: --mode stop stops the whole process each round. Do not use it on a process that may\n"
                        "qps:          exit or be killed while it is sampled; use the default hold mode for those.\n");

    /* scheduling first (so setup is not starved by busy targets): SCHED_FIFO one above the highest sampled thread */
    struct sched_param orig_sp; int orig_pol; pthread_getschedparam(pthread_self(), &orig_pol, &orig_sp);
    int maxp = 0, nthr = 0;
    { int tids[MAX_TIDS]; procfs_status st[MAX_TIDS];
      for (int i = 0; i < ntg; i++) { int n = enum_tids(tg[i].ctlfd, tids, st, MAX_TIDS); nthr += n; for (int k = 0; k < n; k++) if (st[k].priority > maxp) maxp = st[k].priority; } }
    /* the ring holds at least two rounds of samples, so a slow writer does not drop a whole round (at most 4096 slots) */
    if (opt_ring < 2 * nthr) opt_ring = 2 * nthr > 4096 ? 4096 : 2 * nthr;
    int prio = opt_prio >= 0 ? opt_prio : (maxp + 1 < opt_ceiling ? maxp + 1 : opt_ceiling);
    if (prio > 0) { struct sched_param sp = { .sched_priority = prio }; int r = pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
        if (r) { fprintf(stderr, "qps: warning: cannot set SCHED_FIFO %d: %s (needs the priority ability above the user limit)\n", prio, strerror(r));
                 prio = orig_sp.sched_priority; } }   /* report the priority qps really has */
    else prio = orig_sp.sched_priority;

    /* output + ring (all allocation happens here, before sampling) */
    out = opt_out ? fopen(opt_out, "w") : stdout;
    if (!out) { fprintf(stderr, "qps: cannot open %s: %s\n", opt_out, strerror(errno)); return 2; }
    setvbuf(out, NULL, _IOFBF, 1 << 16);
    ring = calloc((size_t)opt_ring, sizeof *ring);
    ring_stacks = malloc((size_t)opt_ring * (size_t)opt_stack + 1);
    if (!ring || !ring_stacks) { fprintf(stderr, "qps: out of memory for the ring\n"); return 2; }
    memset(ring_stacks, 0, (size_t)opt_ring * (size_t)opt_stack);   /* touch every page now */
    for (int i = 0; i < opt_ring; i++) ring[i].stack = ring_stacks + (size_t)i * (size_t)opt_stack;
    uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    fprintf(out, "{\"type\":\"meta\",\"version\":1,\"qps\":\"%s\",\"arch\":\"" QPS_ARCH "\",\"os\":\"qnx\",\"hz\":%d,\"source\":\"procfs-%s\","
                 "\"start_ns\":%" PRIu64 ",\"start_cc\":%" PRIu64 ",\"cycles_per_sec\":%" PRIu64 ",\"stack_bytes\":%d,\"trace_event\":%d,\"sampler_prio\":%d}\n",
            QPS_VERSION, opt_hz, opt_mode == M_HOLD ? "hold" : "stop", mono_ns(), ClockCycles(), cps, opt_stack, opt_tev ? QPS_TRACE_EVENT : 0, prio);
    for (int i = 0; i < ntg; i++) emit_maps(&tg[i]);
    fflush(out);

    /* signals: quit cleanly on INT/TERM/HUP; release on fatal signals */
    struct sigaction sa; memset(&sa, 0, sizeof sa); sa.sa_handler = on_quit;
    { const int qs[] = { SIGINT, SIGTERM, SIGHUP, SIGQUIT, SIGUSR1, SIGUSR2, SIGALRM, SIGXCPU, SIGXFSZ, SIGVTALRM, SIGPROF };
      for (unsigned i = 0; i < sizeof qs / sizeof qs[0]; i++) sigaction(qs[i], &sa, NULL); }
    sa.sa_handler = on_fatal;
    { const int fsg[] = { SIGSEGV, SIGBUS, SIGFPE, SIGILL, SIGABRT, SIGSYS, SIGTRAP, SIGEMT };
      for (unsigned i = 0; i < sizeof fsg / sizeof fsg[0]; i++) sigaction(fsg[i], &sa, NULL); }
    signal(SIGPIPE, SIG_IGN);

    /* writer thread: runs at the priority qps was started with, below the sampler */
    pthread_t wth; pthread_attr_t wa; pthread_attr_init(&wa);
    pthread_attr_setinheritsched(&wa, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&wa, orig_pol); pthread_attr_setschedparam(&wa, &orig_sp);
    if (pthread_create(&wth, &wa, writer, NULL)) { fprintf(stderr, "qps: cannot start writer thread\n"); return 2; }

    /* own CPU, memory locked */
    if (opt_cpu >= 0 && ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)(1u << opt_cpu)) == -1)
        fprintf(stderr, "qps: warning: cannot pin to CPU %d: %s\n", opt_cpu, strerror(errno));
    int mlocked = mlockall(MCL_CURRENT | MCL_FUTURE) == 0;
    if (!mlocked && !opt_quiet) fprintf(stderr, "qps: note: mlockall failed (%s); continuing unlocked\n", strerror(errno));
    if (prio <= maxp && !opt_quiet)
        fprintf(stderr, "qps: note: qps runs at %d, not above the highest sampled thread (%d): busy threads above it are sampled late\n", prio, maxp);

    /* Hold mode: before holding anything, check that qps may release. Releasing a thread that is not held is
     * harmless, and it is refused (EPERM) exactly when a real release would be refused, which would leave every
     * held thread stuck. Non-root qps needs the signal ability for both SIGSTOP (hold) and SIGCONT (release). */
    if (opt_mode == M_HOLD)
        for (int i = 0; i < ntg; i++) {
            /* probe on a thread that is not stopped: releasing a thread someone else stopped would resume it */
            static int ptids[MAX_TIDS]; static procfs_status pst[MAX_TIDS];
            int pn = enum_tids(tg[i].ctlfd, ptids, pst, MAX_TIDS), pk = 0;
            while (pk < pn && pst[pk].state == STATE_STOPPED) pk++;
            if (pk >= pn) continue;
            if (t_cont(tg[i].pid, ptids[pk]) && errno == EPERM) {
                fprintf(stderr, "qps: refusing to sample pid %d (%s): qps may not release its threads (EPERM).\n"
                                "qps:   Non-root hold mode needs the signal ability for SIGSTOP and SIGCONT, e.g.\n"
                                "qps:   on -A nonroot,allow,inherit,signal:%d-%d ... (see README, non-root).\n", tg[i].pid, tg[i].comm, SIGSTOP, SIGCONT);
                writer_done = 1; pthread_join(wth, NULL);
                return 2;
            }
        }

    /* sampling loop */
    struct timespec next; clock_gettime(CLOCK_MONOTONIC, &next);
    long period = 1000000000L / opt_hz;
    unsigned seed = (unsigned)ClockCycles();
    double tstart = mono_us(), tend = opt_dur ? tstart + opt_dur * 1e6 : 1e300;
    static int tids[MAX_TIDS]; static procfs_status pre[MAX_TIDS];
    int stopped_before = 0;   /* threads stopped by someone else before sampling: not counted as left held by qps */
    for (int p = 0; p < ntg; p++) { int n = enum_tids(tg[p].ctlfd, tids, pre, MAX_TIDS);
        for (int i = 0; i < n; i++) if (pre[i].state == STATE_STOPPED) stopped_before++; }
    int nactive = ntg;
    while (!quit_sig && mono_us() < tend && nactive > 0) {
        struct timespec r0; clock_gettime(CLOCK_MONOTONIC, &r0);
        if (opt_tev) { uint64_t cc = ClockCycles();
            if (trace_logi(QPS_TRACE_EVENT, (unsigned)cc, (unsigned)(cc >> 32)) == -1) { tev_fail++; err_tev = errno; } }
        for (int p = 0; p < ntg && !quit_sig; p++) {
            target_t *t = &tg[p]; if (!t->active) continue;
            int ps = proc_state(t);
            if (ps != 1) { t->active = 0; nactive--; if (ps == 2) t->terming = 1; else t->gone = 1; continue; }
            int nt = enum_tids(t->ctlfd, tids, pre, MAX_TIDS);
            if (nt == MAX_TIDS && !warned_tids) {
                warned_tids = 1; fprintf(stderr, "qps: warning: pid %d has %d threads or more; only the first %d are sampled\n", t->pid, MAX_TIDS, MAX_TIDS); }
            if (nt == 0) { if (proc_state(t) != 1) { t->active = 0; nactive--; t->gone = 1; } continue; }
            if (opt_mode == M_STOP) sample_stop(t, p, tids, pre, nt);
            else for (int i = 0; i < nt && !quit_sig; i++) sample_hold(t, p, tids[i], &pre[i]);
            if (!t->active) nactive--;
        }
        n_rounds++;
        long step = period;
        if (opt_jitter) { seed = seed * 1103515245u + 12345u; step += (long)((seed >> 8) % (unsigned)(period / 5 + 1)) - period / 10; }
        next.tv_nsec += step; while (next.tv_nsec >= 1000000000L) { next.tv_nsec -= 1000000000L; next.tv_sec++; }
        struct timespec nowt; clock_gettime(CLOCK_MONOTONIC, &nowt);
        if (nowt.tv_sec > next.tv_sec || (nowt.tv_sec == next.tv_sec && nowt.tv_nsec > next.tv_nsec)) {
            double late = (nowt.tv_sec - next.tv_sec) * 1e6 + (nowt.tv_nsec - next.tv_nsec) / 1e3;
            if (late > late_max) late_max = late;
            bucket(lhist, late);
            next = nowt;   /* behind schedule: do not burst to catch up, and rest as long as the round took */
            long busy = (nowt.tv_sec - r0.tv_sec) * 1000000000L + (nowt.tv_nsec - r0.tv_nsec);
            if (busy > 100000000L) busy = 100000000L;
            next.tv_nsec += busy; while (next.tv_nsec >= 1000000000L) { next.tv_nsec -= 1000000000L; next.tv_sec++; }
            clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
        } else {
            clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
            bucket(lhist, 0);
        }
    }
    double el = (mono_us() - tstart) / 1e6;

    /* drain the writer */
    writer_done = 1; pthread_join(wth, NULL);
    if (out != stdout) { if (fclose(out) && !write_err) write_err = errno; } else if (fflush(out) && !write_err) write_err = errno;
    if (write_err) fprintf(stderr, "qps: ERROR: writing the output failed (%s); the file is incomplete\n", strerror(write_err));

    /* after the run: no thread of a live target may be left held by us */
    int held_after = 0, gone_targets = 0;
    for (int p = 0; p < ntg; p++) {
        target_t *t = &tg[p];
        if (proc_state(t) == 0) { gone_targets++; continue; }
        int n = enum_tids(t->ctlfd, tids, pre, MAX_TIDS);
        /* counted, not released: a thread can also be stopped by someone else (SIGSTOP, a debugger) */
        for (int i = 0; i < n; i++) if (pre[i].state == STATE_STOPPED) held_after++;
    }
    if (cont_refused_pid)
        fprintf(stderr, "qps: ERROR: releasing pid %d tid %d was refused (EPERM); sampling stopped. Check with: qps --held %d\n",
                cont_refused_pid, cont_refused_tid, cont_refused_pid);
    if (hold_refused)
        fprintf(stderr, "qps: HOLD was refused on live threads (%ld times, errno %d). Non-root qps needs the 'signal' ability\n"
                        "qps: for hold mode (see README, non-root), or run as root.\n", hold_refused, err_hold);
    long errors = e_hold + e_stat + e_greg + e_read + e_cont + e_stop + e_run;
    fprintf(stderr,
        "QPS-RESULT mode=%s hz=%d dur_s=%.1f rounds=%ld achieved_hz=%.1f targets=%d samples=%ld gone_threads=%ld errors=%ld "
        "e_hold=%ld e_stat=%ld e_greg=%ld e_read=%ld e_cont=%ld e_stop=%ld e_run=%ld e_enum=%ld "
        "errno(hold,stat,greg,read,cont,stop,run,enum)=%d,%d,%d,%d,%d,%d,%d,%d short_reads=%ld wait_timeouts=%ld ring_drops=%ld "
        "win_avg_us=%.1f win_max_us=%.1f over_max_hold=%ld max_hold_us=%d late_max_us=%.1f prio=%d maxp=%d mlocked=%d "
        "tev_fail=%ld tev_errno=%d unstable=%ld fresh=%ld hold_retry_ok=%ld page_retry=%ld startup_ms=%.1f held_after=%d stopped_before=%d gone_targets=%d quit_sig=%d write_errno=%d\n",
        opt_mode == M_HOLD ? "hold" : "stop", opt_hz, el, n_rounds, n_rounds / (el > 0 ? el : 1), ntg, n_samples, n_gone_thr, errors,
        e_hold, e_stat, e_greg, e_read, e_cont, e_stop, e_run, e_enum,
        err_hold, err_stat, err_greg, err_read, err_cont, err_stop, err_run, err_enum, n_short, w_timeouts, ring_drops,
        nwin ? win_sum / nwin : 0, win_max, over_hold, opt_max_hold_us, late_max, prio, maxp, mlocked,
        tev_fail, err_tev, n_unstable, n_fresh, n_hold_retry, n_page_retry, (tstart - t_main) / 1e3, held_after, stopped_before, gone_targets, (int)quit_sig, write_err);
    if (!opt_quiet) {
        if (e_read) { fprintf(stderr, "QPS-READFAIL-STATES"); for (int i = 0; i < 32; i++) if (rfail_state[i]) fprintf(stderr, " %s=%ld", stname(i), rfail_state[i]); fprintf(stderr, "\n"); }
        for (int i = 0; i < nrf; i++)
            fprintf(stderr, "QPS-READFAIL pid=%d tid=%d pre=%s post=%s errno=%d sp=0x%" PRIx64 " ip=0x%" PRIx64 " stkbase=0x%" PRIx64 " stksize=0x%" PRIx64 " sp_in_stack=%d flags=0x%x\n",
                    rf[i].pid, rf[i].tid, rf[i].pre >= 0 ? stname(rf[i].pre) : "-", stname(rf[i].post), rf[i].err, rf[i].sp, rf[i].ip, rf[i].stkbase, rf[i].stksize,
                    rf[i].sp >= rf[i].stkbase && rf[i].sp < rf[i].stkbase + rf[i].stksize, rf[i].tflags);
        for (int i = 0; i < nhf; i++)
            fprintf(stderr, "QPS-HOLDFAIL pid=%d tid=%d errno=%d state=%s sutime_ns=%" PRIu64 "\n", hf[i].pid, hf[i].tid, hf[i].err, stname(hf[i].state), hf[i].sutime);
        for (int i = 0; i < nus; i++)
            fprintf(stderr, "QPS-UNSTABLE pid=%d tid=%d state=%s ip=0x%" PRIx64 "->0x%" PRIx64 " sp=0x%" PRIx64 "->0x%" PRIx64 " sutime_ns=%" PRIu64 "\n",
                    us[i].pid, us[i].tid, stname(us[i].state), us[i].ip1, us[i].ip2, us[i].sp1, us[i].sp2, us[i].sutime);
        fprintf(stderr, "QPS-HIST window_us"); for (int i = 0; i < NB; i++) fprintf(stderr, " <%g:%ld", hedges[i], whist[i]); fprintf(stderr, "\n");
        fprintf(stderr, "QPS-HIST late_us"); for (int i = 0; i < NB; i++) fprintf(stderr, " <%g:%ld", hedges[i], lhist[i]); fprintf(stderr, "\n");
        for (int p = 0; p < ntg; p++)
            fprintf(stderr, "QPS-TARGET pid=%d comm=%s samples=%ld gone_threads=%ld read_fail=%ld exited=%d terming=%d\n",
                    tg[p].pid, tg[p].comm, tg[p].samples, tg[p].gone_threads, tg[p].read_fail, tg[p].gone, tg[p].terming);
    }
    if (held_after > stopped_before) return 3;   /* more stopped threads than before qps started */
    return (errors || write_err) ? 1 : 0;
}
