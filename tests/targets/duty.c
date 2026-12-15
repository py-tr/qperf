/* duty.c - bias-check target for qps: one thread per duty value; each thread is busy for pct % of every 10 ms
 * period (integer spin in duty_spin) and sleeps for the rest. Each thread measures its own CPU time, so the
 * true on-CPU share is known.
 * usage: duty <seconds> <SCHED_FIFO prio> <pct>[,<pct>...]
 * prints: DUTY-THREAD tid=<tid> pct=<pct> cpu_ms=<thread CPU time> wall_ms=<elapsed> share=<cpu/wall>
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

#define PERIOD_NS 10000000L
static int secs, npct, pcts[16];
static uint64_t cps;

__attribute__((noinline)) unsigned duty_spin(uint64_t until) {
    unsigned x = 1;
    while (ClockCycles() < until) for (int i = 0; i < 64; i++) x = x * 1664525u + 1013904223u;
    return x;
}

static double ts_ms(const struct timespec *t) { return t->tv_sec * 1e3 + t->tv_nsec / 1e6; }

static void *run(void *a) {
    int pct = pcts[(long)a];
    struct timespec next, w0, w1, c1; clock_gettime(CLOCK_MONOTONIC, &next); w0 = next;
    long periods = (long)secs * 1000000000L / PERIOD_NS;
    uint64_t busy = cps / 100 * (uint64_t)pct / 100;   /* pct % of 10 ms in cycles */
    unsigned acc = 0;
    for (long p = 0; p < periods; p++) {
        acc += duty_spin(ClockCycles() + busy);
        next.tv_nsec += PERIOD_NS; while (next.tv_nsec >= 1000000000L) { next.tv_nsec -= 1000000000L; next.tv_sec++; }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
    }
    clock_gettime(CLOCK_MONOTONIC, &w1); clock_gettime(CLOCK_THREAD_CPUTIME_ID, &c1);
    double wall = ts_ms(&w1) - ts_ms(&w0), cpu = ts_ms(&c1);
    printf("DUTY-THREAD tid=%d pct=%d cpu_ms=%.1f wall_ms=%.1f share=%.4f acc=%u\n", gettid(), pct, cpu, wall, cpu / wall, acc & 1);
    fflush(stdout);
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 4) { fprintf(stderr, "usage: duty <seconds> <prio> <pct>[,<pct>...]\n"); return 2; }
    secs = atoi(argv[1]); int prio = atoi(argv[2]);
    for (char *t = strtok(argv[3], ","); t && npct < 16; t = strtok(NULL, ",")) pcts[npct++] = atoi(t);
    cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    pthread_t th[16];
    for (long k = 0; k < npct; k++) {
        pthread_attr_t at; pthread_attr_init(&at); pthread_attr_setinheritsched(&at, PTHREAD_EXPLICIT_SCHED);
        pthread_attr_setschedpolicy(&at, SCHED_FIFO); struct sched_param sp = { .sched_priority = prio }; pthread_attr_setschedparam(&at, &sp);
        if (pthread_create(&th[k], &at, run, (void *)k)) { perror("pthread_create"); return 1; }
    }
    printf("DUTY-PID %d threads=%d prio=%d\n", getpid(), npct, prio); fflush(stdout);
    for (int k = 0; k < npct; k++) pthread_join(th[k], NULL);
    return 0;
}
