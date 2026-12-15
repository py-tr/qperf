/* chains.c - accuracy target for qperf: threads that spend their time in known call chains.
 * Built -O2 -fomit-frame-pointer; the target runs a stripped copy, the host unwinds with the unstripped one.
 *   thread_a: a1 -> a2 -> a3 -> a4 (a4 spins)
 *   thread_r: rec(40) -> ... -> rec(0) -> rec_leaf (deep recursion)
 *   thread_c: cb_outer -> (function pointer) cb_inner -> cb_leaf
 *   thread_s: sig_loop spins; SIGUSR1 every 5 ms runs sig_handler -> sig_work (about 6 ms) on top of it
 * Every function does work after its call, so no call is turned into a jump (the chain stays visible).
 * usage: chains <seconds>; prints CHAINS-THREAD tid=<tid> chain=<a|r|c|s> for the checker.
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <pthread.h>
#include <signal.h>
#include <time.h>
#include <unistd.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

static volatile int stop_flag;
static volatile unsigned sink;
#define NOI __attribute__((noinline))

#ifdef QPERF_STALE   /* the stale-binary check builds this variant: every address after it moves */
NOI unsigned stale_pad(unsigned x) { for (int i = 0; i < 100; i++) x ^= x << 3; return x; }
#endif
static NOI unsigned spin(unsigned n) { unsigned x = n; for (unsigned i = 0; i < 200000; i++) x = x * 1664525u + 1013904223u; return x; }

NOI unsigned a4(unsigned x) { return spin(x) ^ 4; }
NOI unsigned a3(unsigned x) { unsigned r = a4(x + 3); sink = r; return r + 3; }
NOI unsigned a2(unsigned x) { unsigned r = a3(x + 2); sink = r; return r + 2; }
NOI unsigned a1(unsigned x) { unsigned r = a2(x + 1); sink = r; return r + 1; }

NOI unsigned rec_leaf(unsigned x) { return spin(x) ^ 7; }
NOI unsigned rec(int d, unsigned x) {
    volatile unsigned pad[4] = { x, (unsigned)d, 0, 0 };
    unsigned r = d > 0 ? rec(d - 1, x + 1) : rec_leaf(x);
    sink = r + pad[0];
    return r + pad[1];
}

NOI unsigned cb_leaf(unsigned x) { return spin(x) ^ 9; }
NOI unsigned cb_inner(unsigned x) { unsigned r = cb_leaf(x + 5); sink = r; return r + 5; }
static unsigned (*volatile cb_ptr)(unsigned) = cb_inner;
NOI unsigned cb_outer(unsigned x) { unsigned r = cb_ptr(x + 4); sink = r; return r + 4; }

NOI unsigned sig_work(unsigned x) {
    /* about 6 ms per signal at the real clock rate: enough in-handler samples to gate */
    uint64_t end = ClockCycles() + SYSPAGE_ENTRY(qtime)->cycles_per_sec * 6 / 1000;
    while (ClockCycles() < end) x = x * 69069u + 1u;
    return x;
}
NOI void sig_handler(int s) { sink = sig_work((unsigned)s) + 1; }
NOI unsigned sig_loop(unsigned x) { while (!stop_flag) x = spin(x) + 1; return x; }

static volatile int tids[4];
static void *thread_a(void *p) { (void)p; tids[0] = gettid(); unsigned x = 1; while (!stop_flag) x = a1(x); return NULL; }
static void *thread_r(void *p) { (void)p; tids[1] = gettid(); unsigned x = 2; while (!stop_flag) x = rec(40, x); return NULL; }
static void *thread_c(void *p) { (void)p; tids[2] = gettid(); unsigned x = 3; while (!stop_flag) x = cb_outer(x); return NULL; }
static volatile int sig_tid;
static void *thread_s(void *p) {
    (void)p; sig_tid = tids[3] = gettid();
    sigset_t m; sigemptyset(&m); sigaddset(&m, SIGUSR1); pthread_sigmask(SIG_UNBLOCK, &m, NULL);
    sink = sig_loop(4); return NULL;
}

int main(int argc, char **argv) {
    int secs = argc > 1 ? atoi(argv[1]) : 6;
    struct sigaction sa; memset(&sa, 0, sizeof sa); sa.sa_handler = sig_handler; sigaction(SIGUSR1, &sa, NULL);
    sigset_t m; sigemptyset(&m); sigaddset(&m, SIGUSR1); pthread_sigmask(SIG_BLOCK, &m, NULL);   /* only thread_s takes it */
    pthread_t th[4]; void *(*fn[4])(void *) = { thread_a, thread_r, thread_c, thread_s }; const char *nm = "arcs";
    for (int i = 0; i < 4; i++) pthread_create(&th[i], NULL, fn[i], NULL);
    while (!tids[0] || !tids[1] || !tids[2] || !sig_tid) usleep(1000);
    for (int i = 0; i < 4; i++) printf("CHAINS-THREAD tid=%d chain=%c\n", tids[i], nm[i]);
    printf("CHAINS-PID %d\n", getpid()); fflush(stdout);
    struct timespec ts = { 0, 5000000 }; long n = 0;
    double end = time(NULL) + secs;
    while (time(NULL) < end) { pthread_kill(th[3], SIGUSR1); n++; nanosleep(&ts, NULL); }
    stop_flag = 1;
    for (int i = 0; i < 4; i++) pthread_join(th[i], NULL);
    printf("CHAINS-RESULT signals=%ld\n", n);
    return 0;
}
