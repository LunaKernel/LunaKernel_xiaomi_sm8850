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
    CHECK(sched_getcpu() == cpu);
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
static void ping(void)
{
    struct __attribute__((packed)) {
        uint32_t cmd;
        struct binder_transaction_data tx;
    } req = {.cmd = BC_TRANSACTION, .tx = {.code = 0x5f504e47}};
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

static void handoff(int from, int to)
{
    for (;;) {
        int seen = atomic_load_explicit(&turn, memory_order_acquire);
        if (seen == from) break;
        long r = syscall(SYS_futex, &turn, FUTEX_WAIT_PRIVATE, seen, NULL, NULL, 0);
        CHECK(r == 0 || errno == EAGAIN || errno == EINTR);
    }
    atomic_store_explicit(&turn, to, memory_order_release);
    CHECK(syscall(SYS_futex, &turn, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0) >= 0);
}

static void *peer(void *arg)
{
    pin(peer_cpu);
    for (unsigned i = 0; i < *(unsigned *)arg; i++) handoff(1, 0);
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
            SOCKET, POLL, FUTEX, VERSION, PING };
static const struct { const char *name; unsigned n; } cases[] = {
    [CONTROL] = {"user_control", 15000000}, [TID] = {"gettid", 140000},
    [STAT] = {"stat", 6500}, [OPEN] = {"open_close", 3000}, [MAP] = {"map_unmap", 3500},
    [PAGE4] = {"fault_256k_nohuge", 80}, [SMALL] = {"fault_256k_default", 80},
    [LARGE] = {"fault_4m_default", 6}, [READ4] = {"pread_4k", 12000},
    [READ64] = {"pread_64k", 1800}, [SOCKET] = {"unix_4k", 6000},
    [POLL] = {"epoll_eventfd", 9000}, [FUTEX] = {"futex_roundtrip", 1800},
    [VERSION] = {"binder_version", 27000}, [PING] = {"binder_ping", 96}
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
        case TID: CHECK(syscall(SYS_gettid) > 0); break;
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
        case READ4: case READ64: {
            ssize_t bytes = test == READ4 ? 4096 : 65536;
            CHECK(pread(file, buf, bytes, 0) == bytes); break;
        }
        case SOCKET:
            CHECK(write(sockets[0], payload, 4096) == 4096 && read(sockets[1], buf, 4096) == 4096);
            break;
        case POLL:
            CHECK(write(event, &x, 8) == 8 && epoll_wait(ep, &ready, 1, 0) == 1 && read(event, &x, 8) == 8);
            break;
        case FUTEX: handoff(0, 1); break;
        case VERSION: CHECK(!ioctl(binder, BINDER_VERSION, &ver) && ver.protocol_version == 8); break;
        case PING: ping(); break;
        }
    }
    sink = x;
}

static void measure(int cpu, int round, enum test test, int pmu)
{
    unsigned n = cases[test].n;
    pthread_t worker;
    if (test == FUTEX) {
        peer_cpu = cpu == 4 ? 5 : 6;
        atomic_store(&turn, 0);
        CHECK(!pthread_create(&worker, NULL, peer, &n));
    }
    // Receiver waits can drop the entire cluster to idle clocks. Re-warm before
    // short Binder batches and keep the long blocking test last on each CPU.
    if (test == VERSION || test == PING) run(CONTROL, 6500000);
    int khz = freq(cpu);
    struct rusage start, end;
    uint64_t cycles = 0;
    CHECK(!getrusage(RUSAGE_THREAD, &start));
    if (pmu >= 0) CHECK(!ioctl(pmu, PERF_EVENT_IOC_RESET, 0) && !ioctl(pmu, PERF_EVENT_IOC_ENABLE, 0));
    uint64_t c = now(CLOCK_THREAD_CPUTIME_ID), t = now(CLOCK_MONOTONIC_RAW);
    run(test, n);
    if (test == FUTEX) CHECK(!pthread_join(worker, NULL));
    t = now(CLOCK_MONOTONIC_RAW) - t;
    c = now(CLOCK_THREAD_CPUTIME_ID) - c;
    if (pmu >= 0) CHECK(!ioctl(pmu, PERF_EVENT_IOC_DISABLE, 0) && read(pmu, &cycles, 8) == 8);
    CHECK(!getrusage(RUSAGE_THREAD, &end) && sched_getcpu() == cpu);
    printf("%d,%d,%s,%u,%llu,%llu,%llu,%d,%d,%ld,%ld\n", round, cpu, cases[test].name, n,
           (unsigned long long)t, (unsigned long long)c, (unsigned long long)cycles,
           khz, freq(cpu), end.ru_minflt-start.ru_minflt, end.ru_nivcsw-start.ru_nivcsw);
}

int main(void)
{
    CHECK(getuid() == 2000 && sysconf(_SC_PAGESIZE) == 4096);
    setbuf(stdout, NULL);
    file = open(path, O_RDONLY | O_CLOEXEC);
    binder = open("/dev/binder", O_RDWR | O_CLOEXEC);
    CHECK(file >= 0 && binder >= 0);
    CHECK(mmap(NULL, 128 * KB, PROT_READ, MAP_PRIVATE, binder, 0) != MAP_FAILED);
    CHECK(!socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sockets));
    ep = epoll_create1(EPOLL_CLOEXEC);
    event = eventfd(0, EFD_CLOEXEC);
    CHECK(ep >= 0 && event >= 0 && !epoll_ctl(ep, EPOLL_CTL_ADD, event, &ready));
    struct perf_event_attr attr = {.type = PERF_TYPE_HARDWARE, .config = PERF_COUNT_HW_CPU_CYCLES,
                                   .size = sizeof(attr), .disabled = 1, .pinned = 1};
    int pmu = syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0);
    puts("round,cpu,test,n,wall_ns,thread_ns,cycles,khz_before,khz_after,minflt,involuntary");
    for (int round = 0; round <= 11; round++) {
        for (int side = 0; side < 2; side++) {
            int cpu = ((round + side) & 1) ? 7 : 4;
            pin(cpu);
            run(CONTROL, 7000000);
            measure(cpu, round, CONTROL, pmu);
            measure(cpu, round, VERSION, pmu);
            // Rotate the independent tests; finish with the blocking workloads.
            for (unsigned i = 0; i < FUTEX - 1; i++)
                measure(cpu, round, 1 + (i + round * 5) % (FUTEX - 1), pmu);
            measure(cpu, round, PING, pmu);
            measure(cpu, round, FUTEX, pmu);
        }
    }
    return 0;
}
