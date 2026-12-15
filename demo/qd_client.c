/* qd_client.c - demo chain, first hop: client threads that send requests to qd_gateway in a loop.
 * usage: qd_client <seconds> <prio[,prio...]> [units]
 *   one client thread per priority in the list; each request asks for `units` of work (default 50)
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include "qd_common.h"
#include <unistd.h>
#include <time.h>

static int coid; static uint32_t units = 50; static volatile int stop_flag;
static long sends[16];

__attribute__((noinline)) uint32_t client_prepare(uint32_t s) { for (int i = 0; i < 5000; i++) s = s * 1664525u + 1013904223u; return s; }

static void *run(void *a) {
    long k = (long)a; uint32_t seq = 0;
    while (!stop_flag) {
        qd_req_t q = { QD_MSG_WORK, 0, units + (client_prepare(seq) & 7), seq++, (uint32_t)gettid() };
        qd_rep_t r;
        if (MsgSend(coid, &q, sizeof q, &r, sizeof r) == -1) { perror("MsgSend qd_gateway"); break; }
        sends[k]++;
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: qd_client <seconds> <prio[,prio...]> [units]\n"); return 2; }
    int secs = atoi(argv[1]); if (argc > 3) units = (uint32_t)atoi(argv[3]);
    coid = -1;
    for (int k = 0; k < 100 && coid == -1; k++) { coid = name_open("qd_gateway", 0); if (coid == -1) usleep(50000); }
    if (coid == -1) { perror("name_open qd_gateway"); return 1; }
    int prios[16], n = 0;
    for (char *t = strtok(argv[2], ","); t && n < 16; t = strtok(NULL, ",")) prios[n++] = atoi(t);
    pthread_t th[16];
    for (int k = 0; k < n; k++) qd_spawn(1, prios[k], run, &th[k], k);
    printf("QD-CLIENT pid=%d threads=%d units=%u\n", getpid(), n, units); fflush(stdout);
    struct timespec end; clock_gettime(CLOCK_MONOTONIC, &end); end.tv_sec += secs;
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &end, NULL) != 0) ;
    stop_flag = 1;
    long tot = 0;
    for (int k = 0; k < n; k++) pthread_join(th[k], NULL);
    for (int k = 0; k < 16; k++) tot += sends[k];
    printf("QD-CLIENT-DONE pid=%d sends=%ld\n", getpid(), tot); fflush(stdout);
    return 0;
}
