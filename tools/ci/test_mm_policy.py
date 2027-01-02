#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""在宿主机上运行补丁中的实际判定与状态转换，不模拟内核迁移或调度。"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


PATCH = Path(__file__).resolve().parents[2] / 'patches/mm-compaction.patch'


def additions(path):
    block = PATCH.read_text().split(f'+++ b/mm/{path}\n', 1)[1].split('\ndiff --git ', 1)[0]
    return '\n'.join(line[1:] for line in block.splitlines() if line.startswith('+'))


def between(source, start, end):
    pos = source.index(start)
    return source[pos:source.index(end, pos)] + '\n'


# 无内核头文件依赖。自旋锁断言还检查在锁内调用回收检查或同步执行整理。
PRELUDE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <errno.h>
#include <stddef.h>
#include <stdlib.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>
typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t s64, atomic64_t;
#define U32_MAX UINT32_MAX
#define MAX_NR_ZONES 3
#define ZONE_NORMAL 1
#define ATOMIC64_INIT(x) (x)
#define atomic64_read(p) (*(p))
#define atomic64_try_cmpxchg_relaxed(p, old, val) __atomic_compare_exchange_n(p, old, val, 0, 0, 0)
#define ____cacheline_aligned_in_smp
#define __read_mostly
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define likely(x) (x)
#define unlikely(x) (x)
#define migratetype_is_mergeable(t) ((t) < 3)
#define zone_idx(z) ((z) - node.node_zones)
#define current_is_kswapd() releasing_from_reclaim
#define lockdep_assert_held(lock) assert(locked)
#define spin_lock_irqsave(lock, flags) do {(void)(lock); assert(!locked); locked = true; (flags) = 1;} while (0)
#define spin_unlock_irqrestore(lock, flags) do {assert(locked && flags); locked = false;} while (0)
#define time_before(a,b) ((long)((a)-(b)) < 0)
#define msecs_to_jiffies(ms) ((ms) / 4)
#define NODE_DATA(nid) (&node)
#define DEFINE_IRQ_WORK(name, callback) int name
#define irq_work_queue(work) do {(void)(work); ++wakes;} while (0)
#define kthread_should_stop() stopping
#define freezing(task) frozen
#define kswapd_is_running(pgdat) (assert(!locked), reclaim)
#define populated_zone(zone) populated
#define trace_android_vh_mm_customize_zone_can_compact(z,p) (*(p) = permit)
#define trace_android_vh_compaction_exit(...) ((void)0)
#define trace_mm_compaction_kcompactd_wake(...) ((void)0)
#define trace_mm_compaction_mthp(f,h,ms,fs,r) do {assert(!locked && (f) >= 0 && (h) >= 0);} while (0)
#define count_compact_event(...) ((void)0)
#define count_compact_events(...) ((void)0)
#define GFP_KERNEL 0
#define MIGRATE_SYNC_LIGHT 1
struct zone { struct pglist_data *zone_pgdat; int lock; };
typedef struct pglist_data {
    struct zone node_zones[MAX_NR_ZONES];
    int kcompactd_max_order;
    bool proactive_compact_trigger;
} pg_data_t;
struct compact_control {
    struct zone *zone;
    int order, search_order, highest_zoneidx, mode, gfp_mask;
    bool ignore_skip_hint, no_set_skip_hint, whole_zone;
};
enum compact_result {COMPACT_SKIPPED, COMPACT_PARTIAL_SKIPPED, COMPACT_CONTINUE, COMPACT_SUCCESS};
struct kobject;
typedef long ssize_t;
struct kobj_attribute {
    struct { const char *name; int perm; } attr;
    ssize_t (*show)(struct kobject *, struct kobj_attribute *, char *);
    ssize_t (*store)(struct kobject *, struct kobj_attribute *, const char *, size_t);
};
#define __ATTR(n,m,r,w) {{#n,m},r,w}
#define sysfs_emit(buf,...) snprintf(buf,32,__VA_ARGS__)
#define container_of(a,t,m) ((t *)((char *)(a) - offsetof(t,m)))
struct address_space { bool shmem; };
struct folio { bool backed, anon, swapcache, held; struct address_space *mapping; };
#define folio_test_swapbacked(f) ((f)->backed)
#define folio_test_anon(f) ((f)->anon)
#define folio_test_swapcache(f) ((f)->swapcache)
#define folio_trylock(f) (!(f)->held && ((f)->held = true))
#define folio_unlock(f) ((f)->held = false)
#define folio_mapping(f) ((f)->mapping)
#define shmem_mapping(m) (assert(folio->held), (m)->shmem)
static int kstrtoint(const char *s, int base, int *out) {
    char *end;
    long x = strtol(s, &end, base);
    if ((*end && strcmp(end, "\n")) || end == s || x < INT_MIN || x > INT_MAX) return -EINVAL;
    *out = x; return 0;
}
static pg_data_t node;
static unsigned long jiffies;
static int wakes, runs;
static bool locked, stopping, frozen, reclaim, releasing_from_reclaim;
static int drains, cancel;
static void drain_all_pages(struct zone *);
static bool populated = true, permit = true;
static enum compact_result compact_zone(struct compact_control *, void *, bool);
'''

CASES = r'''
static void check_attr(struct kobj_attribute *a, const char *name, const char *initial, int min) {
    char buf[32];
    assert(!strcmp(a->attr.name, name) && a->attr.perm == 0644);
    assert(a->show(NULL, a, buf) == (ssize_t)strlen(initial) && !strcmp(buf, initial));
    assert(a->store(NULL, a, "-1", 2) < 0 && a->store(NULL, a, "junk", 4) < 0);
    assert(a->store(NULL, a, "2147483648", 10) < 0);
    assert(a->show(NULL, a, buf) > 0 && !strcmp(buf, initial));
    assert((a->store(NULL, a, "0", 1) < 0) == (min > 0));
    assert(a->store(NULL, a, "1\n", 2) == 2);
    assert(a->show(NULL, a, buf) == 2 && !strcmp(buf, "1\n"));
    assert(a->store(NULL, a, initial, strlen(initial)) == (ssize_t)strlen(initial));
}
static void mode(int n) {
    const char s[] = {'0' + n, 0};
    assert(mthp_compact_enabled_store(NULL, NULL, s, 1) == (n > 2 ? -EINVAL : 1));
}
static void release(struct zone *z) {
    unsigned long flags;
    spin_lock_irqsave(&z->lock, flags);
    mthp_after_free(z);
    spin_unlock_irqrestore(&z->lock, flags);
}
static void drain_all_pages(struct zone *z) {
    assert(!locked && z == &node.node_zones[1] && mthp_state == MTHP_CANCELLED);
    drains++;
    release(z);
    assert(!mthp_pending());
}
static enum compact_result compact_zone(struct compact_control *cc, void *cap, bool targeted) {
    assert(!locked && targeted && !cap && cc->order == 4 && cc->zone == &node.node_zones[1]);
    assert(mthp_finished(cc) == COMPACT_CONTINUE);
    runs++;
    release(cc->zone);
    node.kcompactd_max_order = 9;
    assert(mthp_finished(cc) == COMPACT_PARTIAL_SKIPPED);
    node.kcompactd_max_order = 0;
    if (cancel) {
        mode(1);
        switch (cancel) {
        case 1: mode(2); break;
        case 2: mode(0); break;
        case 3: mthp_stock[1].large = 2048; break;
        case 4: reclaim = true; break;
        case 5: node.kcompactd_max_order = 9; break;
        case 6: for (int i = 0; i < 202; ++i) mthp_note_alloc(); break;
        case 7: frozen = true; break;
        case 8: stopping = true; break;
        case 9: node.proactive_compact_trigger = true; break;
        case 10: break;
        }
        release(cc->zone);
        assert(mthp_state == MTHP_CANCELLED && mthp_finished(cc) == COMPACT_PARTIAL_SKIPPED);
        return COMPACT_PARTIAL_SKIPPED;
    }
    mthp_stock[1].large = 2048;
    assert(mthp_finished(cc) == COMPACT_SUCCESS);
    return COMPACT_SUCCESS;
}
int main(void) {
    struct zone *z = &node.node_zones[1];
    struct mthp_stock *stock = &mthp_stock[1];
    z->zone_pgdat = &node;
    check_attr(&mthp_enabled_attr, "enabled", "0\n", 0);
    check_attr(&mthp_low_threshold_param.attr, "low_threshold", "32768\n", 0);
    check_attr(&mthp_busy_threshold_param.attr, "busy_threshold", "200\n", 0);
    check_attr(&mthp_ratio_param.attr, "ratio", "16\n", 1);
    struct address_space mapping = {true};
    struct folio file = {.backed = true, .mapping = &mapping};
    assert(!mthp_skip_shmem(&file));
    for (int n = 1; n <= 2; ++n) {
        mode(n);
        assert(mthp_skip_shmem(&file) && !file.held);
        file.anon = true; assert(!mthp_skip_shmem(&file)); file.anon = false;
        file.swapcache = true; assert(!mthp_skip_shmem(&file)); file.swapcache = false;
        file.held = true; assert(mthp_skip_shmem(&file) && file.held); file.held = false;
        mapping.shmem = false; assert(!mthp_skip_shmem(&file) && !file.held); mapping.shmem = true;
    }
    for (int mt = 0; mt < 6; ++mt) {
        for (int i = 0; i <= 10; ++i) {
            mthp_account(z, i, mt, 1);
            assert(stock->small == ((mt < 3 && i < 4) ? 1 << i : 0));
            assert(stock->large == ((mt < 3 && i >= 4) ? 1 << i : 0));
            mthp_account(z, i, mt, -1);
        }
    }
    for (int i = 0; i < 4; ++i) mthp_account(z, i, 0, 1);
    assert(stock->small == 15 && !stock->large);
    for (int i = 0; i < 4; ++i) mthp_account(z, i, 0, -1);
    mthp_account(z, 4, 1, 1); assert(!stock->small && stock->large == 16);
    mthp_account(z, 4, 1, -1); mthp_account(z, 4, 3, 1); assert(!stock->large);
    mthp_account(z, 4, 3, -1); mthp_account(z, 4, 2, 1); assert(stock->large == 16);
    for (int f = 32767; f <= 32785; ++f) for (int h = 0; h <= 2064; h += 16) {
        *stock = (struct mthp_stock){f, h};
        assert(mthp_short(stock, 32768, 16) == (f >= 32768 && h < (f >> 4)));
    }
    u64 window = ((u64)(U32_MAX - 2) << 32) | 200;
    assert(!mthp_busy(window, 2, 200));
    window = mthp_advance(window, 2);
    assert(mthp_busy(window, 2, 200) && !mthp_busy(window, 3, 200));
    assert(mthp_advance(window, 3) == (u64)3 << 32);
    assert(mthp_advance(U32_MAX, 0) == U32_MAX);
    *stock = (struct mthp_stock){32768, 2032};
    jiffies = 100; mode(2); release(z); assert(!wakes);
    mthp_set_online(&node, true);
    mode(0); mode(3); release(z); assert(!wakes && !mthp_compact_mode);
    mode(1); release(z); assert(!wakes);
    mode(2); releasing_from_reclaim = true; release(z); assert(!wakes);
    releasing_from_reclaim = false; mthp_stock[0] = *stock; release(&node.node_zones[0]); assert(!wakes);
    for (int i = 0; i < 202; ++i) mthp_note_alloc();
    release(z); assert(!wakes); jiffies += 6;
    release(z); release(z); assert(wakes == 1 && mthp_pending());
    mode(1); mode(2); mthp_do_work(&node); assert(!runs && !mthp_pending());
    for (int i = 0; i < 7; ++i) {
        release(z); assert(mthp_pending());
        permit = i != 0; reclaim = i == 1; stopping = i == 2; frozen = i == 3;
        populated = i != 4; node.proactive_compact_trigger = i == 5;
        node.kcompactd_max_order = i == 6 ? 9 : 0;
        mthp_do_work(&node); assert(!runs && mthp_state == MTHP_IDLE);
        release(z); assert(!mthp_pending()); jiffies += 125;
    }
    assert(node.kcompactd_max_order == 9); node.kcompactd_max_order = 0;
    for (cancel = 1; cancel <= 10; ++cancel) {
        release(z); mthp_do_work(&node);
        assert(runs == cancel && mthp_state == MTHP_IDLE && drains == (cancel == 10));
        reclaim = frozen = stopping = node.proactive_compact_trigger = false;
        node.kcompactd_max_order = 0;
        stock->large = 2032;
        mode(2); release(z); assert(!mthp_pending());
        jiffies += 125;
    }
    cancel = 0; release(z); mthp_do_work(&node);
    assert(runs == 11 && !mthp_pending() && drains == 1 && mthp_state == MTHP_IDLE);
    jiffies += 125; release(z); assert(!mthp_pending());
    mthp_set_online(&node, false); assert(mthp_state == MTHP_OFFLINE && !locked);
}
'''


class PolicyTests(unittest.TestCase):
    def test_decisions_and_worker_interleavings(self):
        header = additions('mthp_compact.h')
        source = additions('compaction.c')
        c = (PRELUDE + between(header, '#define MTHP_ORDER', '#else') +
             between(source, 'struct mthp_stock mthp_stock', 'static void mthp_wake(') +
             between(source, 'static DEFINE_IRQ_WORK', '#else') +
             between(source, 'static enum compact_result mthp_finished', '#endif') +
             between(source, 'static void mthp_do_work', '#endif') +
             between(source, 'static ssize_t mthp_compact_enabled_show', 'static struct attribute *') + CASES)
        self.assertIn('mapping && !cc->alloc_contig && mthp_skip_shmem(folio)', source)
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / 'policy'
            subprocess.run([os.environ.get('CC', 'cc'), '-std=gnu11', '-Wall', '-Werror', '-O2',
                            '-x', 'c', '-', '-o', exe], input=c, text=True, check=True, timeout=15)
            subprocess.run([exe], timeout=5, check=True)
