// SPDX-License-Identifier: GPL-2.0-only
// 仅用于独立的定频诊断；复用 v2 的绑核、真实文件映射和 F2FS 匿名文件。
#include <poll.h>

enum stimulus { IDLE, CPU_ONLY, STREAM, WRITE, SYNC, WAIT };
static const char *const loads[] = {"idle", "cpu", "stream", "write", "sync", "wait"};
enum probe { PATH_STAT, COPY, PROTECT, CHASE, PLAIN, OBJECT };
static const char *const probes[] = {"stat", "touch_cow_64k", "mprotect_64k", "chase_4m",
                                     "binder_plain", "binder_object"};
static const unsigned delays_ms[] = {5, 20, 100};
static unsigned char stream_area[16 * 1024 * KB];
static unsigned last_sync_us[8];

static void stimulate(int cpu, unsigned load)
{
    uint64_t start = now(CLOCK_MONOTONIC_RAW);
    switch (load) {
    case IDLE: CHECK(!usleep(2000)); break;
    case CPU_ONLY:
        do run(CONTROL, 65536); while (now(CLOCK_MONOTONIC_RAW) - start < 2000000);
        break;
    case STREAM: {
        const volatile unsigned char *p = stream_area;
        uint64_t sum = 0;
        unsigned pos = 0;
        do {
            for (unsigned i = 0; i < 256 * KB; i += 64) sum += p[pos + i];
            pos = (pos + 256 * KB) % sizeof(stream_area);
        } while (now(CLOCK_MONOTONIC_RAW) - start < 2000000);
        sink = sum;
        break;
    }
    case WRITE: case SYNC:
        // 两种处理都覆写 4 KiB，分开 inode，避免同步额外脏页。
        CHECK(pwrite(load == SYNC ? sync_fd : cache_fd, payload, 4096, 0) == 4096);
        if (load == SYNC) CHECK(!fdatasync(sync_fd));
        break;
    case WAIT: CHECK(!usleep(last_sync_us[cpu])); break;
    }
}

// PING 只向 context manager 传递一个本进程的强对象，不注册服务。
// 纯数据对照与对象组的 data_size 相同。对象 token 在进程内稳定，不作为指针解引用。
static uint64_t token, cookie;
static unsigned strong, weak, acks;

static void send_cmd(const void *cmd, size_t bytes)
{
    struct binder_write_read io = {.write_size = bytes, .write_buffer = (uintptr_t)cmd};
    CHECK(!ioctl(binder, BINDER_WRITE_READ, &io) && io.write_consumed == bytes);
}

static void ref_event(uint32_t cmd, struct binder_ptr_cookie ref)
{
    CHECK(ref.ptr == (uintptr_t)&token && ref.cookie == (uintptr_t)&cookie);
    if (cmd == BR_RELEASE) { CHECK(strong); --strong; return; }
    if (cmd == BR_DECREFS) { CHECK(weak); --weak; return; }
    CHECK(cmd == BR_INCREFS || cmd == BR_ACQUIRE);
    struct __attribute__((packed)) { uint32_t cmd; struct binder_ptr_cookie ref; } ack =
        {cmd == BR_INCREFS ? BC_INCREFS_DONE : BC_ACQUIRE_DONE, ref};
    send_cmd(&ack, sizeof(ack));
    if (cmd == BR_ACQUIRE) ++strong;
    else ++weak;
    ++acks;
}

