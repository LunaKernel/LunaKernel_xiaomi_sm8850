// SPDX-License-Identifier: GPL-2.0-only
// Included by mi17_bench.c. Only extra_run() is inside the measured interval.
#include <linux/magic.h>
#include <sys/statfs.h>

enum extra_id {
    X_FSTAT, X_LEAF, X_DEEP, X_ERO_READ, X_ERO_MAP,
    X_FAULT4, X_FAULT16, X_FAULT32, X_FAULT64,
    X_TOUCH4, X_TOUCH64, X_TOUCH256, X_DEFAULT, X_HUGE,
    X_RELEASE, X_PROTECT, X_COW, X_CHASE, X_VMA, X_WRITE, X_SYNC, X_RANDOM
};
static const struct { const char *name; unsigned n; } extra_cases[] = {
    [X_FSTAT] = {"fstat_fd", 3000}, [X_LEAF] = {"stat_leaf", 1500},
    [X_DEEP] = {"stat_deep", 1500}, [X_ERO_READ] = {"erofs_rand_4k", 2048},
    [X_ERO_MAP] = {"erofs_mmap_hot", 32768},
    [X_FAULT4] = {"fault_4k_default", 384}, [X_FAULT16] = {"fault_16k_default", 160},
    [X_FAULT32] = {"fault_32k_default", 96}, [X_FAULT64] = {"fault_64k_default", 48},
    [X_TOUCH4] = {"touch_4k", 256}, [X_TOUCH64] = {"touch_64k", 48},
    [X_TOUCH256] = {"touch_256k", 12}, [X_DEFAULT] = {"touch_256k_aligned_default", 12},
    [X_HUGE] = {"touch_256k_aligned_huge", 12}, [X_RELEASE] = {"release_256k", 12},
    [X_PROTECT] = {"mprotect_64k", 384}, [X_COW] = {"touch_cow_64k", 48},
    [X_CHASE] = {"chase_4m", 65536}, [X_VMA] = {"vma_split_merge", 512},
    [X_WRITE] = {"f2fs_pwrite_4k", 32},
    [X_SYNC] = {"f2fs_fdatasync", 1}, [X_RANDOM] = {"f2fs_rand_4k", 32}
};

static int leaf_dir, root_dir, cache_fd = -1, sync_fd = -1;
static const volatile unsigned char *ero_map;
static unsigned char *arena, *blocks[256];
static size_t arena_size;
static uint32_t *chain;

static uint32_t extra_rand(uint32_t *state)
{
    return *state = *state * 1664525u + 1013904223u;
}

// No named fallback. O_EXCL also prevents a subsequent linkat of this inode.
static int extra_tmpfile(int dir)
{
    int fd = openat(dir, ".", O_TMPFILE | O_EXCL | O_RDWR | O_CLOEXEC, 0600);
    struct stat st;
    if (fd < 0) return -1;
    if (!fstat(fd, &st) && S_ISREG(st.st_mode) && !st.st_nlink) return fd;
    CHECK(!close(fd));
    return -1;
}

