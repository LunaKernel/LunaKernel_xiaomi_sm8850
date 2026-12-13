// SPDX-License-Identifier: GPL-2.0-only
// 同版 A/A 校准。历史、覆盖和计时各自固定；不声称能清空任何一级缓存。
enum { STEPS = 524288, WARM_OPS = 6500000, CHUNK = 8192, ARMS = 6, ROUNDS = 6 };
enum target { LOOKUP, PING_SHORT, WRAPPED, DIRECT };
enum primer { NONE, COMPUTE, SWEEP, WARM };
static const char *const target_name[] = {"lookup", "ping", "gettid", "svc"};
static const char *const primer_name[] = {"none", "compute", "sweep", "warm"};
static uint32_t *history[2], *cover;
static char names[128][32];

struct timing { uint64_t start, end, thread, ping_end; unsigned sp_mod64; };
struct trial {
    unsigned round, cpu, slot, task, kib, prime, n, before, after;
    uint64_t steps, begin, lap_end, history_end, prime_end;
    struct timing first, repeat;
    long minor, major, voluntary, involuntary;
};
static struct trial samples[(ROUNDS + 1) * 2 * (2 + 2 * ARMS)];
static unsigned used;

// 每个 64 B 槽恰好访问一次才回到起点。覆盖环独立分配，不复用任一历史环。
static uint32_t *ring(unsigned slots, uint32_t seed)
{
    uint32_t *p = mmap(NULL, slots * 64, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    CHECK(p != MAP_FAILED);
    p[0] = 0;
    for (unsigned i = 1; i < slots; ++i) {
        unsigned j = (uint64_t)extra_rand(&seed) * i >> 32;
        p[16*i] = p[16*j];
        p[16*j] = 16*i;
    }
    return p;
}

static void chase(const uint32_t *p, unsigned steps)
{
    uint32_t at = 0;
    for (unsigned i = 0; i < steps; ++i) at = p[at];
    CHECK(at == 0);
}

static __attribute__((noinline)) void timed(struct timing *t, enum target task, unsigned n)
{
    struct stat st;
    if (task >= WRAPPED) {
        // 仅记本计时函数栈的行内偏移，不采集地址，也不假定它就是内核栈偏移。
        uintptr_t sp;
        __asm__ volatile("mov %0, sp" : "=r"(sp));
        t->sp_mod64 = sp & 63;
    }
    uint64_t start = now(CLOCK_THREAD_CPUTIME_ID);
    t->start = now(CLOCK_MONOTONIC_RAW);
    if (task == LOOKUP) {
        for (unsigned i = 0; i < n; ++i)
            CHECK(fstatat(leaf_dir, names[i], &st, 0) == -1 && errno == ENOENT);
    } else if (task == PING_SHORT) {
        ping(0);
        t->ping_end = now(CLOCK_MONOTONIC_RAW);
        for (unsigned i = 1; i < n; ++i) ping(0);
    } else if (task == WRAPPED) {
        for (unsigned i = 0; i < n; ++i) CHECK(syscall(SYS_gettid) > 0);
    } else {
        // 相同的无参数 gettid，独立于 musl 的可变参数包装。两条路径都检查返回值。
        for (unsigned i = 0; i < n; ++i) {
            register long nr __asm__("x8") = SYS_gettid;
            register long result __asm__("x0");
            __asm__ volatile("svc #0" : "=r"(result) : "r"(nr) : "memory", "cc");
            CHECK(result > 0);
        }
    }
    t->end = now(CLOCK_MONOTONIC_RAW);
    t->thread = now(CLOCK_THREAD_CPUTIME_ID) - start;
}

static void condition_cell(int cpu, unsigned r, unsigned slot, enum target task, unsigned arm)
{
    CHECK(used < COUNT(samples));
    struct trial *v = &samples[used++];
    v->round = r; v->cpu = cpu; v->slot = slot; v->task = task;
    v->n = task >= WRAPPED ? 140000 : 128;
    v->kib = task >= WRAPPED ? 0 : (arm < 3 ? 4096 : 32768);
    v->prime = task >= WRAPPED ? WARM : arm % 3;
    if (task == LOOKUP) {
        unsigned long long tag = now(CLOCK_MONOTONIC_RAW);
        for (unsigned i = 0; i < COUNT(names); ++i)
            CHECK(snprintf(names[i], sizeof(names[i]), ".mi17-%016llx-%02x", tag, i) == 25);
    }
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    v->before = freq(cpu);
    struct rusage a, b;
    CHECK(!getrusage(RUSAGE_THREAD, &a));
    v->begin = now(CLOCK_MONOTONIC_RAW);
    if (v->kib) {
        // 同为 524288 步。4 MiB 先记第一圈再走七圈；32 MiB 只有一圈。
        unsigned lap = v->kib * 16;
        const uint32_t *p = history[arm / 3];
        chase(p, lap);
        v->lap_end = now(CLOCK_MONOTONIC_RAW);
        if (lap < STEPS) chase(p, STEPS - lap);
        v->history_end = lap < STEPS ? now(CLOCK_MONOTONIC_RAW) : v->lap_end;
    } else {
        v->lap_end = v->history_end = v->begin;
    }
    if (v->prime == SWEEP) {
        v->steps = STEPS;
        chase(cover, STEPS);
    } else if (v->prime == COMPUTE) {
        // 近似快速状态下一圈 32 MiB 的时长；保留实际时长，不能假定慢启动也等时。
        uint64_t until = v->history_end + (cpu == 4 ? 64000000u : 47000000u);
        do {
            run(CONTROL, CHUNK);
            v->steps += CHUNK;
        } while (now(CLOCK_MONOTONIC_RAW) < until);
    } else if (v->prime == WARM) {
        v->steps = WARM_OPS;
        run(CONTROL, WARM_OPS);
    }
    v->prime_end = v->prime == NONE ? v->history_end : now(CLOCK_MONOTONIC_RAW);
    // 间隙只读钟。频率、调度、输出和命名都不夹在预处理、首查、复查之间。
    timed(&v->first, task, v->n);
    if (task == LOOKUP) timed(&v->repeat, task, v->n);
    CHECK(!getrusage(RUSAGE_THREAD, &b));
    v->after = freq(cpu);
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    v->minor = b.ru_minflt - a.ru_minflt;
    v->major = b.ru_majflt - a.ru_majflt;
    v->voluntary = b.ru_nvcsw - a.ru_nvcsw;
    v->involuntary = b.ru_nivcsw - a.ru_nivcsw;
}

int condition_diagnostics(void)
{
    leaf_dir = open("/system/bin", O_PATH | O_DIRECTORY | O_CLOEXEC);
    binder = open("/dev/binder", O_RDWR | O_CLOEXEC);
    CHECK(leaf_dir >= 0 && binder >= 0);
    CHECK(mmap(NULL, 128 * KB, PROT_READ, MAP_PRIVATE, binder, 0) != MAP_FAILED);
    pin(4);
    history[0] = ring(STEPS / 8, 1);
    history[1] = ring(STEPS, 1);
    cover = ring(STEPS, 17);
    // 预触全部输出页，避免后续轮次首次写结果时陷入缺页。
    for (size_t i = 0; i < sizeof(samples); ++i) ((volatile unsigned char *)samples)[i] = 0;
    static const unsigned order[] = {0, 1, 5, 2, 4, 3};
    for (unsigned r = 0; r <= ROUNDS; ++r) {
        for (unsigned side = 0; side < 2; ++side) {
            unsigned prime_cpu = (r + side) & 1;
            int cpu = prime_cpu ? 7 : 4;
            pin(cpu);
            // 包装器顺序不与首核顺序绑定；每核各自先测三次。
            for (unsigned k = 0; k < 2; ++k)
                condition_cell(cpu, r, k, (k ^ prime_cpu ^ ((r >> 1) & 1)) ? DIRECT : WRAPPED, 0);
            for (unsigned part = 0; part < 2; ++part) {
                enum target task = (part ^ prime_cpu ^ (r >= 4)) ? PING_SHORT : LOOKUP;
                // Williams 六阶平衡序：每个目标块内每种有向相邻对恰一次。
                for (unsigned slot = 0; slot < ARMS; ++slot) {
                    unsigned arm = (order[slot] + r + 3 * prime_cpu + 2 * task) % ARMS;
                    condition_cell(cpu, r, slot, task, arm);
                }
            }
        }
    }
    CHECK(used == COUNT(samples));
    puts("round,cpu,slot,test,history_kib,history_steps,prime,prime_steps,begin,lap_end,history_end,prime_end,start,ping_end,end,thread_ns,repeat_start,repeat_end,repeat_thread_ns,sp_mod64,n,khz_before,khz_after,nice,minflt,majflt,voluntary,involuntary");
    for (unsigned i = 0; i < used; ++i) {
        const struct trial *v = &samples[i];
        printf("%u,%u,%u,%s,%u,%u,%s,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%u,%u,%u,%u,%d,%ld,%ld,%ld,%ld\n",
               v->round, v->cpu, v->slot, target_name[v->task], v->kib, v->kib ? STEPS : 0,
               primer_name[v->prime], (unsigned long long)v->steps, (unsigned long long)v->begin,
               (unsigned long long)v->lap_end, (unsigned long long)v->history_end, (unsigned long long)v->prime_end,
               (unsigned long long)v->first.start, (unsigned long long)v->first.ping_end,
               (unsigned long long)v->first.end, (unsigned long long)v->first.thread,
               (unsigned long long)v->repeat.start, (unsigned long long)v->repeat.end,
               (unsigned long long)v->repeat.thread, v->first.sp_mod64,
               v->n, v->before, v->after, priority, v->minor, v->major, v->voluntary, v->involuntary);
    }
    CHECK(!close(leaf_dir) && !close(binder));
    return 0;
}
