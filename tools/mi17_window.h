// SPDX-License-Identifier: GPL-2.0-only
// 独立定频协议：同一进程中区分逐笔计时开销与延长窗口的影响。
enum method { TRACE128, COUNT128, TIMED, GETTID_CONTROL };
enum { WINDOW_MS = 300 };

static void window_batch(int cpu, int round, int full, enum method method)
{
    static const char *names[] = {"trace", "count", "timed", "gettid"};
    enum test test = full ? PING4 : PING;
    struct rusage start, end;
    uint64_t latency[128], prev = 0, wall, p95 = 0, p99 = 0;
    unsigned n = 0;
    if (method != GETTID_CONTROL) run(CONTROL, 6500000);
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    int khz = freq(cpu);
    CHECK(!getrusage(RUSAGE_THREAD, &start));
    uint64_t c = now(CLOCK_THREAD_CPUTIME_ID), t = now(CLOCK_MONOTONIC_RAW);
    if (method == GETTID_CONTROL) {
        n = 140000;
        run(TID, n);
        wall = now(CLOCK_MONOTONIC_RAW) - t;
    } else if (method == TRACE128) {
        n = COUNT(latency);
        for (unsigned i = 0; i < n; i++) {
            uint64_t at = now(CLOCK_MONOTONIC_RAW);
            run(test, 1);
            latency[i] = now(CLOCK_MONOTONIC_RAW) - at;
        }
        wall = now(CLOCK_MONOTONIC_RAW) - t;
    } else {
        // 两臂同样每 8 次完整归还缓冲后读钟；保留最后一组及实际越界时间。
        wall = 0;
        do {
            prev = wall;
            run(test, 8);
            n += 8;
            wall = now(CLOCK_MONOTONIC_RAW) - t;
        } while (method == TIMED ? wall < WINDOW_MS * 1000000ULL : n < 128);
    }
    c = now(CLOCK_THREAD_CPUTIME_ID) - c;
    CHECK(!getrusage(RUSAGE_THREAD, &end) && sched_getcpu() == cpu);
    int after = freq(cpu), nice = getpriority(PRIO_PROCESS, 0);
    CHECK(nice == priority);
    if (method == TRACE128) {
        qsort(latency, n, sizeof(*latency), order_ns);
        p95 = latency[(n * 95 - 1) / 100];
        p99 = latency[(n * 99 - 1) / 100];
    }
    printf("%d,%d,%s%s,%u,%llu,%llu,%d,%d,%ld,%ld,%ld,%ld,%d,%llu,%llu,1,%llu,%d\n",
           round, cpu, names[method], full ? "_4k" : "", n, (unsigned long long)wall,
           (unsigned long long)c, khz, after, end.ru_minflt-start.ru_minflt,
           end.ru_nivcsw-start.ru_nivcsw, end.ru_majflt-start.ru_majflt, end.ru_nvcsw-start.ru_nvcsw,
           nice, (unsigned long long)p95, (unsigned long long)p99, (unsigned long long)prev, WINDOW_MS);
}

int ping_windows(void)
{
    puts("round,cpu,test,n,wall_ns,thread_ns,khz_before,khz_after,minflt,involuntary,majflt,voluntary,nice,p95_ns,p99_ns,supported,prev_ns,window_ms");
    // 0 轮预热。其后每两轮反转核、载荷和方法的顺序，各对轮换起点。
    for (int r = 0; r <= 10; r++) {
        int pair = r ? (r - 1) / 2 : 0, reverse = r && !(r & 1);
        for (int i = 0; i < 2; i++) {
            int side = i ^ (pair & 1) ^ reverse, cpu = side ? 7 : 4;
            pin(cpu);
            window_batch(cpu, r, 0, GETTID_CONTROL);
            for (int j = 0; j < 2; j++) {
                int full = j ^ side ^ ((pair >> 1) & 1) ^ reverse;
                for (int k = 0; k < 3; k++)
                    window_batch(cpu, r, full, (pair + side + full + (reverse ? 2-k : k)) % 3);
            }
        }
    }
    return 0;
}
