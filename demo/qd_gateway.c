/* qd_gateway.c - demo chain, middle hop: a pool of server threads attached to "qd_gateway". Each request is
 * checked (gateway_check), forwarded to qd_worker with MsgSend (the gateway thread is then REPLY-blocked on the
 * worker), and the answer is packed (gateway_pack) before the reply.
 * usage: qd_gateway <seconds> <pool_threads> <gt_file>
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include "qd_common.h"
#include <unistd.h>
#include <fcntl.h>

static name_attach_t *att;

__attribute__((noinline)) uint32_t gateway_check(uint32_t v) { for (int i = 0; i < 200000; i++) v ^= v << 7, v ^= v >> 9; return v; }
__attribute__((noinline)) uint32_t gateway_pack(uint32_t v) { for (int i = 0; i < 100000; i++) v = v * 69069u + 1u; return v; }

static void *serve(void *a) {
    (void)a;
    int coid = -1;
    for (int k = 0; k < 100 && coid == -1; k++) { coid = name_open("qd_worker", 0); if (coid == -1) usleep(50000); }
    if (coid == -1) { perror("name_open qd_worker"); return NULL; }
    for (;;) {
        qd_msg_t m; struct _msg_info info; uint64_t cc;
        int rcvid = qd_receive(att->chid, &m, &info, &cc);
        if (rcvid == -1) break;
        int g = qd_gt_open(rcvid, &info, cc);
        qd_req_t fw = m.req; fw.client_tid = (uint32_t)gettid();
        fw.units = m.req.units + (gateway_check(m.req.seq) & 1);
        qd_rep_t r;
        if (MsgSend(coid, &fw, sizeof fw, &r, sizeof r) == -1) { qd_gt_close(g); MsgError(rcvid, errno); continue; }
        r.result = gateway_pack(r.result);
        qd_gt_close(g);
        MsgReply(rcvid, EOK, &r, sizeof r);
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 4) { fprintf(stderr, "usage: qd_gateway <seconds> <pool_threads> <gt_file>\n"); return 2; }
    int secs = atoi(argv[1]), n = atoi(argv[2]); if (n < 1) n = 1; if (n > 16) n = 16;
    qd_gt_init();
    att = name_attach(NULL, "qd_gateway", 0);
    if (!att) { perror("name_attach qd_gateway"); return 1; }
    pthread_t th[16]; qd_spawn(n, 10, serve, th, 0);
    printf("QD-GATEWAY pid=%d chid=%d pool=%d\n", getpid(), att->chid, n); fflush(stdout);
    sleep(secs);
    qd_gt_dump(argv[3]);
    printf("QD-GATEWAY-DONE pid=%d messages=%d\n", getpid(), qd_ngt); fflush(stdout);
    _exit(0);
}