// 对端可能在递送增引用通知前便释放了对象，不能假设每次 PING 有固定数量的通知。
static int receive(struct binder_write_read *io, int expect_reply)
{
    uint32_t buf[128];
    io->read_buffer = (uintptr_t)buf;
    io->read_size = sizeof(buf);
    int ret;
    do ret = ioctl(binder, BINDER_WRITE_READ, io); while (ret < 0 && errno == EINTR);
    CHECK(!ret && io->write_consumed == io->write_size && io->read_consumed <= sizeof(buf));
    for (size_t i = 0; i < io->read_consumed;) {
        CHECK(i + sizeof(uint32_t) <= io->read_consumed);
        uint32_t cmd = buf[i / 4];
        i += 4;
        if (cmd == BR_NOOP || cmd == BR_TRANSACTION_COMPLETE) continue;
        if (cmd == BR_REPLY) {
            struct binder_transaction_data tx;
            CHECK(expect_reply && i + sizeof(tx) == io->read_consumed);
            memcpy(&tx, (char *)buf + i, sizeof(tx));
            CHECK(!(tx.flags & TF_STATUS_CODE) && tx.data.ptr.buffer && !tx.offsets_size);
            struct __attribute__((packed)) { uint32_t cmd; binder_uintptr_t ptr; } release =
                {BC_FREE_BUFFER, tx.data.ptr.buffer};
            send_cmd(&release, sizeof(release));
            return 1;
        }
        struct binder_ptr_cookie ref;
        CHECK((cmd == BR_INCREFS || cmd == BR_ACQUIRE || cmd == BR_RELEASE || cmd == BR_DECREFS)
              && i + sizeof(ref) <= io->read_consumed);
        memcpy(&ref, (char *)buf + i, sizeof(ref));
        i += sizeof(ref);
        ref_event(cmd, ref);
    }
    return 0;
}

static void probe_ping(int object)
{
    struct flat_binder_object data = {0};
    binder_size_t offset = 0;
    struct __attribute__((packed)) { uint32_t cmd; struct binder_transaction_data tx; } req =
        {.cmd = BC_TRANSACTION, .tx = {.code = 0x5f504e47, .data_size = sizeof(data),
                                        .data.ptr.buffer = (uintptr_t)&data}};
    if (object) {
        data.hdr.type = BINDER_TYPE_BINDER;
        data.binder = (uintptr_t)&token;
        data.cookie = (uintptr_t)&cookie;
        req.tx.offsets_size = sizeof(offset);
        req.tx.data.ptr.offsets = (uintptr_t)&offset;
    }
    struct binder_write_read io = {.write_size = sizeof(req), .write_buffer = (uintptr_t)&req};
    while (!receive(&io, 1)) io = (struct binder_write_read){0};
}

static void drain_refs(void)
{
    // 计时区外清理进程队列，避免把对象回收成本混入下一组纯数据对照。
    struct pollfd p = {.fd = binder, .events = POLLIN};
    while (strong || weak) {
        CHECK(poll(&p, 1, 100) == 1 && p.revents == POLLIN);
        receive(&(struct binder_write_read){0}, 0);
    }
}

struct cell { unsigned probe, load, ms; };

