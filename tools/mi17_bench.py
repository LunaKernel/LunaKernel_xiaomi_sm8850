#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Record or compare Xiaomi 17 runs; fixed microbenchmarks and dynamic WALT are separate cohorts."""
import argparse
from collections import Counter
import csv
import datetime
import hashlib
import io
import itertools
import json
import pathlib
import re
import shlex
import statistics
import subprocess
import time
import zipfile

if __package__:
    from . import mi17_condition as condition
    from . import mi17_window as window
else:
    import mi17_condition as condition
    import mi17_window as window

ROOT = pathlib.Path(__file__).resolve().parents[1]
BINARY = ROOT / 'work/tools/luna-mi17-bench-v2'
CONTROL = ROOT / 'tools/mi17_control.sh'
POLICY = '/sys/devices/system/cpu/cpufreq/policy'
CLOCKS = {0: 2496000, 6: 2880000}
REMOTE = '/data/local/tmp/' + BINARY.name
TESTS = ('user_control gettid stat open_close map_unmap fault_256k_nohuge '
         'fault_256k_default fault_4m_default pread_4k pread_64k unix_4k '
         'epoll_eventfd futex_roundtrip binder_version binder_ping').split()
DYNAMIC = ('user_control gettid stat map_unmap fault_256k_default wake_gettid binder_version '
           'binder_ping binder_ping_4k futex_roundtrip futex_cross sleep_500us').split()
FIXED = TESTS + ('pread_16k clock_syscall sleep_500us vma_split_merge '
                 'futex_wake_empty pipe_64 unix_64 wake_gettid futex_cross binder_ping_4k '
                 'pageout_256k refault_256k fstat_fd stat_leaf stat_deep erofs_rand_4k erofs_mmap_hot '
                 'fault_4k_default fault_16k_default fault_32k_default fault_64k_default touch_4k '
                 'touch_64k touch_256k touch_256k_aligned_default touch_256k_aligned_huge release_256k '
                 'mprotect_64k touch_cow_64k chase_4m f2fs_pwrite_4k f2fs_fdatasync f2fs_rand_4k').split()
LOADS = ('idle', 'cpu', 'stream', 'write', 'sync', 'wait')
PROBES = dict(stat=512, touch_cow_64k=48, mprotect_64k=384, chase_4m=4096, binder_plain=128, binder_object=128)
DIAG = {f'{probe}_{load}': n for probe, n in PROBES.items() for load in LOADS}
DIAG.update({f'stat_{load}_{delay}ms': PROBES['stat'] for delay in (5, 20, 100) for load in ('write', 'sync')})
PEER = ('futex_roundtrip', 'futex_cross')
PEER_COLUMNS = ('round cpu test n wall_ns thread_ns khz_before khz_after minflt involuntary majflt voluntary '
                'nice p95_ns p99_ns supported peer_cpu peer_ns peer_khz_before peer_khz_after').split()
COST = ('wall_ns', 'thread_ns')
PEER_COST = COST + ('peer_ns', 'total_cpu_ns')
PATHS = dict(lookup_first=128, lookup_repeat=128, lookup_hit=128, vma_split_merge=512, vma_teardown=1)
RENAME = dict(rename_move=31, rename_exchange=31, rename_exists=31)
PATH_COLUMNS = ('round cpu test n wall_ns thread_ns khz_before khz_after minflt involuntary majflt voluntary '
                'nice supported').split()
SUITES = {'legacy': TESTS, 'fixed': FIXED, 'dynamic': DYNAMIC, 'diag': list(DIAG), 'peer': PEER,
          'paths': list(PATHS), 'rename': list(RENAME)}
CLAMPED = ('fixed', 'diag', 'peer', 'window', 'paths', 'rename', 'condition')
PREFLIGHT = ('window', 'rename', 'condition')
IDENTIFIED = PREFLIGHT + ('paths', 'peer')
SWAP = ('pageout_256k', 'refault_256k')
TAIL = ('binder_ping', 'binder_ping_4k', 'futex_roundtrip', 'futex_cross', 'sleep_500us') + tuple(
    t for t in DIAG if t.startswith('binder_'))
DIAG_BINARY = BINARY.with_name('luna-mi17-diag-v1')
PEER_BINARY = BINARY.with_name('luna-mi17-peer-v1')
# No serial, app names, process lists or full command line in the evidence.
PROBE = '''
set -e
echo device=$(getprop ro.product.device)
echo soc=$(getprop ro.soc.model)
echo ota=$(getprop ro.build.version.incremental)
echo boot=$(getprop sys.boot_completed)
echo release=$(uname -r)
echo version=$(cat /proc/version)
echo page=$(getconf PAGE_SIZE)
echo uptime=$(cut -d' ' -f1 /proc/uptime)
echo state=$(dumpsys power | sed -n 's/.*mWakefulness=//p' | sed -n '1p')
echo thermal=$(dumpsys thermalservice | sed -n 's/.*Thermal Status: //p' | sed -n '1p')
echo cpu_psi=$(sed -n '1p' /proc/pressure/cpu)
echo memory=$(grep -E '^(MemAvailable|AnonHugePages|SwapFree):' /proc/meminfo)
echo thp_stats=$(grep -E '^thp_fault_(alloc|fallback) ' /proc/vmstat)
echo selinux=$(getenforce)
echo online=$(cat /sys/devices/system/cpu/online)
echo vm=$(grep -E '^(pgfault|pgmajfault|pswpin|pswpout|compact_stall|allocstall_normal) ' /proc/vmstat)
echo zram_only=$(awk 'NR==2 && $1 ~ /zram0$/ {z=1} END {print (z && NR==2)+0}' /proc/swaps)
echo cpu_stat=$(grep -E '^cpu[4567] ' /proc/stat)
for z in 13 26 78; do
    dir=/sys/class/thermal/thermal_zone$z
    echo zone$z=$(cat "$dir/type" "$dir/temp")
done
for f in /sys/class/power_supply/battery/{temp,status,capacity,current_now,voltage_now,charge_counter} \
 /sys/block/zram0/{comp_algorithm,mm_stat,stat} /proc/pressure/{memory,io} \
 /sys/kernel/mm/transparent_hugepage/hugepages-{16,32,64,2048}kB/stats/anon_fault_{alloc,fallback} \
 /sys/kernel/mm/transparent_hugepage/{enabled,defrag,hugepages-{16,32,64,2048}kB/enabled} \
 /sys/devices/system/cpu/cpufreq/policy{0,6}/{related_cpus,scaling_driver,scaling_governor,scaling_min_freq,scaling_max_freq,cpuinfo_max_freq,scaling_available_frequencies,stats/total_trans,stats/time_in_state} \
 /sys/devices/system/cpu/cpu{4,7}/regs/identification/midr_el1; do
    echo "$f=$(tr '\\n' ' ' < "$f" | sed 's/ *$//')"
done
'''
BATTERY = '/sys/class/power_supply/battery/'


