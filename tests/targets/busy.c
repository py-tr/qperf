/* busy.c - test target for qps: N worker threads with a known call chain (busy_top -> busy_mid -> busy_leaf),
 * integer work only, plus one thread that sleeps in a loop. Exits 0 after S seconds.
 * usage: busy <threads> <seconds>
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include <stdio.h>
#include <stdlib.h>
#include <pthread.h>
#include <unistd.h>
#include <time.h>

static volatile int stop_flag;
static unsigned long counts[64];

__attribute__((noinline)) unsigned busy_leaf(unsigned x) { for (int i = 0; i < 2000; i++) x = x * 1664525u + 1013904223u; return x; }
__attribute__((noinline)) unsigned busy_mid(unsigned x) { unsigned a[32]; for (int i = 0; i < 32; i++) a[i] = x ^ (unsigned)i; return busy_leaf(a[x & 31]); }
__attribute__((noinline)) unsigned busy_top(unsigned x) { return busy_mid(x + 7); }

static void *worker(void *arg) {
    long id = (long)arg; unsigned acc = (unsigned)id;
    while (!stop_flag) { acc = busy_top(acc); counts[id]++; }
    return (void *)(unsigned long)(acc & 1);
}
static void *sleeper(void *arg) {
    (void)arg; struct timespec ts = { 0, 5000000 };
    while (!stop_flag) nanosleep(&ts, NULL);
    return NULL;
}

static double mono_s(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec / 1e9; }

int main(int argc, char **argv) {
    int n = argc > 1 ? atoi(argv[1]) : 2, secs = argc > 2 ? atoi(argv[2]) : 10;
    if (n < 1) n = 1;
    if (n > 64) n = 64;
    pthread_t th[64], sl;
    for (long i = 0; i < n; i++) pthread_create(&th[i], NULL, worker, (void *)i);
    pthread_create(&sl, NULL, sleeper, NULL);
    printf("BUSY-PID %d threads=%d secs=%d\n", getpid(), n, secs); fflush(stdout);
    double end = mono_s() + secs;
    while (mono_s() < end) usleep(20000);   /* sleep() can return early on a signal */
    stop_flag = 1;
    unsigned long tot = 0;
    for (int i = 0; i < n; i++) { pthread_join(th[i], NULL); tot += counts[i]; }
    pthread_join(sl, NULL);
    printf("BUSY-RESULT pid=%d threads=%d secs=%d work=%lu\n", getpid(), n, secs, tot);
    return 0;
}
