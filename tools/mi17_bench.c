// SPDX-License-Identifier: GPL-2.0-only
// Static aarch64-linux-musl program. Run as adb shell, never as root.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/android/binder.h>
#include <linux/futex.h>
#include <linux/perf_event.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d: %s: %s\n", __LINE__, #x, strerror(errno)); exit(1); } } while (0)
#define COUNT(a) (sizeof(a) / sizeof((a)[0]))
#define KB 1024u
static int binder, file, sockets[2], ep, event, peer_cpu;
static char buf[64 * KB], payload[64 * KB];
static struct epoll_event ready = {.events = EPOLLIN};
static volatile uint64_t sink;
static atomic_int turn;

static uint64_t now(clockid_t clk)
{
    struct timespec ts;
    CHECK(!clock_gettime(clk, &ts));
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static void pin(int cpu)
{
    cpu_set_t mask;
    CPU_ZERO(&mask);
    CPU_SET(cpu, &mask);
    CHECK(!sched_setaffinity(0, sizeof(mask), &mask));
    CHECK(!sched_getaffinity(0, sizeof(mask), &mask));
    CHECK(CPU_COUNT(&mask) == 1 && CPU_ISSET(cpu, &mask) && sched_getcpu() == cpu);
    // Zig 0.14.1 的 musl sched_getscheduler 包装恒返回 ENOSYS，直接读取内核策略。
    CHECK(syscall(SYS_sched_getscheduler, 0) == SCHED_OTHER);
}

static int freq(int cpu)
{
    char path[96];
    snprintf(path, sizeof(path), "/sys/devices/system/cpu/cpu%d/cpufreq/scaling_cur_freq", cpu);
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    int value = 0;
    if (fscanf(f, "%d", &value) != 1) value = 0;
    fclose(f);
    return value;
}

// A real synchronous PING_TRANSACTION to servicemanager, no service lookup or mutation.
static void ping(size_t bytes)
{
    struct __attribute__((packed)) {
        uint32_t cmd;
        struct binder_transaction_data tx;
    } req = {.cmd = BC_TRANSACTION, .tx = {.code = 0x5f504e47}};
    if (bytes) {
        req.tx.data_size = bytes;
        req.tx.data.ptr.buffer = (uintptr_t)payload;
    }
    uint32_t reply[64];
    struct binder_write_read io = {.write_size = sizeof(req), .write_buffer = (uintptr_t)&req,
                                   .read_size = sizeof(reply), .read_buffer = (uintptr_t)reply};
    for (;;) {
        int ret;
        do ret = ioctl(binder, BINDER_WRITE_READ, &io); while (ret < 0 && errno == EINTR);
        CHECK(!ret && io.write_consumed == io.write_size && io.read_consumed <= sizeof(reply));
        for (size_t i = 0; i < io.read_consumed;) {
            uint32_t cmd = reply[i / 4];
            i += 4;
            if (cmd == BR_NOOP || cmd == BR_TRANSACTION_COMPLETE) continue;
            CHECK(cmd == BR_REPLY && i + sizeof(req.tx) <= io.read_consumed);
            struct binder_transaction_data tx;
            memcpy(&tx, (char *)reply + i, sizeof(tx));
            CHECK(!(tx.flags & TF_STATUS_CODE) && tx.data.ptr.buffer);
            struct __attribute__((packed)) { uint32_t cmd; binder_uintptr_t ptr; } release =
                {BC_FREE_BUFFER, tx.data.ptr.buffer};
            io = (struct binder_write_read){.write_size = sizeof(release), .write_buffer = (uintptr_t)&release};
            CHECK(!ioctl(binder, BINDER_WRITE_READ, &io) && io.write_consumed == sizeof(release));
            return;
        }
        io.write_size = io.write_consumed = io.read_consumed = 0;
    }
}

static void await_turn(int from)
{
    for (;;) {
        int seen = atomic_load_explicit(&turn, memory_order_acquire);
        if (seen == from) break;
        long r = syscall(SYS_futex, &turn, FUTEX_WAIT_PRIVATE, seen, NULL, NULL, 0);
        CHECK(r == 0 || errno == EAGAIN || errno == EINTR);
    }
}

static void notify(int to)
{
    atomic_store_explicit(&turn, to, memory_order_release);
    CHECK(syscall(SYS_futex, &turn, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0) >= 0);
}

static atomic_int peer_ready;
static int priority;

static void *peer(void *arg)
{
    pin(peer_cpu);
    CHECK(getpriority(PRIO_PROCESS, 0) == priority);
    atomic_store(&peer_ready, 1);
    for (unsigned i = 0; i < *(unsigned *)arg; i++) {
        await_turn(1);
        notify(0);
    }
    CHECK(sched_getcpu() == peer_cpu);
    return NULL;
}

static void faults(size_t bytes, int policy)
{
    volatile char *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    CHECK(p != MAP_FAILED);
    if (policy) CHECK(!madvise((void *)p, bytes, policy));
    for (size_t i = 0; i < bytes; i += 4096) p[i] = 1;
    CHECK(!munmap((void *)p, bytes));
}

// Wall and thread CPU times are per batch. PMU (optional) counts the calling thread only.
enum test { CONTROL, TID, STAT, OPEN, MAP, PAGE4, SMALL, LARGE, READ4, READ64,
            READ16, CLOCK_SYS, SOCKET, POLL, WAKE, PIPE64, SOCKET64, BURST, FUTEX, CROSS, VERSION,
            PING, PING4, SLEEP, SWAP_OUT, SWAP_IN };
static int pipes[2];
static unsigned char *swap_area;
#define SWAP_PAGES 64u
#define SWAP_BYTES (SWAP_PAGES * 4096u)

// 只回收本进程 256 KiB 匿名页；实际未驱逐的批次不作为换入耗时。
static int prepare_swap(enum test test)
{
    swap_area = mmap(NULL, SWAP_BYTES, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    CHECK(swap_area != MAP_FAILED && !madvise(swap_area, SWAP_BYTES, MADV_NOHUGEPAGE));
    for (size_t i = 0; i < SWAP_BYTES; ++i) swap_area[i] = (i * 37 + (i >> 12)) & 255;
    return test == SWAP_OUT || !madvise(swap_area, SWAP_BYTES, MADV_PAGEOUT);
}

static unsigned evicted(void)
{
    unsigned char vec[SWAP_PAGES];
    CHECK(!mincore(swap_area, SWAP_BYTES, vec));
    unsigned count = 0;
    for (unsigned i = 0; i < SWAP_PAGES; ++i) count += !(vec[i] & 1);
    return count;
}
static const struct { const char *name; unsigned n; } cases[] = {
    [CONTROL] = {"user_control", 15000000}, [TID] = {"gettid", 140000},
    [STAT] = {"stat", 6500}, [OPEN] = {"open_close", 3000}, [MAP] = {"map_unmap", 3500},
    [PAGE4] = {"fault_256k_nohuge", 80}, [SMALL] = {"fault_256k_default", 80},
    [LARGE] = {"fault_4m_default", 6}, [READ4] = {"pread_4k", 12000},
    [READ16] = {"pread_16k", 3000}, [READ64] = {"pread_64k", 1800},
    [CLOCK_SYS] = {"clock_syscall", 18000}, [SOCKET] = {"unix_4k", 6000},
    [SLEEP] = {"sleep_500us", 48},
    [POLL] = {"epoll_eventfd", 9000}, [WAKE] = {"futex_wake_empty", 6000},
    [PIPE64] = {"pipe_64", 3000}, [SOCKET64] = {"unix_64", 2000},
    [BURST] = {"wake_gettid", 2500}, [FUTEX] = {"futex_roundtrip", 384},
    [CROSS] = {"futex_cross", 384}, [VERSION] = {"binder_version", 27000},
    [PING] = {"binder_ping", 128}, [PING4] = {"binder_ping_4k", 128},
    [SWAP_OUT] = {"pageout_256k", 1}, [SWAP_IN] = {"refault_256k", 1}
};
static const char path[] = "/system/bin/linker64";

static void run(enum test test, unsigned n)
{
    struct stat st;
    struct binder_version ver;
    uint64_t x = 1;
    for (unsigned i = 0; i < n; i++) {
        switch (test) {
        case CONTROL: x = x * 6364136223846793005ULL + 1; __asm__ volatile("" : "+r"(x)); break;
        case BURST: case TID: CHECK(syscall(SYS_gettid) > 0); break;
        case STAT: CHECK(!stat(path, &st)); break;
        case OPEN: {
            int fd = open(path, O_RDONLY | O_CLOEXEC);
            CHECK(fd >= 0 && !close(fd));
            break;
        }
        case MAP: {
            void *p = mmap(NULL, 65536, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            CHECK(p != MAP_FAILED && !munmap(p, 65536));
            break;
        }
        case PAGE4: faults(256 * KB, MADV_NOHUGEPAGE); break;
        case SMALL: faults(256 * KB, 0); break;
        case LARGE: faults(4096 * KB, 0); break;
        case CLOCK_SYS: CHECK(!syscall(SYS_clock_gettime, CLOCK_MONOTONIC, &(struct timespec){0})); break;
        case SLEEP: CHECK(!nanosleep(&(struct timespec){.tv_nsec = 500000}, NULL)); break;
        case READ4: case READ16: case READ64: {
            ssize_t bytes = test == READ4 ? 4096 : (test == READ16 ? 16384 : 65536);
            CHECK(pread(file, buf, bytes, 0) == bytes); break;
        }
        case SOCKET:
            CHECK(write(sockets[0], payload, 4096) == 4096 && read(sockets[1], buf, 4096) == 4096);
            break;
        case POLL:
            CHECK(write(event, &x, 8) == 8 && epoll_wait(ep, &ready, 1, 0) == 1 && read(event, &x, 8) == 8);
            break;
        case PIPE64: CHECK(write(pipes[1], payload, 64) == 64 && read(pipes[0], buf, 64) == 64); break;
        case SOCKET64: CHECK(write(sockets[0], payload, 64) == 64 && read(sockets[1], buf, 64) == 64); break;
        case WAKE: CHECK(!syscall(SYS_futex, &turn, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0)); break;
        case FUTEX: case CROSS: notify(1); await_turn(0); break;
        case VERSION: CHECK(!ioctl(binder, BINDER_VERSION, &ver) && ver.protocol_version == 8); break;
        case PING: case PING4: ping(test == PING4 ? 4096 : 0); break;
        case SWAP_OUT: x = !madvise(swap_area, SWAP_BYTES, MADV_PAGEOUT); break;
        case SWAP_IN:
            for (unsigned j = 0; j < SWAP_PAGES; ++j) x += swap_area[4096 * j];
            break;
        }
    }
    sink = x;
}

#include "mi17_memory.h"

static int pmu, pmu_error;

static void open_counters(void)
{
    struct perf_event_attr attr = {.type = PERF_TYPE_HARDWARE, .config = PERF_COUNT_HW_CPU_CYCLES,
        .size = sizeof(attr), .disabled = 1, .pinned = 1, .read_format = PERF_FORMAT_GROUP};
    pmu = syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
    if (pmu < 0) { pmu_error = errno; return; }
    attr.config = PERF_COUNT_HW_INSTRUCTIONS;
    attr.pinned = attr.disabled = 0;
    if (syscall(SYS_perf_event_open, &attr, 0, -1, pmu, 0) < 0) pmu_error = errno;
}

// 请求级分位数只在阻塞负载采集；排序、建线程与回收不计入延迟。
static int order_ns(const void *a, const void *b)
{
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

static void measure(int cpu, int round, unsigned test)
{
    int extra = test >= COUNT(cases);
    unsigned id = extra ? test - COUNT(cases) : 0;
    unsigned n = extra ? extra_cases[id].n : cases[test].n;
    const char *name = extra ? extra_cases[id].name : cases[test].name;
    int worker_test = test == FUTEX || test == CROSS;
    int timed = worker_test || test == PING || test == PING4 || test == SLEEP;
    int swap = test == SWAP_OUT || test == SWAP_IN;
    int supported = !extra || extra_supported(id);
    pthread_t worker;
    uint64_t latency[384] = {0};
    unsigned out = 0;
    if (extra && supported) extra_prepare(id);
    if (swap) supported = prepare_swap(test);
    if (test == SWAP_IN) out = evicted();
    if (worker_test) {
        peer_cpu = test == CROSS ? 11 - cpu : (cpu == 4 ? 5 : 6);
        atomic_store(&turn, 0);
        atomic_store(&peer_ready, 0);
        CHECK(!pthread_create(&worker, NULL, peer, &n));
        while (!atomic_load(&peer_ready)) sched_yield();
    }
    if (test == BURST) usleep(12000);
    if (test == VERSION || test == PING || test == PING4) run(CONTROL, 6500000);
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    int khz = freq(cpu);
    struct rusage start, end;
    unsigned long long counts[3] = {0};
    CHECK(!getrusage(RUSAGE_THREAD, &start));
    if (pmu >= 0) {
        CHECK(!ioctl(pmu, PERF_EVENT_IOC_RESET, PERF_IOC_FLAG_GROUP));
        CHECK(!ioctl(pmu, PERF_EVENT_IOC_ENABLE, PERF_IOC_FLAG_GROUP));
    }
    uint64_t c = now(CLOCK_THREAD_CPUTIME_ID), t = now(CLOCK_MONOTONIC_RAW);
    if (timed) {
        CHECK(n <= COUNT(latency));
        for (unsigned i = 0; i < n; i++) {
            uint64_t at = now(CLOCK_MONOTONIC_RAW);
            run(test, 1);
            latency[i] = now(CLOCK_MONOTONIC_RAW) - at;
        }
    } else if (supported) {
        if (extra) extra_run(id);
        else run(test, n);
    }
    t = now(CLOCK_MONOTONIC_RAW) - t;
    c = now(CLOCK_THREAD_CPUTIME_ID) - c;
    if (pmu >= 0) {
        CHECK(!ioctl(pmu, PERF_EVENT_IOC_DISABLE, PERF_IOC_FLAG_GROUP));
        ssize_t bytes = read(pmu, counts, sizeof(counts));
        if (bytes < 16 || bytes != (ssize_t)(8 * (1 + counts[0]))) {
            pmu_error = bytes < 0 ? errno : EIO;
            counts[1] = counts[2] = 0;
        }
    }
    CHECK(!getrusage(RUSAGE_THREAD, &end) && sched_getcpu() == cpu);
    int after = freq(cpu);
    if (worker_test) CHECK(!pthread_join(worker, NULL));
    if (test == SWAP_OUT) { supported = sink != 0; out = evicted(); }
    if (test == SWAP_IN && supported) CHECK(sink == 2017);
    if (swap) CHECK(!munmap(swap_area, SWAP_BYTES));
    if (extra && supported) extra_finish(id);
    if (timed) qsort(latency, n, sizeof(*latency), order_ns);
    printf("%d,%d,%s,%u,%llu,%llu,%llu,%d,%d,%ld,%ld,%ld,%ld,%llu,%d,%d,%u,%llu,%llu,%d\n",
           round, cpu, name, n, (unsigned long long)t, (unsigned long long)c, counts[1], khz, after,
           end.ru_minflt-start.ru_minflt, end.ru_nivcsw-start.ru_nivcsw,
           end.ru_majflt-start.ru_majflt, end.ru_nvcsw-start.ru_nvcsw, counts[2], pmu_error,
           priority, out, (unsigned long long)latency[timed ? (n * 95 - 1) / 100 : 0],
           (unsigned long long)latency[timed ? (n * 99 - 1) / 100 : 0], supported);
}

int main(int argc, char **argv)
{
    CHECK(getuid() == 2000 && geteuid() == 2000 && sysconf(_SC_PAGESIZE) == 4096);
#ifdef MI17_RENAME
    CHECK(argc == 2 && !strcmp(argv[1], "rename"));
    int fixed = 1;
#elif defined(MI17_CONDITION)
    CHECK(argc == 2 && !strcmp(argv[1], "condition"));
    int fixed = 1;
#else
#line 335
    CHECK(argc == 2 && (!strcmp(argv[1], "fixed") || !strcmp(argv[1], "dynamic")));
    int fixed = !strcmp(argv[1], "fixed");
#endif
#line 337
    alarm(40);
    priority = fixed ? -10 : 0;
    CHECK(!getpriority(PRIO_PROCESS, 0));
    CHECK(syscall(SYS_sched_getscheduler, 0) == SCHED_OTHER);
    if (fixed) CHECK(!raise(SIGSTOP));  // 等待设备端控制器完成限频和 renice
    CHECK(getpriority(PRIO_PROCESS, 0) == priority);
#ifdef MI17_RENAME
    int rename_diagnostics(void);
    CHECK(fixed);
    return rename_diagnostics();
#endif
#line 343
#ifdef MI17_PATHS
    int path_diagnostics(void);
    CHECK(fixed);
    return path_diagnostics();
#endif
#line 343
#ifdef MI17_PEER
    int peer_diagnostics(void);
    CHECK(fixed);
    return peer_diagnostics();  // 在 Binder、文件和 PMU 初始化前分流
#endif
#ifdef MI17_CONDITION
    int condition_diagnostics(void);
    CHECK(fixed);
    return condition_diagnostics();
#endif
#line 343  // 保持 v2/diag 的 CHECK 行号
    file = open(path, O_RDONLY | O_CLOEXEC);
    binder = open("/dev/binder", O_RDWR | O_CLOEXEC);
    CHECK(file >= 0 && binder >= 0);
    CHECK(mmap(NULL, 128 * KB, PROT_READ, MAP_PRIVATE, binder, 0) != MAP_FAILED);
#ifdef MI17_WINDOW
    int ping_windows(void);
    CHECK(fixed);
    return ping_windows();  // 不初始化 PMU、内存和文件测试
#endif
#line 347
    CHECK(!socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sockets));
    ep = epoll_create1(EPOLL_CLOEXEC);
    event = eventfd(0, EFD_CLOEXEC);
    CHECK(ep >= 0 && event >= 0 && !epoll_ctl(ep, EPOLL_CTL_ADD, event, &ready));
    CHECK(!pipe(pipes));
    open_counters();
    if (fixed) extra_init();
#ifdef MI17_DIAGNOSTICS
    // 单独编译和采集；保持原 v2 的代码、行号（CHECK）及测量顺序不变。
    int diagnostics(void);
    CHECK(fixed);
    return diagnostics();
#endif
    puts("round,cpu,test,n,wall_ns,thread_ns,cycles,khz_before,khz_after,minflt,involuntary,majflt,voluntary,instructions,pmu_errno,nice,evicted,p95_ns,p99_ns,supported");
    for (int round = 0; round <= 11; round++) {
        for (int side = 0; side < 2; side++) {
            int cpu = ((round + side) & 1) ? 7 : 4;
            pin(cpu);
            run(CONTROL, 7000000);
            measure(cpu, round, CONTROL);
            measure(cpu, round, VERSION);
            // 定频完整矩阵；自然调频只复测关键路径，避免连续压力掩盖升降频。
            if (fixed) {
                for (unsigned i = 0; i < BURST - 1; i++)
                    measure(cpu, round, 1 + (i + round * 5) % (BURST - 1));
                for (unsigned i = 0; i < COUNT(extra_cases); i++)
                    measure(cpu, round, COUNT(cases) + (i + round * 5) % COUNT(extra_cases));
                measure(cpu, round, SWAP_OUT);
                measure(cpu, round, SWAP_IN);
            } else {
                measure(cpu, round, TID);
                measure(cpu, round, STAT);
                measure(cpu, round, MAP);
                measure(cpu, round, SMALL);
            }
            measure(cpu, round, BURST);
            measure(cpu, round, PING);
            measure(cpu, round, PING4);
            measure(cpu, round, FUTEX);
            measure(cpu, round, CROSS);
            measure(cpu, round, SLEEP);
        }
    }
    return 0;
}

#if defined(MI17_PEER) + defined(MI17_DIAGNOSTICS) + defined(MI17_WINDOW) + defined(MI17_PATHS) + defined(MI17_RENAME) + defined(MI17_CONDITION) > 1
#error "build diagnostic modes separately"
#elif defined(MI17_CONDITION)
#include "mi17_condition.h"
#elif defined(MI17_RENAME)
#include "mi17_rename.h"
#elif defined(MI17_PATHS)
#include "mi17_paths.h"
#elif defined(MI17_WINDOW)
#include "mi17_window.h"
#elif defined(MI17_PEER)
#include "mi17_peer.h"
#elif defined(MI17_DIAGNOSTICS)
#include "mi17_diag.h"
#endif
