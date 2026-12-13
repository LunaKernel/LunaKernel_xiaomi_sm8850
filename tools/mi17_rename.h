// SPDX-License-Identifier: GPL-2.0-only
// 独立的 F2FS 元数据测试；只操作本进程在新目录内独占创建的两个空文件。
#include <linux/fs.h>

enum { MOVE, EXCHANGE, EXISTS, RENAME_N = 31 };
static const char *const rename_cases[] = {"rename_move", "rename_exchange", "rename_exists"};
static const char *const slots[] = {"a", "b", "c"};
static char scratch[] = "/data/local/tmp/luna-rename-XXXXXX";
static int parent_fd = -1, files[2] = {-1, -1};
static ino_t owned[2];

// 保持两个文件打开，清理时不靠名字猜测归属。绝不递归删除或接管旧目录。
static int cleanup_rename(void)
{
    if (parent_fd < 0) return -1;
    int dir = parent_fd, failed = 0;
    parent_fd = -1;
    struct stat st, root;
    if (fstat(dir, &root)) return -1;
    for (unsigned i = 0; i < COUNT(slots); ++i) {
        if (fstatat(dir, slots[i], &st, AT_SYMLINK_NOFOLLOW)) {
            if (errno != ENOENT) failed = 1;
        } else if (!S_ISREG(st.st_mode) || st.st_dev != root.st_dev || !st.st_ino ||
                   (st.st_ino != owned[0] && st.st_ino != owned[1]) || unlinkat(dir, slots[i], 0)) {
            failed = 1;
        }
    }
    for (unsigned i = 0; i < COUNT(files); ++i)
        if (files[i] >= 0 && close(files[i])) failed = 1;
    if (lstat(scratch, &st) || st.st_dev != root.st_dev || st.st_ino != root.st_ino || rmdir(scratch)) failed = 1;
    return close(dir) || failed;
}

static void abort_rename(void)
{
    if (parent_fd >= 0 && cleanup_rename()) fprintf(stderr, "check scratch directory: %s\n", scratch);
}

static void rename_measure(int cpu, int round, unsigned test)
{
    // 奇数次使成功路径的最终名称或 inode 必须改变，所有核验在计时外。
    static unsigned src, owner;
    int dir = parent_fd, before = freq(cpu);
    unsigned flags = test == EXCHANGE ? RENAME_EXCHANGE : RENAME_NOREPLACE;
    CHECK(sched_getcpu() == cpu && getpriority(PRIO_PROCESS, 0) == priority);
    struct rusage a, b;
    CHECK(!getrusage(RUSAGE_THREAD, &a));
    uint64_t thread = now(CLOCK_THREAD_CPUTIME_ID), wall = now(CLOCK_MONOTONIC_RAW);
    for (int i = 0; i < RENAME_N; ++i) {
        unsigned to = test == MOVE ? 2 - src : 1;
        long rc = syscall(SYS_renameat2, dir, slots[src], dir, slots[to], flags);
        if (test == EXISTS) CHECK(rc == -1 && errno == EEXIST);
        else {
            CHECK(!rc);
            if (test == MOVE) src = to;
            else owner ^= 1;
        }
    }
    wall = now(CLOCK_MONOTONIC_RAW) - wall;
    thread = now(CLOCK_THREAD_CPUTIME_ID) - thread;
    CHECK(!getrusage(RUSAGE_THREAD, &b) && sched_getcpu() == cpu);
    int after = freq(cpu);
    struct stat st;
    CHECK(!fstatat(dir, slots[src], &st, AT_SYMLINK_NOFOLLOW) && st.st_ino == owned[owner]);
    CHECK(!fstatat(dir, slots[1], &st, AT_SYMLINK_NOFOLLOW) && st.st_ino == owned[1-owner]);
    CHECK(fstatat(dir, slots[2-src], &st, AT_SYMLINK_NOFOLLOW) == -1 && errno == ENOENT);
    printf("%d,%d,%s,%d,%llu,%llu,%d,%d,%ld,%ld,%ld,%ld,%d,1\n",
           round, cpu, rename_cases[test], RENAME_N, (unsigned long long)wall, (unsigned long long)thread,
           before, after, b.ru_minflt-a.ru_minflt, b.ru_nivcsw-a.ru_nivcsw,
           b.ru_majflt-a.ru_majflt, b.ru_nvcsw-a.ru_nvcsw, priority);
}

int rename_diagnostics(void)
{
    struct statfs fs;
    CHECK(!statfs("/data/local/tmp", &fs) && fs.f_type == F2FS_SUPER_MAGIC);
    CHECK(!atexit(abort_rename));
    CHECK(mkdtemp(scratch));
    parent_fd = open(scratch, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (parent_fd < 0) fprintf(stderr, "check scratch directory: %s\n", scratch);
    CHECK(parent_fd >= 0 && !fstatfs(parent_fd, &fs) && fs.f_type == F2FS_SUPER_MAGIC);
    for (unsigned i = 0; i < COUNT(files); ++i) {
        struct stat st;
        files[i] = openat(parent_fd, slots[i], O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0600);
        CHECK(files[i] >= 0 && !fstat(files[i], &st) && st.st_ino);
        owned[i] = st.st_ino;
    }
    CHECK(owned[0] != owned[1]);
    puts("round,cpu,test,n,wall_ns,thread_ns,khz_before,khz_after,minflt,involuntary,majflt,voluntary,nice,supported");
    for (int round = 0; round < 12; ++round) {
        for (int side = 0; side < 2; ++side) {
            int cpu = (round + side) % 2 ? 7 : 4;
            pin(cpu);
            run(CONTROL, 7000000);
            for (unsigned i = 0; i < COUNT(rename_cases); ++i)
                rename_measure(cpu, round, (round + i) % COUNT(rename_cases));
        }
    }
    if (cleanup_rename()) {
        fprintf(stderr, "check scratch directory: %s\n", scratch);
        return 1;
    }
    return 0;
}