static void extra_init(void)
{
    struct stat st, other;
    struct statfs fs;
    leaf_dir = open("/system/bin", O_PATH | O_DIRECTORY | O_CLOEXEC);
    root_dir = open("/", O_PATH | O_DIRECTORY | O_CLOEXEC);
    CHECK(leaf_dir >= 0 && root_dir >= 0 && !fstat(file, &st) && st.st_size >= 64 * KB);
    CHECK(!fstatat(leaf_dir, "linker64", &other, 0) && other.st_dev == st.st_dev && other.st_ino == st.st_ino);
    CHECK(!fstatat(root_dir, path + 1, &other, 0) && other.st_dev == st.st_dev && other.st_ino == st.st_ino);
    if (!fstatfs(file, &fs) && fs.f_type == EROFS_SUPER_MAGIC_V1 && st.st_size >= 1024 * KB) {
        ero_map = mmap(NULL, 1024 * KB, PROT_READ, MAP_PRIVATE, file, 0);
        CHECK(ero_map != MAP_FAILED);
    }

    // Sattolo shuffle: one cycle through every 64-byte slot, no short subcycles.
    unsigned slots = extra_cases[X_CHASE].n;
    chain = mmap(NULL, slots * 64, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    CHECK(chain != MAP_FAILED);
    uint32_t seed = 1;
    chain[0] = 0;
    for (unsigned i = 1; i < slots; i++) {
        unsigned j = ((uint64_t)extra_rand(&seed) * i) >> 32;
        chain[i * 16] = chain[j * 16];
        chain[j * 16] = i * 16;
    }

    // Separate dirty inodes so test rotation cannot change the sync workload.
    int dir = open("/data/local/tmp", O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (dir < 0) return;
    if (!fstatfs(dir, &fs) && fs.f_type == F2FS_SUPER_MAGIC) {
        cache_fd = extra_tmpfile(dir);
        if (cache_fd >= 0) sync_fd = extra_tmpfile(dir);
    }
    CHECK(!close(dir));
    if (sync_fd < 0) {
        if (cache_fd >= 0) CHECK(!close(cache_fd));
        cache_fd = -1;
        return;
    }
    for (unsigned i = 0; i < extra_cases[X_WRITE].n; i++)
        CHECK(pwrite(cache_fd, payload, 4096, i * 4096) == 4096);
}

static int extra_supported(unsigned id)
{
    if (id == X_ERO_READ || id == X_ERO_MAP) return ero_map != NULL;
    if (id == X_WRITE || id == X_SYNC || id == X_RANDOM) return cache_fd >= 0 && sync_fd >= 0;
    return 1;
}

static size_t extra_bytes(unsigned id)
{
    if (id == X_TOUCH4) return 4 * KB;
    if (id == X_TOUCH64 || id == X_PROTECT || id == X_COW) return 64 * KB;
    return 256 * KB;
}

static void extra_touch(volatile unsigned char *p, size_t bytes)
{
    for (size_t j = 0; j < bytes; j += 4096) p[j] = 1;
}

static void extra_prepare(unsigned id)
{
    if (id == X_ERO_READ || id == X_ERO_MAP)
        for (unsigned i = 0; i < 1024 * KB; i += 4096) sink += ero_map[i];
    // Count the initial cache fill too. Refuse to exceed 8 MiB even if rounds change.
    if (id == X_WRITE || id == X_SYNC) {
        static unsigned pages;
        pages += extra_cases[id].n;
        CHECK(pages + extra_cases[X_WRITE].n <= 2048);
        if (id == X_SYNC) CHECK(pwrite(sync_fd, payload, 4096, 0) == 4096);
    }
    // 在 256 个独立可写区内改中间页，反复拆分/合并，不含建树时间。
    if (id == X_VMA) {
        arena_size = COUNT(blocks) * 16384;
        arena = mmap(NULL, arena_size, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        CHECK(arena != MAP_FAILED);
        for (unsigned i = 0; i < COUNT(blocks); i++) {
            blocks[i] = arena + i * 16384 + 4096;
            CHECK(!mprotect(blocks[i] - 4096, 12288, PROT_READ | PROT_WRITE));
        }
        return;
    }
    if (id < X_TOUCH4 || id > X_COW) return;

    // Guard gaps keep adjacent operations in distinct VMAs. Aligned, equal-size
    // default/huge/nohuge ranges bound the maximum folio order to 256 KiB.
    unsigned n = id == X_PROTECT ? 1 : extra_cases[id].n;
    size_t bytes = extra_bytes(id);
    CHECK(n <= COUNT(blocks));
    if (id != X_COW) {
        arena_size = 2 * bytes * n + 4096;
        arena = mmap(NULL, arena_size, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        CHECK(arena != MAP_FAILED);
    }
    for (unsigned i = 0; i < n; i++) {
        if (id == X_COW) {
            blocks[i] = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE, file, 0);
            CHECK(blocks[i] != MAP_FAILED);
            for (size_t j = 0; j < bytes; j += 4096) sink += ((volatile unsigned char *)blocks[i])[j];
            continue;
        }
        size_t pad = bytes - ((uintptr_t)arena & (bytes - 1));
        blocks[i] = arena + pad + 2 * i * bytes;
        CHECK(!mprotect(blocks[i], bytes, PROT_READ | PROT_WRITE));
        if (id != X_DEFAULT) CHECK(!madvise(blocks[i], bytes, id == X_HUGE ? MADV_HUGEPAGE : MADV_NOHUGEPAGE));
        if (id == X_RELEASE || id == X_PROTECT) extra_touch(blocks[i], bytes);
    }
}

static void extra_run(unsigned id)
{
    static const size_t sizes[] = {4 * KB, 16 * KB, 32 * KB, 64 * KB};
    unsigned n = extra_cases[id].n;
    struct stat st;
    uint32_t seed = 1, index = 0;
    if (id == X_CHASE) {
        for (unsigned i = 0; i < n; i++) index = chain[index];
        sink = index;
        return;
    }
    for (unsigned i = 0; i < n; i++) {
        switch (id) {
        case X_FSTAT: CHECK(!fstat(file, &st)); break;
        case X_LEAF: CHECK(!fstatat(leaf_dir, "linker64", &st, 0)); break;
        case X_DEEP: CHECK(!fstatat(root_dir, path + 1, &st, 0)); break;
        case X_ERO_READ: CHECK(pread(file, buf, 4096, (extra_rand(&seed) >> 24) * 4096) == 4096); break;
        case X_ERO_MAP: index += ero_map[extra_rand(&seed) >> 12]; break;
        case X_FAULT4: case X_FAULT16: case X_FAULT32: case X_FAULT64:
            faults(sizes[id - X_FAULT4], 0); break;
        case X_TOUCH4: case X_TOUCH64: case X_TOUCH256: case X_DEFAULT: case X_HUGE: case X_COW:
            extra_touch(blocks[i], extra_bytes(id)); break;
        case X_RELEASE: CHECK(!munmap(blocks[i], extra_bytes(id))); break;
        case X_VMA:
            index = extra_rand(&seed) >> 24;
            CHECK(!mprotect(blocks[index], 4096, PROT_READ));
            CHECK(!mprotect(blocks[index], 4096, PROT_READ | PROT_WRITE));
            break;
        case X_PROTECT:
            CHECK(!mprotect(blocks[0], 64 * KB, PROT_READ));
            CHECK(!mprotect(blocks[0], 64 * KB, PROT_READ | PROT_WRITE));
            break;
        // 128 KiB initial + 24 batches of (128 KiB + 4 KiB sync preparation).
        case X_WRITE: CHECK(pwrite(cache_fd, payload, 4096, i * 4096) == 4096); break;
        case X_SYNC: CHECK(!fdatasync(sync_fd)); break;
        case X_RANDOM: CHECK(pread(cache_fd, buf, 4096, (extra_rand(&seed) >> 27) * 4096) == 4096); break;
        }
    }
    sink = index;
}

static void extra_finish(unsigned id)
{
    if (id == X_COW) {
        for (unsigned i = 0; i < extra_cases[id].n; i++) CHECK(!munmap(blocks[i], extra_bytes(id)));
    } else if (id == X_VMA || (id >= X_TOUCH4 && id <= X_PROTECT)) {
        CHECK(!munmap(arena, arena_size)); // Includes untouched guard gaps and any release holes.
    }
}
