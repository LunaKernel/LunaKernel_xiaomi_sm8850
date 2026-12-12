// SPDX-License-Identifier: GPL-2.0-only
// 只读查找与本进程 VMA。首次 ENOENT 不等于一次特定内核调用。
enum path_probe { FIRST, REPEAT, HIT, SPLIT, TEARDOWN, PATH_COUNT };
static const char *const path_names[] = {
    "lookup_first", "lookup_repeat", "lookup_hit", "vma_split_merge", "vma_teardown"
};
static char missing[128][32];

static void path_work(enum path_probe test)
{
    struct stat st;
    if (test == SPLIT) extra_run(X_VMA);
    else if (test == TEARDOWN) extra_finish(X_VMA);
    else for (unsigned i = 0; i < COUNT(missing); ++i) {
        if (test == HIT) CHECK(!fstatat(leaf_dir, "linker64", &st, 0));
        else CHECK(fstatat(leaf_dir, missing[i], &st, 0) == -1 && errno == ENOENT);
    }
}

static void path_measure(int cpu, int round, enum path_probe test)
{
    unsigned n = test == TEARDOWN ? 1 : test == SPLIT ? extra_cases[X_VMA].n : COUNT(missing);
    if (test == SPLIT || test == TEARDOWN) extra_prepare(X_VMA);
    if (test == HIT) path_work(HIT);
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    int before = freq(cpu);
    struct rusage a, b;
    CHECK(!getrusage(RUSAGE_THREAD, &a));
    uint64_t thread = now(CLOCK_THREAD_CPUTIME_ID), wall = now(CLOCK_MONOTONIC_RAW);
    path_work(test);
    wall = now(CLOCK_MONOTONIC_RAW) - wall;
    thread = now(CLOCK_THREAD_CPUTIME_ID) - thread;
    CHECK(!getrusage(RUSAGE_THREAD, &b) && sched_getcpu() == cpu);
    int after = freq(cpu);
    if (test == SPLIT) extra_finish(X_VMA);
    printf("%d,%d,%s,%u,%llu,%llu,%d,%d,%ld,%ld,%ld,%ld,%d,1\n",
           round, cpu, path_names[test], n, (unsigned long long)wall, (unsigned long long)thread,
           before, after, b.ru_minflt-a.ru_minflt, b.ru_nivcsw-a.ru_nivcsw,
           b.ru_majflt-a.ru_majflt, b.ru_nvcsw-a.ru_nvcsw, priority);
}

int path_diagnostics(void)
{
    leaf_dir = open("/system/bin", O_PATH | O_DIRECTORY | O_CLOEXEC);
    CHECK(leaf_dir >= 0);
    puts("round,cpu,test,n,wall_ns,thread_ns,khz_before,khz_after,minflt,involuntary,majflt,voluntary,nice,supported");
    // 首查和复查使用同一组名字，成对轮换；进程退出不清缓存、不创建文件。
    const enum path_probe blocks[] = {FIRST, HIT, SPLIT, TEARDOWN};
    for (int round = 0; round < 12; ++round) {
        for (int side = 0; side < 2; ++side) {
            int cpu = ((round + side) & 1) ? 7 : 4;
            pin(cpu);
            run(CONTROL, 7000000);
            unsigned long long tag = now(CLOCK_MONOTONIC_RAW);
            for (unsigned i = 0; i < COUNT(missing); ++i)
                CHECK(snprintf(missing[i], sizeof(missing[i]), ".mi17-%016llx-%02x", tag, i) == 25);
            for (unsigned i = 0; i < COUNT(blocks); ++i) {
                enum path_probe test = blocks[(round + i) % COUNT(blocks)];
                path_measure(cpu, round, test);
                if (test == FIRST) path_measure(cpu, round, REPEAT);
            }
        }
    }
    CHECK(!close(leaf_dir));
    return 0;
}
