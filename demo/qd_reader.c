/* qd_reader.c - demo client that knows nothing about QNX messages: threads open /dev/qd_sensor and call read()
 * in a loop (plain POSIX). qperf follows each read() into the resource-manager thread that served it.
 * usage: qd_reader <seconds> <prio[,prio...]>
 * Copyright 2026 the qperf authors. SPDX-License-Identifier: Apache-2.0 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <time.h>
#include <pthread.h>
#include <sched.h>

static volatile int stop_flag;
static long reads[16];

__attribute__((noinline)) unsigned reader_parse(const char *s, size_t n) {   /* a little work of our own per read */
    unsigned h = 2166136261u;
    for (int k = 0; k < 2000; k++) for (size_t i = 0; i < n; i++) h = (h ^ (unsigned char)s[i]) * 16777619u;
    return h;
}

static void *run(void *a) {
    long k = (long)a; char buf[64]; unsigned acc = 0;
    int fd = open("/dev/qd_sensor", O_RDONLY);
    if (fd == -1) { perror("open /dev/qd_sensor"); return NULL; }
    while (!stop_flag) {
        ssize_t n = read(fd, buf, sizeof buf);
        if (n <= 0) { perror("read"); break; }
        acc += reader_parse(buf, (size_t)n);
        reads[k]++;
    }
    close(fd);
    return (void *)(unsigned long)(acc & 1);
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: qd_reader <seconds> <prio[,prio...]>\n"); return 2; }
    int secs = atoi(argv[1]), n = 0, prios[16];
    for (char *t = strtok(argv[2], ","); t && n < 16; t = strtok(NULL, ",")) prios[n++] = atoi(t);
    for (int i = 0; i < 100 && access("/dev/qd_sensor", F_OK) != 0; i++) usleep(50000);
    pthread_t th[16];
    for (long k = 0; k < n; k++) {
        pthread_attr_t at; pthread_attr_init(&at); pthread_attr_setinheritsched(&at, PTHREAD_EXPLICIT_SCHED);
        pthread_attr_setschedpolicy(&at, SCHED_RR); struct sched_param p = { .sched_priority = prios[k] };
        pthread_attr_setschedparam(&at, &p);
        if (pthread_create(&th[k], &at, run, (void *)k) != 0) { perror("pthread_create"); return 1; }
    }
    printf("QD-READER pid=%d threads=%d\n", getpid(), n); fflush(stdout);
    struct timespec end; clock_gettime(CLOCK_MONOTONIC, &end); end.tv_sec += secs;
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &end, NULL) != 0) ;
    stop_flag = 1;
    long tot = 0;
    for (int k = 0; k < n; k++) { pthread_join(th[k], NULL); tot += reads[k]; }
    printf("QD-READER-DONE pid=%d reads=%ld\n", getpid(), tot); fflush(stdout);
    return 0;
}