def diag_order():
    # 复现设备端独立的轮换，不能让调序或重复行悄悄通过矩阵校验。
    seed = 17
    for r in range(12):
        for side in range(2):
            cpu = 7 if (r + side) % 2 else 4
            cells = list(DIAG)
            for i in range(len(cells) - 1, 0, -1):
                seed = (seed * 1664525 + 1013904223) & 0xffffffff
                j = seed * (i + 1) >> 32
                cells[i], cells[j] = cells[j], cells[i]
            for slot, test in enumerate(cells):
                yield (cpu, test, r), slot


def validate_diag(key, row, expected):
    _, test, _ = key
    if (key, row['slot']) != expected or row['n'] != DIAG[test] or not row['load_ns']:
        raise ValueError(f'diagnostic protocol mismatch: {key}')
    delay = re.search(r'_(\d+)ms$', test)
    if delay and row['gap_ns'] < int(delay[1]) * 1000000:
        raise ValueError('short stimulus delay')
    if row['ref_acks'] and not test.startswith('binder_object_'):
        raise ValueError('object notifications outside object probe')


def validate_peer(key, row, index):
    r, slot = divmod(index, 4)
    cpu = 7 if (r + slot // 2) % 2 else 4
    peer = 11 - cpu if slot % 2 else (5 if cpu == 4 else 6)
    if (key != (cpu, PEER[slot % 2], r) or row['n'] != 384 or row['peer_cpu'] != peer
            or row['peer_ns'] <= 0 or row['p99_ns'] > row['wall_ns']):
        raise ValueError(f'peer protocol mismatch: {key}')
    if not (row['peer_khz_before'] == row['peer_khz_after'] == CLOCKS[0 if peer < 6 else 6]):
        raise ValueError(f'peer frequency drift: {key}')
    # 必须同批相加后再计算分位数和慢批，不能相加两端的中位数。
    row['total_cpu_ns'] = row['thread_ns'] + row['peer_ns']


def path_order(mode='paths'):
    blocks = ([(t,) for t in RENAME] if mode == 'rename' else
              [('lookup_first', 'lookup_repeat'), ('lookup_hit',), ('vma_split_merge',), ('vma_teardown',)])
    for r in range(12):
        shift = r % len(blocks)
        for cpu in ((7, 4) if r % 2 else (4, 7)):
            for block in blocks[shift:] + blocks[:shift]:
                for name in block:
                    yield cpu, name, r


def parse(raw, mode='legacy'):
    if mode == 'condition':
        return condition.parse(raw, CLOCKS)
    samples = {}
    work = {'paths': PATHS, 'rename': RENAME}.get(mode)
    order = path_order(mode) if work else window.order() if mode == 'window' else diag_order()
    reader = csv.DictReader(io.StringIO(raw))
    if (mode == 'window') != (reader.fieldnames in (window.COLUMNS, window.V2_COLUMNS)):
        raise ValueError('window columns do not match mode')
    if (mode == 'peer') != (reader.fieldnames == PEER_COLUMNS) or bool(work) != (reader.fieldnames == PATH_COLUMNS):
        raise ValueError(f'{mode} columns do not match mode')
    for row in reader:
        if mode in ('peer', 'window', 'paths', 'rename') and (None in row or None in row.values()):
            raise ValueError(f'malformed {mode} sample')
        key = (int(row['cpu']), row['test'], int(row['round']))
        if key in samples:
            raise ValueError(f'duplicate sample: {key}')
        values = {k: int(v) for k, v in row.items() if k != 'test'}
        if values['n'] <= 0 or (values.get('supported', 1) and min(values['wall_ns'], values['thread_ns']) <= 0):
            raise ValueError(f'invalid sample: {key}')
        if mode != 'legacy':
            if values['supported'] not in (0, 1) or any(v < 0 for k, v in values.items() if k != 'nice'):
                raise ValueError(f'invalid counters: {key}')
            if not values['supported'] and key[1] not in SWAP and not key[1].startswith(('erofs_', 'f2fs_')):
                raise ValueError('mandatory test skipped')
            if not values['khz_before'] or not values['khz_after']:
                raise ValueError('missing frequency')
            if values['nice'] != (-10 if mode in CLAMPED else 0):
                raise ValueError('priority changed')
            if mode in CLAMPED and not (values['khz_before'] == values['khz_after'] == CLOCKS[0 if key[0] == 4 else 6]):
                raise ValueError(f'frequency drift: {key}')
            if key[1] in TAIL and not 0 < values['p95_ns'] <= values['p99_ns']:
                raise ValueError('missing request latency')
            if mode == 'diag':
                validate_diag(key, values, next(order, None))
            elif mode == 'peer':
                validate_peer(key, values, len(samples))
            elif mode == 'window':
                window.validate(key, values, next(order, None))
            elif work and (key != next(order, None) or values['n'] != work[key[1]]):
                raise ValueError(f'{mode} order or work mismatch: {key}')
        samples[key] = values
    if mode == 'window':
        if next(order, None) is not None:
            raise ValueError('incomplete window run')
    elif set(samples) != {(c, t, r) for c in (4, 7) for t in SUITES[mode] for r in range(12)}:
        raise ValueError('incomplete or unknown benchmark run')
    return samples


def usable(row, test):
    return row.get('supported', 1) and (test not in SWAP or row['evicted'] == 64)


def summary(raw, mode='legacy'):
    rows = parse(raw, mode)
    if mode == 'condition':
        return condition.summary([rows])
    if mode == 'window':
        return window.summarize([rows])
    result = {}
    for cpu in (4, 7):
        for test in SUITES[mode]:
            batches = [rows[cpu, test, r] for r in range(1, 12)]  # round 0 warms caches
            if len({b['n'] for b in batches}) != 1:
                raise ValueError('different batch sizes')
            batches = [b for b in batches if usable(b, test)]
            if len(batches) < 5:
                result[f'{cpu}:{test}'] = dict(valid=len(batches), ns=None)
                continue
            def series(key):
                return [b[key] / b['n'] for b in batches]
            wall = series('wall_ns')
            m = statistics.median(wall)
            result[f'{cpu}:{test}'] = dict(ns=m, valid=len(batches), p90_ns=sorted(wall)[(9 * len(wall)-1)//10],
                mad_pct=100 * statistics.median(abs(x - m) for x in wall) / m,
                thread_ns=statistics.median(series('thread_ns')),
                cycles=None if mode in ('diag', 'peer', 'paths', 'rename') else statistics.median(series('cycles')) or None,
                minflt=statistics.median(series('minflt')))
            if mode != 'legacy':
                values = result[f'{cpu}:{test}']
                if mode == 'peer':
                    values.update(peer_ns=statistics.median(series('peer_ns')),
                                  total_cpu_ns=statistics.median(series('total_cpu_ns')),
                                  peer_cpu=batches[0]['peer_cpu'], khz=batches[0]['khz_before'],
                                  peer_khz=batches[0]['peer_khz_before'])
                if mode == 'diag':
                    values.update(load_ns=statistics.median(b['load_ns'] for b in batches),
                                  gap_ns=statistics.median(b['gap_ns'] for b in batches),
                                  ref_acks=sum(b['ref_acks'] for b in batches))
                values.update(instructions=None if mode in ('diag', 'peer', 'paths', 'rename') else statistics.median(series('instructions')) or None,
                              majflt=statistics.median(series('majflt')),
                              preempted=sum(b['involuntary'] > 0 for b in batches))
                if test in TAIL:
                    for k in ('p95_ns', 'p99_ns'):
                        values[k] = statistics.median(b[k] for b in batches)
    return result


def snapshot(adb, extra=''):
    probe = 'su -c ' + shlex.quote(extra + PROBE)
    info = dict(s.split('=', 1) for s in adb('shell', probe).splitlines() if '=' in s)
    check_device(info)
    return info


def check_device(info):
    if tuple(info.get(k) for k in ('device', 'soc', 'boot', 'page', 'ota', 'selinux', 'online')) != (
            'pudding', 'SM8850', '1', '4096', 'OS4.0.8.0.XPCCNXM', 'Enforcing', '0-7'):
        raise ValueError('requires a booted Xiaomi 17 SM8850 OTA08 with 4K pages, SELinux and both clusters')


def environment(info):
    keys = ('device', 'soc', 'ota', 'page', 'state', 'thermal', 'selinux', 'online', 'zram_only', BATTERY + 'status')
    return {k: v for k, v in info.items() if k in keys or k.endswith(
        ('/scaling_min_freq', '/scaling_max_freq', '/scaling_governor', '/scaling_driver', '/related_cpus',
         '/midr_el1', '/comp_algorithm', '/enabled', '/defrag'))}


def ready(info):
    if not 0 < float(info['uptime']) < float('inf') or info.get('boot', '1') != '1':
        raise ValueError('invalid uptime or incomplete boot')
    if not re.fullmatch(r'6\.12\.\d+-android16-luna-g[0-9a-f]{8}-4k', info['release']):
        raise ValueError('unexpected kernel identity')
    if info['state'] != 'Awake' or int(info['thermal']) >= 2 or int(info[BATTERY+'temp']) >= 380:
        raise ValueError('device asleep or too warm; defer benchmark')
    if int(info[BATTERY+'capacity']) < 15 or info['zram_only'] != '1':
        raise ValueError('low battery or swap is not exclusively zram0')
    for p, cpus in ((0, '0 1 2 3 4 5'), (6, '6 7')):
        d = f'{POLICY}{p}/'
        if info[d+'related_cpus'] != cpus or info[d+'scaling_governor'] != 'walt':
            raise ValueError('unexpected CPU topology or governor')
        if int(info[d+'scaling_min_freq']) >= int(info[d+'scaling_max_freq']):
            raise ValueError('pre-existing frequency clamp')


def connection(args):
    def adb(*cmd, timeout=15, script=None):
        return subprocess.run([args.adb, '-s', args.serial, *cmd], check=True, timeout=timeout,
                              input=script.encode() if script else None, stdout=subprocess.PIPE).stdout.decode().replace('\r', '').strip()
    return adb


def fixed_script(before, mode='fixed'):
    bounds = []
    for p, target in CLOCKS.items():
        d = f'{POLICY}{p}/'
        lo, hi = (int(before[d + f'scaling_{k}_freq']) for k in ('min', 'max'))
        if not 0 < lo <= target <= hi or str(target) not in before[d+'scaling_available_frequencies'].split():
            raise ValueError('target outside available frequencies or existing limits')
        bounds.append(f'lo{p}={lo} hi{p}={hi}')
    control = ' '.join(bounds) + '\n' + CONTROL.read_text(encoding='utf-8')
    # $! 属于当前 shell；只有受信任的控制脚本获得 root，子进程仍为 uid 2000。
    return f'''set -eu
{REMOTE} {mode if mode in ('rename', 'condition') else 'fixed'} </dev/null &
pid=$!
abort() {{ if [ "$(readlink /proc/$pid/exe)" = {REMOTE} ]; then kill -KILL "$pid"; fi; }}
trap abort EXIT
trap 'exit 1' HUP INT TERM
su -c "pid=$pid; "{shlex.quote(control)} </dev/null
wait "$pid"
trap - EXIT
'''


def validate_control(meta):
    if meta.get('restore') != '0' or not 0 < int(meta['battery_peak']) < 380:
        raise ValueError('missing restore or thermal proof')
    for p, target in CLOCKS.items():
        def read(when, key):
            return meta[f'{when}.{p}.{key}']
        def residency(when):
            return dict(tuple(map(int, item.split(':'))) for item in read(when, 'residency').split())
        a, b = residency('start'), residency('end')
        if (int(read('start', 'transitions')) != int(read('end', 'transitions')) or a.keys() != b.keys()
                or b[target] <= a[target] or any(a[k] != b[k] for k in a if k != target)
                or any(int(read(t, 'actual')) != target for t in ('start', 'end'))):
            raise ValueError(f'policy{p} did not stay at {target} kHz')


def binary(mode):
    # 各模式使用互斥临时产物；peer 不改原 v2/diag 二进制。
    return {'diag': DIAG_BINARY, 'peer': PEER_BINARY, 'window': BINARY.with_name('luna-mi17-window-v2'),
            'condition': BINARY.with_name('luna-mi17-condition-v1'),
            'paths': BINARY.with_name('luna-mi17-paths-v1'), 'rename': BINARY.with_name('luna-mi17-rename-v1')}.get(mode, BINARY)


def execute(adb, mode, before, sha):
    adb('shell', f'test ! -e {REMOTE} && test ! -L {REMOTE}')
    adb('push', str(binary(mode)), REMOTE)
    def verify():
        if adb('shell', f'test -f {REMOTE} && test ! -L {REMOTE} && sha256sum {REMOTE}').split()[0] != sha:
            raise ValueError('unexpected remote file; refusing execution or removal')
    try:
        verify()
        adb('shell', f'chmod 700 {REMOTE}')
        if mode in CLAMPED:
            return adb('shell', '-T', 'sh -s', script=fixed_script(before, mode), timeout=60)
        return adb('shell', f'timeout -k 2 45 {REMOTE} dynamic', timeout=55)
    finally:
        verify()
        adb('shell', 'rm ' + REMOTE)


def check_temperatures(runs, mode, before=None, *, report=False):
    temps = [int(x[t][BATTERY+'temp']) for x in runs for t in ('before', 'after')]
    if mode == 'condition':
        temps.extend(int(x['control']['battery_peak']) for x in runs)
    if before is not None:
        temps.append(int(before[BATTERY+'temp']))
    span = max(temps) - min(temps)
    if span <= 30:
        return
    if mode != 'window':
        raise ValueError('battery temperature spread exceeds 3 C')
    peak = max(max(temps), max(int(x['control']['battery_peak']) for x in runs))
    if min(temps) <= 0 or peak > 255:
        raise ValueError('window temperature spread exceeds 3 C outside low-temperature range')
    if report:
        print(f'window low-temperature exception: spread={span/10:.1f} C, peak={peak/10:.1f} C <= 25.5 C')


def record(args, first=None):
    adb = connection(args)
    sha = hashlib.sha256(binary(args.mode).read_bytes()).hexdigest()
    start = datetime.datetime.now(datetime.timezone.utc)
    extra = window.IDENTITY if args.mode in IDENTIFIED else ''
    if args.mode == 'condition':
        extra += condition.CONTEXT
    before = snapshot(adb, (window.IDLE if args.mode in PREFLIGHT and not first else '') + extra)
    print(before['release'], before['state'], before[BATTERY+'status'], before[BATTERY+'temp'], flush=True)
    ready(before)
    if before['release'] != args.release:
        raise ValueError('wrong kernel release')
    if first and (sha != first['binary_sha256'] or before['version'] != first['before']['version']
                  or environment(before) != environment(first['before'])):
        raise ValueError('series interrupted: binary, kernel or environment changed')
    if args.mode in CLAMPED:
        fixed_script(before, args.mode)  # 上传前排除不可用频点
    data = dict(start_utc=start.isoformat(), binary_sha256=sha, before=before, mode=args.mode, complete=False,
                controller_sha256=hashlib.sha256(CONTROL.read_bytes()).hexdigest())
    if args.mode in ('condition', 'paths', 'peer'):
        data['series_utc'] = (first or data)['start_utc']
    if args.mode in IDENTIFIED:
        if args.mode in PREFLIGHT and not first:
            window.idle_check(before)
        identity = window.identity(before)
        if ((args.mode in PREFLIGHT and before['notes_sha256'] != args.notes_sha256)
                or (first and identity != window.identity(first['before']))):
            raise ValueError('unexpected kernel notes or changed boot')
        reference = first or (args.repeat_of and args.repeat_of[0])
        if reference and any(data[k] != reference[k] for k in ('binary_sha256', 'controller_sha256')):
            raise ValueError('benchmark or controller changed')
        if args.repeat_of and not first:
            previous = reference['before']
            window.check_repeat(window.identity(previous), identity)
            if environment(previous) != environment(before):
                raise ValueError('repeat environment mismatch')
        if args.repeat_of:
            check_temperatures(args.repeat_of, args.mode, before, report=not first)
    out = ROOT / 'evidence/device' / start.strftime(f'mi17-{args.mode}-%Y%m%dT%H%M%S%fZ.json')
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8') as stream:
        print(out, flush=True)
        try:
            try:
                raw = execute(adb, args.mode, before, sha).splitlines()
                data['control'] = dict(line[1:].split('=', 1) for line in raw if line.startswith('@'))
                data['csv'] = '\n'.join(line for line in raw if not line.startswith('@'))
            finally:
                after = data['after'] = snapshot(adb, extra)
                if args.mode in IDENTIFIED and window.identity(after) != identity:
                    raise ValueError('kernel or boot changed during measurement; verify restoration')
                if environment(before) != environment(after):
                    changed = set(environment(before).items()) ^ set(environment(after).items())
                    raise ValueError(f'verify restoration; environment changed: {changed}')
            ready(after)
            if before['version'] != after['version'] or float(after['uptime']) <= float(before['uptime']):
                raise ValueError('kernel changed during recording')
            if args.mode in CLAMPED:
                validate_control(data['control'])
            if args.mode == 'window' and not data['csv'].startswith(','.join(window.V2_COLUMNS) + '\n'):
                raise ValueError('recording requires the 300 ms window probe')
            data['summary'] = summary(data['csv'], args.mode)
            data['complete'] = True
        finally:
            json.dump(data, stream, indent=2)
            stream.write('\n')
    return data


def batch_groups(runs, cpu, test, dynamic=False, by_fault=True):
    # 每个进程保留完整有效批次；同频、同路径子集只用于单独的可比口径。
    groups = {}
    for i, samples in enumerate(runs):
        for r in range(1, 12):
            row = samples[cpu, test, r]
            khz = row['khz_before']
            if not usable(row, test) or (not dynamic and (khz <= 0 or khz != row['khz_after'])):
                continue
            faults = row['minflt'] / row['n'] if by_fault and test.startswith(('fault_', 'touch_')) else None
            key = (0 if dynamic else khz, faults)
            if key not in groups:
                groups[key] = [[] for _ in runs]
            groups[key][i].append(row)
    return groups


def select_path(groups):
    if not groups:
        return None
    key = max(groups, key=lambda k: (min(map(len, groups[k])), k))
    return key if min(map(len, groups[key])) >= 5 else None


def run_medians(batches, metric):
    return [statistics.median(b[metric] if metric.startswith('p9') else b[metric] / b['n'] for b in run)
            for run in batches]


def matched(runs, cpu, test, dynamic=False, by_fault=True, metric='wall_ns'):
    groups = batch_groups(runs, cpu, test, dynamic, by_fault)
    key = select_path(groups)
    if key is not None:
        return key, list(map(len, groups[key])), run_medians(groups[key], metric)


def cumulative(batches, metric):
    # 慢批阈值只用于解释均值，不丢弃慢批，也不把各批分位数合成全局分位数。
    if metric not in PEER_COST:
        raise ValueError('cumulative cost requires a total time counter')
    if not batches or min(map(len, batches)) < 5:
        return None
    rows = [b for run in batches for b in run]
    ops = sum(b['n'] for b in rows)
    typical = statistics.median(b[metric] / b['n'] for b in rows)
    threshold = 1.25 * typical
    slow = [b for b in rows if b[metric] > threshold * b['n']]
    return dict(ns=sum(b[metric] for b in rows) / ops, ops=ops, batches=len(rows), slow=len(slow),
                threshold_ns=threshold,
                extra_ns=sum(b[metric] - typical * b['n'] for b in slow) / ops,
                runs=[sum(b[metric] for b in run) / sum(b['n'] for b in run) for run in batches])


def report_clocks(name, batches, split):
    # 两个端点不是频率驻留时间；不滤掉跨频批次。
    for group, subset in (('base', batches[:split]), ('new', batches[split:])):
        if subset:
            rows = [b for run in subset for b in run]
            before = Counter(b['khz_before'] for b in rows)
            changed = sum(b['khz_before'] != b['khz_after'] for b in rows)
            print(f'{name:30} {group} kHz at start={dict(sorted(before.items()))} changed={changed}/{len(rows)}')


def report_cost(name, scope, batches, split, allow_delta, metrics=COST):
    def describe(cost):
        if cost is None:
            return 'insufficient'
        return (f"{cost['ns']:.2f} ns/op ops={cost['ops']} slow={cost['slow']}/{cost['batches']} "
                f"extra={cost['extra_ns']:.2f} runs={[round(v, 2) for v in cost['runs']]}")

    for metric in metrics:
        a = cumulative(batches[:split], metric)
        line = f'{name:30} {metric:10} {scope} base={describe(a)}'
        if split < len(batches):
            b = cumulative(batches[split:], metric)
            line += f' new={describe(b)}'
            if allow_delta and a and b:
                # 整组变慢时组内阈值也会升高；只在同路径对照中固定基线阈值。
                limit = a['threshold_ns']
                shifted = sum(row[metric] > limit * row['n'] for run in batches[split:] for row in run)
                line += (f" ({100 * (1 - b['ns'] / a['ns']):+.2f}%)"
                         f" slow_vs_base={shifted}/{b['batches']} (>{limit:.2f} ns/op)")
        print(line)


def show_fault_paths(rows, cpu, test, mode, split):
    paths = batch_groups(rows, cpu, test, mode == 'dynamic')
    for (khz, faults), batches in sorted(paths.items()):
        medians = [round(statistics.median(b['wall_ns'] / b['n'] for b in run), 2) if len(run) >= 5 else None
                   for run in batches]
        clock = f'@{khz}kHz' if khz else 'WALT'
        print(f'  {clock} faults/op={faults:g}, diagnostic ns/op only; base={medians[:split]} new={medians[split:]} '
              f'n={list(map(len, batches))}')


def paired_cost(rows, cpu, left, right, metric):
    # 先按同核、同轮作差，再在进程内取中位数；不能把 55 个批次当 55 次独立运行。
    costs = []
    for r in range(1, 12):
        a, b = rows[cpu, left, r], rows[cpu, right, r]
        if left.startswith('touch_') and (a['minflt'] != a['n'] * 16 or b['minflt'] != b['n'] * 16):
            continue
        costs.append(a[metric] / a['n'] - b[metric] / b['n'])
    return statistics.median(costs) if len(costs) >= 5 else None


def report_diag(rows, split):
    pairs = [(p + '_sync', p + '_write') for p in PROBES]
    pairs.extend((f'stat_sync_{d}ms', f'stat_write_{d}ms') for d in (5, 20, 100))
    pairs.extend((f'binder_object_{l}', f'binder_plain_{l}') for l in LOADS)
    print('paired within run: left minus right in ns/op (+ = slower left); not a kernel delta')
    for cpu in (4, 7):
        acks = [sum(v['ref_acks'] for (c, t, r), v in run.items() if c == cpu and r and
                    t.startswith('binder_object_')) for run in rows]
        print(f'{cpu}:object ref acknowledgements per run: {acks}')
        for left, right in pairs:
            for metric in ('wall_ns', 'thread_ns'):
                costs = [paired_cost(run, cpu, left, right, metric) for run in rows]
                values = [None if v is None else round(v, 2) for v in costs]
                print(f'{cpu}:{left} - {right} {metric}: base={values[:split]} new={values[split:]}')


def process_sensitivity(a, b, ops):
    """两组按时间排序的五进程总耗时；每进程工作量相同，返回 ns/op。"""
    if len(a) != 5 or len(b) != 5 or ops <= 0:
        raise ValueError('requires five process totals per group and positive workload')
    # 每侧 5^5 个有序重抽结果，按整数总耗时合并等值项，保留重数。
    # 两侧独立抽取；同进程内的核、载荷和轮次已合计，不能拆开抽。
    left, right = (Counter(map(sum, itertools.product(v, repeat=5))) for v in (a, b))
    weights = Counter()
    for x, nx in left.items():
        for y, ny in right.items():
            weights[x-y] += nx * ny
    ordered = sorted(weights)

    def quantile(per_mille):
        # 经验分布逆 CDF，取累计权重第一次达到分位点的位置。
        rank = (5**10 * per_mille + 999) // 1000
        for value in ordered:
            rank -= weights[value]
            if rank <= 0:
                return value / (5 * ops)

    # 相邻进程可能同受干扰。两侧各去掉一个连续块，穷举所有位置，不择优。
    def omit(width):
        def remaining(v):
            return [sum(v) - sum(v[i:i+width]) for i in range(6 - width)]
        gaps = [(x - y) / ((5 - width) * ops) for x in remaining(a) for y in remaining(b)]
        return min(gaps), max(gaps)

    return dict(delta=(sum(a) - sum(b)) / (5 * ops),
                shift=statistics.median(x - y for x in a for y in b) / ops,
                band=(quantile(25), quantile(975)), single=omit(1), adjacent=omit(2))


def report_context(groups):
    # PSI 覆盖采样窗口，可能包含负载本身的影响；只提示环境差异，不据此删样或回归校正。
    def psi(run):
        before, after = run['before'], run['after']
        ticks = [re.search(r'\btotal=(\d+)\b', t.get('cpu_psi', '')) for t in (before, after)]
        if not all(ticks):
            return None
        us = int(ticks[1][1]) - int(ticks[0][1])
        return us / (10000 * (float(after['uptime']) - float(before['uptime']))) if us >= 0 else None

    for label, values in (
            ('start uptime/s', [[float(r['before']['uptime']) for r in g] for g in groups]),
            ('battery/C', [[int(r[t][BATTERY+'temp'])/10 for r in g for t in ('before', 'after')] for g in groups]),
            ('CPU PSI some %', [[psi(r) for r in g] for g in groups])):
        if any(None in series for series in values):
            print(f'context {label}: unavailable')
            continue
        ranges = [(min(series), max(series)) for series in values]
        separate = max(lo for lo, hi in ranges) > min(hi for lo, hi in ranges)
        print(f'context {label}:', ' '.join(f'[{lo:.2f},{hi:.2f}]' for lo, hi in ranges),
              'DISJOINT (diagnostic only)' if separate else '')


def report_fixed_ping(groups, rows):
    # 只为标准五进程组追加分析，其他组继续使用原始累计报告，不从大组截取五次。
    if any(len(g) != 5 for g in groups):
        print('fixed PING sensitivity skipped: requires five processes in each group')
        return
    tests = ('binder_ping', 'binder_ping_4k')
    sizes = {run[c, t, r]['n'] for run in rows for c in (4, 7) for t in tests for r in range(1, 12)}
    if len(sizes) != 1:
        print('fixed PING sensitivity skipped: unequal workloads across cores or payloads')
        return
    ops = 11 * sizes.pop()
    ordered = []
    for j, group in enumerate(groups):
        try:
            starts = [datetime.datetime.fromisoformat(r['start_utc']) for r in group]
        except (TypeError, ValueError):
            print('fixed PING sensitivity skipped: invalid timestamps')
            return
        if any(t.utcoffset() != datetime.timedelta(0) for t in starts):
            print('fixed PING sensitivity skipped: expected UTC timestamps')
            return
        indices = sorted(range(5), key=starts.__getitem__)
        # 与 record_series 的启动预算一致；不能拼接分散的同版记录当成连续窗口。
        if ((max(starts) - min(starts)).total_seconds() > 150 or
                any(float(group[i]['after']['uptime']) > float(group[k]['before']['uptime'])
                    for i, k in zip(indices, indices[1:]))):
            print('fixed PING sensitivity skipped: inconsistent process window')
            return
        ordered.extend(rows[5*j + i] for i in indices)
    print('fixed PING ns/op; equal cells; 5 whole processes/group in UTC order; thread primary, wall guard')
    report_context(groups)
    if len(groups) == 2:
        print('base minus new: mean saving, median of 25 process differences (HL), empirical process bootstrap '
              '2.5/97.5%, omit one or two adjacent per side; conditional sensitivity only, NOT a boot-level CI')
        if groups[0][0]['before']['release'] == groups[1][0]['before']['release']:
            print('same release: check repeatability, not an optimization')
        for cpu in (4, 7):
            for test in ('user_control', 'gettid', 'futex_wake_empty', 'sleep_500us'):
                v = [sum(run[cpu, test, r]['thread_ns'] for r in range(1, 12)) for run in ordered]
                print(f'control cpu{cpu}:{test} thread saving={100*(1-sum(v[5:])/sum(v[:5])):+.3f}% (not subtracted)')

    def emit(label, values, count):
        a, b = values[:5], values[5:]
        line = f'PING {metric} {label:16} base={sum(a)/(5*count):.2f}'
        if b:
            s = process_sensitivity(a, b, count)
            line += (f" new={sum(b)/(5*count):.2f} saving={s['delta']:+.2f} HL={s['shift']:+.2f}"
                     f" band=[{s['band'][0]:+.2f},{s['band'][1]:+.2f}]"
                     f" single=[{s['single'][0]:+.2f},{s['single'][1]:+.2f}]"
                     f" adjacent=[{s['adjacent'][0]:+.2f},{s['adjacent'][1]:+.2f}]")
        print(line, 'runs=', [round(x/count, 2) for x in values])

    for metric in ('thread_ns', 'wall_ns'):
        totals = [0] * len(ordered)
        for cpu in (4, 7):
            empty, full = ([sum(run[cpu, test, r][metric] for r in range(1, 12)) for run in ordered]
                           for test in tests)
            both = [x+y for x, y in zip(empty, full)]
            totals = [x+y for x, y in zip(totals, both)]
            emit(f'cpu{cpu}:empty', empty, ops)
            emit(f'cpu{cpu}:4k', full, ops)
            emit(f'cpu{cpu}:equal', both, 2 * ops)
            # 每轮两种载荷一样多，累计差等于逐轮作差再求和；不是纯复制成本。
            emit(f'cpu{cpu}:4k-empty', [y-x for x, y in zip(empty, full)], ops)
            paired = [paired_cost(run, cpu, tests[1], tests[0], metric) for run in ordered]
            typical = [statistics.median(paired[i:i+5]) for i in range(0, len(paired), 5)]
            print(f'paired cpu{cpu} {metric} 4k-empty median of round medians (not savings):',
                  [round(x, 2) for x in typical])
        emit('all:equal', totals, 4 * ops)


def check_path_peer_groups(groups):
    # 旧组有的只记 release，有的已记录启动身份；不能按同名 release 推断同一构建。
    identities = []
    for group in groups:
        tagged = any('series_utc' in x for x in group)
        if tagged:
            start = min(x['start_utc'] for x in group)
            if any(x.get('series_utc') != start for x in group):
                raise ValueError('mixed collection series')
        if tagged or any(k in x[t] for x in group for t in ('before', 'after')
                         for k in ('slot', 'boot_sha256', 'notes_sha256')):
            identities.append(window.group_identity(group))
        else:
            print('missing boot and kernel notes: descriptive only; image and boot identity unverified')
    if len(identities) == 2:
        a, b = identities
        if (a[0] == b[0] and a[:-1] != b[:-1]) or (a[-1] == b[-1] and a != b):
            raise ValueError('conflicting kernel, slot or boot identity')


def compare(base, new=None, thp_experiment=False, *, window_contrast=False):
    if window_contrast and (not base or not new or base[0].get('mode') != 'window'):
        raise ValueError('window contrast requires two window series')
    groups = (base,) if new is None else (base, new)
    runs = base + (new or [])
    if min(map(len, groups)) < 3:
        raise ValueError('need at least three independent runs per kernel')
    if len({x['start_utc'] for x in runs}) != len(runs):
        raise ValueError('duplicate run')
    if len({x['binary_sha256'] for x in runs}) != 1:
        raise ValueError('benchmark binary mismatch')
    mode = base[0].get('mode', 'legacy')
    if mode in ('peer', 'window', 'paths', 'rename', 'condition') and (thp_experiment or not base[0].get('controller_sha256')):
        raise ValueError(f'{mode} requires a fixed controller and unchanged policy')
    if any(x.get('mode', 'legacy') != mode or x.get('controller_sha256') != base[0].get('controller_sha256')
           for x in runs):
        raise ValueError('mixed protocols')
    for group in groups:
        if len({(x[t]['release'], x[t].get('version')) for x in group for t in ('before', 'after')}) != 1:
            raise ValueError('mixed kernel releases within group')
        for x in group:
            display_identity(x)
            for t in ('before', 'after'):
                if mode == 'condition':
                    check_device(x[t])
                if environment(x[t]) != environment(group[0]['before']):
                    raise ValueError('device, OTA or runtime environment mismatch')
                if mode != 'legacy':
                    ready(x[t])
            if mode != 'legacy':
                if not x['complete'] or float(x['after']['uptime']) <= float(x['before']['uptime']):
                    raise ValueError('incomplete run')
                if mode in CLAMPED:
                    validate_control(x['control'])
    if mode != 'legacy':
        if len({x['csv'] for x in runs}) != len(runs):
            raise ValueError('duplicate samples')
        # 异版并列只复用单组温度门槛；组间温度单列，不认定为匹配实验。
        for series in (groups if window_contrast else (runs,)):
            check_temperatures(series, mode, report=True)
    diff = set(environment(base[0]['before']).items()) ^ set(environment(groups[-1][0]['before']).items())
    if diff and (not thp_experiment or not all(k.startswith('/sys/kernel/mm/transparent_hugepage/') for k, _ in diff)):
        raise ValueError(f'cross-group environment mismatch: {diff}')
    if thp_experiment:
        print('THP policy experiment, inclusive fault paths:', sorted(diff))
    if mode in ('paths', 'peer'):
        check_path_peer_groups(groups)
    if mode in PREFLIGHT:
        groups = [sorted(g, key=lambda x: datetime.datetime.fromisoformat(x['start_utc'])) for g in groups]
        different = mode == 'rename' and new is not None and base[0]['before']['release'] != new[0]['before']['release']
        window.validate_groups(groups, contrast=window_contrast or different)
        if mode == 'condition':
            for group in groups:
                if any(run.get('series_utc') != group[0]['start_utc'] for run in group):
                    raise ValueError('mixed condition series')
                if not all(re.fullmatch('[0-9a-f]{64}', group[0][key] or '')
                           for key in ('binary_sha256', 'controller_sha256')):
                    raise ValueError('invalid condition probe or controller digest')
    if mode in ('window', 'condition'):
        rows = [[parse(x['csv'], mode) for x in group] for group in groups]
        report_context(groups)
        if mode == 'condition':
            condition.report(rows, groups)
        else:
            window.report(rows, mad, contrast=window_contrast)
        return
    rows = [parse(x['csv'], mode) for x in runs]
    if mode == 'diag':
        report_diag(rows, len(base))
    elif mode == 'peer':
        print('per futex round trip: total_cpu_ns = thread_ns (caller) + peer_ns; '
              'wall and per-batch p95/p99 are separate; both endpoint clocks verified')
    elif mode == 'paths':
        print('lookup: per fstatat; split_merge: per mprotect pair; teardown: per whole arena; '
              'not kernel call counts or asynchronous reclaim CPU')
    elif mode == 'rename':
        print('F2FS same directory: per renameat2, move=NOREPLACE, exchange=EXCHANGE, exists=EEXIST (VFS control)')
    costs = PEER_COST if mode == 'peer' else COST
    print(mode, 'ns/op; MAD% across independent runs; positive delta = lower latency')
    if mode != 'legacy':
        print('all-valid/matched: total ns / ops; slow > 1.25x group batch median; '
              'extra = slow excess over median / all ops (ns/op); runs = per-process means')
    for cpu in (4, 7):
        for test in SUITES[mode]:
            name = f'{cpu}:{test}'
            if len({s[cpu, test, r]['n'] for s in rows for r in range(12)}) != 1:
                raise ValueError('batch sizes changed')
            paths = batch_groups(rows, cpu, test, mode == 'dynamic', not thp_experiment)
            key = select_path(paths)
            if mode != 'legacy':
                # 即使路径不匹配也保留实际分布，不把不同缺页路径的混合值当成同路径收益。
                included = [[b for path in paths.values() for b in path[i]] for i in range(len(rows))]
                if mode == 'dynamic':
                    report_clocks(name, included, len(base))
                if len(paths) > 1 or key is None:
                    report_cost(name, 'all-valid (descriptive)', included, len(base), False, costs)
            if test.startswith(('fault_', 'touch_')) and (len(paths) > 1 or key is None or thp_experiment):
                show_fault_paths(rows, cpu, test, mode, len(base))
            if key is None:
                print(f'{name:30} insufficient matching batches')
                continue
            khz, faults = key
            batches = paths[key]
            counts = list(map(len, batches))
            metrics = costs
            if test in TAIL and mode != 'legacy':
                metrics += ('p95_ns', 'p99_ns')
            clock = f'@{khz}kHz' if khz else 'WALT (all clocks)'
            if mode == 'peer':
                peer = batches[0][0]
                clock += f" peer=CPU{peer['peer_cpu']}@{peer['peer_khz_before']}kHz"
            for metric in metrics:
                medians = run_medians(batches, metric)
                a = statistics.median(medians[:len(base)])
                delta = ''
                if new:
                    b = statistics.median(medians[len(base):])
                    delta = f' -> {b:11.2f} ({100*(1-b/a):+7.2f}%) MAD {mad(medians[len(base):]):.2f}%'
                path = '' if faults is None else f' faults/op={faults:g}'
                print(f'{name:30} {metric:10} {a:11.2f} MAD {mad(medians[:len(base)]):5.2f}%{delta} '
                      f'{clock}{path} n={counts};', [round(x, 2) for x in medians])
            if mode != 'legacy':
                scope = 'matched' if len(paths) > 1 else 'all-valid'
                report_cost(name, scope, batches, len(base), True, costs)
    if mode == 'fixed' and not thp_experiment:
        report_fixed_ping(groups, rows)


def mad(values):
    m = statistics.median(values)
    return 100 * statistics.median(abs(x - m) for x in values) / m


def display_identity(x):
    print(x['start_utc'], x['before']['release'], 'uptime', x['before']['uptime'],
          '->', x['after']['state'], x['after'][BATTERY+'temp'])


def record_series(args):
    runs = getattr(args, 'runs', 3)
    if runs < 3:
        raise ValueError('need at least three independent runs')
    first = None
    results = []
    started = time.monotonic()
    for i in range(runs):
        if time.monotonic() - started > 150:
            raise TimeoutError('series budget exhausted; retained partial evidence')
        print(f'Run {i+1}/{runs}', flush=True)
        data = record(args, first)
        first = first or data
        results.append(data)
        display_identity(data)
        if environment(data['after']) != environment(first['before']):
            raise ValueError('runtime environment changed; retained partial evidence')
        if data.get('mode') == 'condition' or (data.get('mode') == 'window' and args.repeat_of):
            check_temperatures((args.repeat_of or []) + results, data['mode'])
    return results


def load_runs(paths, mode):
    if not mode:
        return [json.loads(p.read_text(encoding='utf-8')) for p in paths]
    if len(paths) != 1 or mode not in (*CLAMPED, 'dynamic'):
        raise ValueError('archive replay requires one ZIP per group and a benchmark mode')
    # 只读本模式的整组记录，不解压或运行归档内的代码。
    with zipfile.ZipFile(paths[0]) as archive:
        names = archive.namelist()
        if len(set(names)) != len(names):
            raise ValueError('duplicate archive member')
        def read(name):
            if name not in names or archive.getinfo(name).file_size > 4 * 1024 * 1024:
                raise ValueError(f'missing or oversized archive member: {name}')
            return archive.read(name)
        files = sorted(n for n in names if n.startswith(f'evidence/device/mi17-{mode}-') and n.endswith('.json'))
        if not 3 <= len(files) <= 9:
            raise ValueError(f'expected 3-9 archived runs for {mode}')
        runs = [json.loads(read(name)) for name in files]
        probe = binary(mode)
        if mode == 'window' and runs[0]['csv'].startswith(','.join(window.COLUMNS) + '\n'):
            probe = probe.with_name('luna-mi17-window-v1')
        program = hashlib.sha256(read(probe.relative_to(ROOT).as_posix())).hexdigest()
        control = hashlib.sha256(read(CONTROL.relative_to(ROOT).as_posix())).hexdigest()
        if any((x['mode'], x['binary_sha256'], x['controller_sha256']) != (mode, program, control) for x in runs):
            raise ValueError('archived mode, binary or controller mismatch')
        return runs


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb', default='adb')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--serial', help='explicitly authorized device only')
    group.add_argument('--compare', type=pathlib.Path, nargs='+', metavar='BASE')
    group.add_argument('--summarize', type=pathlib.Path, nargs='+', metavar='RUN')
    parser.add_argument('--new', type=pathlib.Path, nargs='+', metavar='NEW')
    parser.add_argument('--thp-experiment', action='store_true', help='allow THP policy changes and include all fault paths')
    parser.add_argument('--runs', default=5, type=int, choices=range(3, 10))
    parser.add_argument('--mode', choices=(*CLAMPED, 'dynamic', 'ui'),
                        help='fixed/diag/peer/window/paths/rename/condition clamp both clusters; rename creates temporary files; '
                             'ui controls Settings; offline: select ZIP cohort')
    parser.add_argument('--release', help='required exact expected kernel release for recording')
    parser.add_argument('--notes-sha256', help='window/rename/condition: expected SHA-256 of /sys/kernel/notes')
    parser.add_argument('--repeat-of', nargs=5, type=pathlib.Path, metavar='JSON',
                        help='window/condition: first boot records, require a matching new boot before uploading')
    parser.add_argument('--window-contrast', action='store_true',
                        help='offline only: describe two different window kernels, not a matched experiment')
    args = parser.parse_args()
    if args.window_contrast and not (args.compare and args.new and args.mode in (None, 'window')):
        parser.error('--window-contrast requires --compare BASE... --new NEW... with window records')
    if args.repeat_of and not (args.serial and args.mode in ('window', 'condition')):
        parser.error('--repeat-of is for window or condition recording only')
    if args.notes_sha256 and not (args.serial and args.mode in PREFLIGHT):
        parser.error('--notes-sha256 is for window/rename/condition recording only')
    if args.serial:
        if not args.mode or not args.release or args.new or args.thp_experiment:
            parser.error('record with --serial SERIAL --release RELEASE --mode fixed|dynamic|diag|peer|window|paths|rename|condition|ui')
        if args.mode in PREFLIGHT:
            if args.runs != 5 or not re.fullmatch('[0-9a-f]{64}', args.notes_sha256 or ''):
                parser.error(f'{args.mode} requires --runs 5 and --notes-sha256 SHA256')
            if args.repeat_of:
                args.repeat_of = load_runs(args.repeat_of, None)
                if any(x.get('mode') != args.mode for x in args.repeat_of):
                    parser.error(f'expected first boot {args.mode} records')
                compare(args.repeat_of)
        if args.mode == 'ui':
            import mi17_ui
            def ui_snapshot(adb):
                info = snapshot(adb)
                if info['release'] != args.release:
                    raise ValueError('wrong kernel release')
                return info
            mi17_ui.record_ui(connection(args), ui_snapshot, ROOT, args.runs)
        else:
            current = record_series(args)
            if args.repeat_of:
                compare(args.repeat_of, current)
            else:
                compare(current)
    elif bool(args.compare) != bool(args.new) or args.mode == 'ui' or args.release:
        parser.error('use --summarize RUN... or --compare BASE... --new NEW...; specify --mode only for ZIPs')
    else:
        base = load_runs(args.summarize or args.compare, args.mode)
        new = load_runs(args.new, args.mode) if args.new else None
        if 'component' in base[0]:
            import mi17_ui
            if not new or len(base) != 1 or len(new) != 1 or args.thp_experiment or args.window_contrast:
                parser.error('use --compare UI_BASE --new UI_NEW')
            mi17_ui.compare_ui(base[0], new[0])
        else:
            compare(base, new, args.thp_experiment, window_contrast=args.window_contrast)