static void sample_cell(int cpu, int round, unsigned slot, struct cell cell)
{
    unsigned test = cell.probe;
    int rpc = test == PLAIN || test == OBJECT;
    unsigned n = rpc ? 128 : test == PATH_STAT ? 512 : test == CHASE ? 4096 :
                 extra_cases[test == COPY ? X_COW : X_PROTECT].n;
    uint64_t latency[128] = {0};
    if (test == COPY || test == PROTECT) extra_prepare(test == COPY ? X_COW : X_PROTECT);
    acks = 0;
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    int khz = freq(cpu);
    // 每格独立准备；等待后不读 /proc 或 sysfs，避免观测本身改变短时响应。
    CHECK(!usleep(12000));
    uint64_t start = now(CLOCK_MONOTONIC_RAW);
    stimulate(cpu, cell.load);
    uint64_t stop = now(CLOCK_MONOTONIC_RAW);
    if (cell.ms) CHECK(!usleep(cell.ms * 1000));
    struct rusage a, b;
    CHECK(!getrusage(RUSAGE_THREAD, &a));
    uint64_t c = now(CLOCK_THREAD_CPUTIME_ID), t = now(CLOCK_MONOTONIC_RAW);
    if (rpc) {
        for (unsigned i = 0; i < n; ++i) {
            uint64_t at = now(CLOCK_MONOTONIC_RAW);
            probe_ping(test == OBJECT);
            latency[i] = now(CLOCK_MONOTONIC_RAW) - at;
        }
    } else if (test == PATH_STAT) run(STAT, n);
    else if (test == CHASE) {
        uint32_t index = (round * 4096u % extra_cases[X_CHASE].n) * 16;
        for (unsigned i = 0; i < n; ++i) index = chain[index];
        sink = index;
    } else extra_run(test == COPY ? X_COW : X_PROTECT);
    uint64_t wall = now(CLOCK_MONOTONIC_RAW) - t;
    c = now(CLOCK_THREAD_CPUTIME_ID) - c;
    CHECK(!getrusage(RUSAGE_THREAD, &b) && sched_getcpu() == cpu);
    int after = freq(cpu);
    if (rpc) {
        drain_refs();
        qsort(latency, n, sizeof(*latency), order_ns);
    }
    if (test == COPY || test == PROTECT) extra_finish(test == COPY ? X_COW : X_PROTECT);
    if (cell.load == SYNC) {
        uint64_t us = (stop - start + 999) / 1000;
        last_sync_us[cpu] = us > 5000 ? 5000 : (unsigned)us;
    }
    printf("%d,%d,%s_%s", round, cpu, probes[test], loads[cell.load]);
    if (cell.ms) printf("_%ums", cell.ms);
    printf(",%u,%llu,%llu,%d,%d,%ld,%ld,%ld,%ld,%d,%llu,%llu,1,%u,%llu,%llu,%u\n",
           n, (unsigned long long)wall, (unsigned long long)c, khz, after,
           b.ru_minflt-a.ru_minflt, b.ru_nivcsw-a.ru_nivcsw, b.ru_majflt-a.ru_majflt,
           b.ru_nvcsw-a.ru_nvcsw, priority, (unsigned long long)latency[rpc ? (n * 95 - 1) / 100 : 0],
           (unsigned long long)latency[rpc ? (n * 99 - 1) / 100 : 0], slot,
           (unsigned long long)(stop - start), (unsigned long long)(t - stop), acks);
}

int diagnostics(void)
{
    CHECK(extra_supported(X_SYNC) && extra_supported(X_WRITE));
    memset(stream_area, 1, sizeof(stream_area));
    uint32_t max_threads = 0, enter = BC_ENTER_LOOPER, leave = BC_EXIT_LOOPER;
    CHECK(!ioctl(binder, BINDER_SET_MAX_THREADS, &max_threads));
    send_cmd(&enter, sizeof(enter));
    // 权限、协议或服务端不兼容时立即终止该组，不降级为无对象 PING。
    probe_ping(1);
    drain_refs();
    last_sync_us[4] = last_sync_us[7] = 1000;
    puts("round,cpu,test,n,wall_ns,thread_ns,khz_before,khz_after,minflt,involuntary,majflt,voluntary,nice,p95_ns,p99_ns,supported,slot,load_ns,gap_ns,ref_acks");
    uint32_t seed = 17;
    for (int r = 0; r < 12; ++r) {
        for (int side = 0; side < 2; ++side) {
            int cpu = ((r + side) & 1) ? 7 : 4;
            pin(cpu);
            struct cell cells[COUNT(probes) * COUNT(loads) + 2 * COUNT(delays_ms)];
            unsigned n = 0;
            for (unsigned p = 0; p < COUNT(probes); ++p)
                for (unsigned l = 0; l < COUNT(loads); ++l) cells[n++] = (struct cell){p, l, 0};
            for (unsigned i = 0; i < COUNT(delays_ms); ++i)
                for (unsigned l = WRITE; l <= SYNC; ++l) cells[n++] = (struct cell){PATH_STAT, l, delays_ms[i]};
            CHECK(n == COUNT(cells));
            // 固定种子的 Fisher-Yates：轮次和核之间换序，同一轮各版严格复现。
            for (unsigned i = n - 1; i; --i) {
                unsigned j = ((uint64_t)extra_rand(&seed) * (i + 1)) >> 32;
                struct cell tmp = cells[i]; cells[i] = cells[j]; cells[j] = tmp;
            }
            for (unsigned i = 0; i < n; ++i) sample_cell(cpu, r, i, cells[i]);
        }
    }
    send_cmd(&leave, sizeof(leave));
    return 0;
}
