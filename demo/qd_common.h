/* qd_common.h - shared parts of the qperf demo chain (qd_client -> qd_gateway -> qd_worker).
 * Each server keeps its own log of every message it handled (ground truth for the join check):
 *   GT <server_pid> <server_tid> <rcvid> <client_pid> <client_tid> <msg_prio> <prio_at_receive> <prio_before_reply>
 *      <cc_receive> <cc_reply>
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#ifndef QD_COMMON_H
#define QD_COMMON_H
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <pthread.h>
#include <sched.h>
#include <sys/neutrino.h>
#include <sys/iomsg.h>
#include <sys/dispatch.h>

#define QD_MSG_WORK 0x5100      /* our request type, above the _IO_* range */

typedef struct { uint16_t type; uint16_t pad; uint32_t units; uint32_t seq; uint32_t client_tid; } qd_req_t;
typedef struct { uint32_t result; uint32_t pad; } qd_rep_t;
typedef union { uint16_t type; struct _pulse pulse; qd_req_t req; char raw[64]; } qd_msg_t;

typedef struct { uint64_t cc_rcv, cc_rep; int rcvid, stid, cpid, ctid, mprio, prio_rcv, prio_rep; } qd_gt_t;

#define QD_MAXGT 400000
static qd_gt_t *qd_gt; static volatile int qd_ngt;

static inline int qd_curprio(void) { struct sched_param sp; int pol; pthread_getschedparam(pthread_self(), &pol, &sp); return sp.sched_curpriority; }

static inline void qd_gt_init(void) { qd_gt = calloc(QD_MAXGT, sizeof *qd_gt); if (!qd_gt) { perror("calloc"); exit(1); } }
static inline int qd_gt_open(int rcvid, const struct _msg_info *info, uint64_t cc) {
    int i = __sync_fetch_and_add(&qd_ngt, 1);
    if (i >= QD_MAXGT) return -1;
    qd_gt_t *g = &qd_gt[i];
    g->cc_rcv = cc; g->rcvid = rcvid; g->stid = gettid(); g->cpid = info->pid; g->ctid = info->tid;
    g->mprio = info->priority; g->prio_rcv = qd_curprio();
    return i;
}
static inline void qd_gt_close(int i) { if (i >= 0) { qd_gt[i].prio_rep = qd_curprio(); qd_gt[i].cc_rep = ClockCycles(); } }
static inline void qd_gt_dump(const char *path) {
    FILE *f = fopen(path, "w"); if (!f) { perror(path); return; }
    int n = qd_ngt < QD_MAXGT ? qd_ngt : QD_MAXGT;
    for (int i = 0; i < n; i++) { qd_gt_t *g = &qd_gt[i];
        fprintf(f, "GT %d %d %d %d %d %d %d %d %llu %llu\n", getpid(), g->stid, g->rcvid, g->cpid, g->ctid, g->mprio, g->prio_rcv, g->prio_rep,
                (unsigned long long)g->cc_rcv, (unsigned long long)g->cc_rep); }
    fclose(f);
}

/* Start `n` threads running fn at SCHED_RR priority prio; thread k gets the argument base + k. */
static inline void qd_spawn(int n, int prio, void *(*fn)(void *), pthread_t *th, long base) {
    for (long k = 0; k < n; k++) {
        pthread_attr_t at; pthread_attr_init(&at); pthread_attr_setinheritsched(&at, PTHREAD_EXPLICIT_SCHED);
        pthread_attr_setschedpolicy(&at, SCHED_RR); struct sched_param p = { .sched_priority = prio }; pthread_attr_setschedparam(&at, &p);
        if (pthread_create(&th[k], &at, fn, (void *)(base + k)) != 0) { perror("pthread_create"); exit(1); }
    }
}

/* Receive loop helper: handles name_open connects and disconnect pulses; returns rcvid of a QD_MSG_WORK request. */
static inline int qd_receive(int chid, qd_msg_t *m, struct _msg_info *info, uint64_t *cc) {
    for (;;) {
        int rcvid = MsgReceive(chid, m, sizeof *m, info);
        *cc = ClockCycles();
        if (rcvid == -1) return -1;
        if (rcvid == 0) {   /* pulse */
            if (m->pulse.code == _PULSE_CODE_DISCONNECT) ConnectDetach(m->pulse.scoid);
            continue;
        }
        if (m->type == _IO_CONNECT) { MsgReply(rcvid, EOK, NULL, 0); continue; }   /* name_open() */
        if (m->type > _IO_BASE && m->type <= _IO_MAX) { MsgError(rcvid, ENOSYS); continue; }
        if (m->type != QD_MSG_WORK) { MsgError(rcvid, EINVAL); continue; }
        if (info->msglen < sizeof(qd_req_t)) { MsgError(rcvid, EBADMSG); continue; }   /* too short to read */
        return rcvid;
    }
}
#endif
