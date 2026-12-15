/* qd_sensor.c - demo resource manager: /dev/qd_sensor, served by a dispatch thread pool.
 * Every read() is filtered here (sensor_filter) and the heavy part is forwarded to qd_worker with MsgSend, so a
 * plain POSIX read() in the client becomes: client -> qd_sensor pool thread -> qd_worker pool thread.
 * Each handled read is logged as ground truth (format in qd_common.h).
 * usage: qd_sensor <seconds> <pool_threads> <gt_file>   (environment QD_HOLD_LOCK=1: the slow version, see io_read)
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#define THREAD_POOL_PARAM_T dispatch_context_t
#include "qd_common.h"
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/iofunc.h>
#include <sys/dispatch.h>

static resmgr_connect_funcs_t connect_funcs;
static resmgr_io_funcs_t io_funcs;
static iofunc_attr_t attr;
static int worker_coid = -1;
static int opt_hold_lock;   /* QD_HOLD_LOCK=1: keep the attribute lock for the whole read (the slow "before") */

__attribute__((noinline)) uint32_t sensor_filter(uint32_t v) {
    for (int i = 0; i < 150000; i++) v = (v >> 1) ^ (-(v & 1u) & 0xEDB88320u);   /* integer CRC-style filter */
    return v;
}

static int io_read(resmgr_context_t *ctp, io_read_t *msg, RESMGR_OCB_T *ocb) {
    uint64_t cc = ClockCycles();
    int status = iofunc_read_verify(ctp, msg, ocb, NULL);
    if (status != EOK) return status;
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) return ENOSYS;
    int g = qd_gt_open(ctp->rcvid, &ctp->info, cc);
    /* The framework calls io_read with the device's attribute lock held (lock_ocb), so the pool threads would
     * serve one read at a time. The filter and the call to qd_worker touch nothing in the attribute or OCB:
     * release the lock for them and take it back before the framework unlocks it after we return. */
    if (opt_hold_lock == 0) iofunc_attr_unlock(&attr);
    uint32_t v = sensor_filter((uint32_t)ctp->info.tid * 2654435761u);
    qd_req_t fw = { QD_MSG_WORK, 0, 40, v, (uint32_t)gettid() };
    qd_rep_t r = { 0, 0 };
    if (worker_coid != -1) MsgSend(worker_coid, &fw, sizeof fw, &r, sizeof r);
    if (opt_hold_lock == 0) iofunc_attr_lock(&attr);
    static __thread char buf[64];
    int n = snprintf(buf, sizeof buf, "sensor %08x\n", r.result ^ v);
    size_t nbytes = (size_t)n < _IO_READ_GET_NBYTES(msg) ? (size_t)n : _IO_READ_GET_NBYTES(msg);
    SETIOV(ctp->iov, buf, nbytes);
    _IO_SET_READ_NBYTES(ctp, nbytes);
    qd_gt_close(g);
    return _RESMGR_NPARTS(1);   /* the framework replies after we return; the log's reply time is before it */
}

int main(int argc, char **argv) {
    if (argc < 4) { fprintf(stderr, "usage: qd_sensor <seconds> <pool_threads> <gt_file>\n"); return 2; }
    int secs = atoi(argv[1]), n = atoi(argv[2]); if (n < 1) n = 1; if (n > 16) n = 16;
    qd_gt_init();
    const char *hl = getenv("QD_HOLD_LOCK"); opt_hold_lock = hl && *hl == '1';
    struct sched_param sp = { .sched_priority = 10 };
    pthread_setschedparam(pthread_self(), SCHED_RR, &sp);   /* pool threads inherit priority 10 */
    for (int k = 0; k < 100 && worker_coid == -1; k++) { worker_coid = name_open("qd_worker", 0); if (worker_coid == -1) usleep(50000); }
    if (worker_coid == -1) fprintf(stderr, "qd_sensor: qd_worker not found; serving without the second hop\n");

    dispatch_t *dpp = dispatch_create();
    if (!dpp) { perror("dispatch_create"); return 1; }
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &connect_funcs, _RESMGR_IO_NFUNCS, &io_funcs);
    io_funcs.read = io_read;
    iofunc_attr_init(&attr, S_IFCHR | 0666, NULL, NULL);
    resmgr_attr_t rattr; memset(&rattr, 0, sizeof rattr); rattr.nparts_max = 1; rattr.msg_max_size = 2048;
    if (resmgr_attach(dpp, &rattr, "/dev/qd_sensor", _FTYPE_ANY, 0, &connect_funcs, &io_funcs, &attr) == -1) {
        perror("resmgr_attach /dev/qd_sensor"); return 1; }

    thread_pool_attr_t pa; memset(&pa, 0, sizeof pa);
    pa.handle = dpp;
    pa.context_alloc = dispatch_context_alloc; pa.block_func = dispatch_block;
    pa.unblock_func = dispatch_unblock; pa.handler_func = dispatch_handler; pa.context_free = dispatch_context_free;
    pa.lo_water = n; pa.hi_water = n; pa.increment = 1; pa.maximum = n;
    thread_pool_t *tp = thread_pool_create(&pa, 0);
    if (!tp) { perror("thread_pool_create"); return 1; }
    if (thread_pool_start(tp) == -1) { perror("thread_pool_start"); return 1; }
    printf("QD-SENSOR pid=%d path=/dev/qd_sensor pool=%d\n", getpid(), n); fflush(stdout);
    sleep(secs);
    qd_gt_dump(argv[3]);
    printf("QD-SENSOR-DONE pid=%d reads=%d\n", getpid(), qd_ngt); fflush(stdout);
    _exit(0);
}
