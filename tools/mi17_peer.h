// SPDX-License-Identifier: GPL-2.0-only
// 独立的双端 futex 诊断；不发送 Binder 事务，不改 v2/diag 协议。
enum { TRIPS = 384 };
struct peer_cost { int cpu, before, after; uint64_t ns; };

static void *peer_probe_worker(void *arg)
{
    struct peer_cost *p = arg;
    pin(p->cpu);
    CHECK(getpriority(PRIO_PROCESS, 0) == priority);
    p->before = freq(p->cpu);
    atomic_store(&peer_ready, 1);
    uint64_t start = now(CLOCK_THREAD_CPUTIME_ID);
    for (unsigned i = 0; i < TRIPS; ++i) {
        await_turn(1);
        notify(0);
    }
    p->ns = now(CLOCK_THREAD_CPUTIME_ID) - start;
    // 最后一次唤醒也计入对端 CPU；等调用方停表后才读频率、退出。
    await_turn(2);
    CHECK(sched_getcpu() == p->cpu && getpriority(PRIO_PROCESS, 0) == priority);
    p->after = freq(p->cpu);
    return NULL;
}

static void peer_probe_measure(int cpu, int round, int cross)
{
    struct peer_cost p = {.cpu = cross ? 11 - cpu : (cpu == 4 ? 5 : 6)};
    uint64_t latency[TRIPS] = {0};
    struct rusage a, b;
    pthread_t worker;
    atomic_store(&turn, 0);
    atomic_store(&peer_ready, 0);
    CHECK(!pthread_create(&worker, NULL, peer_probe_worker, &p));
    int before = freq(cpu);
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    while (!atomic_load(&peer_ready)) sched_yield();
    CHECK(!getrusage(RUSAGE_THREAD, &a));
    uint64_t caller = now(CLOCK_THREAD_CPUTIME_ID), wall = now(CLOCK_MONOTONIC_RAW);
    for (unsigned i = 0; i < TRIPS; ++i) {
        uint64_t at = now(CLOCK_MONOTONIC_RAW);
        notify(1);
        await_turn(0);
        latency[i] = now(CLOCK_MONOTONIC_RAW) - at;
    }
    wall = now(CLOCK_MONOTONIC_RAW) - wall;
    caller = now(CLOCK_THREAD_CPUTIME_ID) - caller;
    CHECK(!getrusage(RUSAGE_THREAD, &b));
    notify(2);
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    int after = freq(cpu);
    CHECK(!pthread_join(worker, NULL));
    qsort(latency, TRIPS, sizeof(*latency), order_ns);
    printf("%d,%d,%s,%d,%llu,%llu,%d,%d,%ld,%ld,%ld,%ld,%d,%llu,%llu,1,%d,%llu,%d,%d\n",
           round, cpu, cases[cross ? CROSS : FUTEX].name, TRIPS,
           (unsigned long long)wall, (unsigned long long)caller, before, after,
           b.ru_minflt-a.ru_minflt, b.ru_nivcsw-a.ru_nivcsw,
           b.ru_majflt-a.ru_majflt, b.ru_nvcsw-a.ru_nvcsw, priority,
           (unsigned long long)latency[(TRIPS * 95 - 1) / 100],
           (unsigned long long)latency[(TRIPS * 99 - 1) / 100],
           p.cpu, (unsigned long long)p.ns, p.before, p.after);
}

int peer_diagnostics(void)
{
    puts("round,cpu,test,n,wall_ns,thread_ns,khz_before,khz_after,minflt,involuntary,majflt,voluntary,nice,p95_ns,p99_ns,supported,peer_cpu,peer_ns,peer_khz_before,peer_khz_after");
    for (int round = 0; round <= 11; ++round) {
        for (int side = 0; side < 2; ++side) {
            int cpu = ((round + side) & 1) ? 7 : 4;
            pin(cpu);
            run(CONTROL, 7000000);
            peer_probe_measure(cpu, round, 0);
            peer_probe_measure(cpu, round, 1);
        }
    }
    return 0;
}
