/* churn.c - test target for qps: thread churn, deep and tiny stacks, queued signals, optional exit mid-run.
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
/* usage: churn secs [exitmid_ms] [churn_slots]
 * - churn slots: threads created and joined continuously, each lives 0-3 ms
 * - deep: one thread recursing to depth 3000 (about 400 KB of stack)
 * - tiny: one thread with a 16 KB stack (a stack read from sp can cross the stack top)
 * - SIGRTMIN handler counts queued signals
 * - exitmid_ms > 0: a worker calls exit(3) after that many ms while all threads run
 * Prints CHURN-RESULT; exit 0 when every created thread was joined. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <pthread.h>
#include <signal.h>
#include <time.h>
static volatile int stop_flag;
static volatile long sigs, created, joined, deep_iters, tiny_iters, maxdepth;
static void on_rt(int s, siginfo_t *si, void *c) { (void)s; (void)si; (void)c; sigs++; }
static double mono_ms(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1e3 + t.tv_nsec / 1e6; }
static void *shortlived(void *a) { double ms = (double)((long)a % 4), s = mono_ms(); volatile double x = 0; while (mono_ms() - s < ms) x += 1; return NULL; }
static void *churner(void *a) {
    (void)a; long i = 0;
    while (!stop_flag) { pthread_t t; if (pthread_create(&t, NULL, shortlived, (void *)i++) == 0) { __sync_fetch_and_add(&created, 1); pthread_join(t, NULL); __sync_fetch_and_add(&joined, 1); } }
    return NULL;
}
__attribute__((noinline)) static long recurse(int d) {
    volatile char pad[96]; pad[0] = (char)d; if (d > maxdepth) maxdepth = d;
    if (d < 3000 && !stop_flag) return recurse(d + 1) + pad[0];
    double s = mono_ms(); volatile double x = 0; while (mono_ms() - s < 2) x += 1; return (long)x & 1;
}
static void *deep(void *a) { (void)a; while (!stop_flag) { recurse(0); deep_iters++; } return NULL; }
static void *tiny(void *a) { (void)a; volatile double x = 0; while (!stop_flag) { x += 1; tiny_iters++; } return NULL; }
static int exitmid;
static void *exiter(void *a) {
    (void)a; struct timespec ts = { exitmid / 1000, (exitmid % 1000) * 1000000L }; nanosleep(&ts, NULL);
    printf("CHURN-EXITMID pid=%d calling exit(3) with threads running created=%ld\n", getpid(), created); fflush(stdout); exit(3);
}
int main(int argc, char **argv) {
    int secs = argc > 1 ? atoi(argv[1]) : 10; exitmid = argc > 2 ? atoi(argv[2]) : 0;
    struct sigaction sa; memset(&sa, 0, sizeof sa); sa.sa_sigaction = on_rt; sa.sa_flags = SA_SIGINFO; sigaction(SIGRTMIN, &sa, NULL);
    pthread_t ch[4], dp, tn, ex; pthread_attr_t at; pthread_attr_init(&at);
    int nch = argc > 3 ? atoi(argv[3]) : 4;
    if (nch < 0) nch = 0;
    if (nch > 4) nch = 4;   /* ch[] has 4 slots */
    for (int i = 0; i < nch; i++) pthread_create(&ch[i], NULL, churner, NULL);
    pthread_attr_setstacksize(&at, 1024 * 1024); pthread_create(&dp, &at, deep, NULL);
    pthread_attr_setstacksize(&at, 16384); int tr = pthread_create(&tn, &at, tiny, NULL);
    if (exitmid) pthread_create(&ex, NULL, exiter, NULL);
    printf("CHURN-PID %d secs=%d exitmid_ms=%d tiny_create=%d\n", getpid(), secs, exitmid, tr); fflush(stdout);
    { double e = mono_ms() + secs * 1000.0; while (mono_ms() < e) usleep(10000); }   /* sleep() returns early on a signal */
    stop_flag = 1;
    for (int i = 0; i < nch; i++) pthread_join(ch[i], NULL);
    pthread_join(dp, NULL); if (tr == 0) pthread_join(tn, NULL);
    printf("CHURN-RESULT pid=%d created=%ld joined=%ld deep_iters=%ld maxdepth=%ld tiny_iters=%ld sigs_recv=%ld\n",
           getpid(), created, joined, deep_iters, maxdepth, tiny_iters, sigs);
    return created == joined ? 0 : 1;
}
