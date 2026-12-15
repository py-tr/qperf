/* qd_worker.c - demo chain, last hop: a pool of server threads attached to the name "qd_worker".
 * Each request costs `units` of integer work in worker_compute().
 * usage: qd_worker <seconds> <pool_threads> <gt_file>
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include "qd_common.h"
#include <unistd.h>

static name_attach_t *att;

__attribute__((noinline)) uint32_t worker_compute(uint32_t units) {
    uint32_t x = units;
    for (uint32_t i = 0; i < units * 40000u; i++) x = x * 1103515245u + 12345u;
    return x;
}

static void *serve(void *a) {
    (void)a;
    for (;;) {
        qd_msg_t m; struct _msg_info info; uint64_t cc;
        int rcvid = qd_receive(att->chid, &m, &info, &cc);
        if (rcvid == -1) break;
        int g = qd_gt_open(rcvid, &info, cc);
        qd_rep_t r = { worker_compute(m.req.units > 1000 ? 1000 : m.req.units), 0 };   /* bounded work per request */
        qd_gt_close(g);
        MsgReply(rcvid, EOK, &r, sizeof r);
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 4) { fprintf(stderr, "usage: qd_worker <seconds> <pool_threads> <gt_file>\n"); return 2; }
    int secs = atoi(argv[1]), n = atoi(argv[2]); if (n < 1) n = 1; if (n > 16) n = 16;
    qd_gt_init();
    att = name_attach(NULL, "qd_worker", 0);
    if (!att) { perror("name_attach qd_worker"); return 1; }
    pthread_t th[16]; qd_spawn(n, 10, serve, th, 0);
    printf("QD-WORKER pid=%d chid=%d pool=%d\n", getpid(), att->chid, n); fflush(stdout);
    sleep(secs);
    qd_gt_dump(argv[3]);
    printf("QD-WORKER-DONE pid=%d messages=%d\n", getpid(), qd_ngt); fflush(stdout);
    _exit(0);
}
