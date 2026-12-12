#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Record three independent SM8850 runs or compare two groups of saved runs."""
import argparse
import csv
import datetime
import hashlib
import io
import json
import pathlib
import shlex
import statistics
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
BINARY = ROOT / 'work/tools/luna-mi17-bench-v1'
REMOTE = '/data/local/tmp/' + BINARY.name
TESTS = ('user_control gettid stat open_close map_unmap fault_256k_nohuge '
         'fault_256k_default fault_4m_default pread_4k pread_64k unix_4k '
         'epoll_eventfd futex_roundtrip binder_version binder_ping').split()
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
for f in /sys/class/power_supply/battery/{temp,status,capacity} /sys/block/zram0/comp_algorithm \
 /sys/kernel/mm/transparent_hugepage/{enabled,defrag,hugepages-{16,32,64,2048}kB/enabled} \
 /sys/devices/system/cpu/cpufreq/policy{0,6}/{related_cpus,scaling_governor,scaling_max_freq,cpuinfo_max_freq} \
 /sys/devices/system/cpu/cpu{4,7}/regs/identification/midr_el1; do
    echo "$f=$(cat "$f")"
done
'''
BATTERY = '/sys/class/power_supply/battery/'


def parse(raw):
    samples = {}
    for row in csv.DictReader(io.StringIO(raw)):
        key = (int(row['cpu']), row['test'], int(row['round']))
        if key in samples:
            raise ValueError(f'duplicate sample: {key}')
        values = {k: int(v) for k, v in row.items() if k != 'test'}
        if min(values[k] for k in ('wall_ns', 'thread_ns', 'n')) <= 0:
            raise ValueError(f'invalid sample: {key}')
        samples[key] = values
    if set(samples) != {(c, t, r) for c in (4, 7) for t in TESTS for r in range(12)}:
        raise ValueError('incomplete or unknown benchmark run')
    return samples


def summary(raw):
    rows = parse(raw)
    result = {}
    for cpu in (4, 7):
        for test in TESTS:
            batches = [rows[cpu, test, r] for r in range(1, 12)]  # round 0 warms caches
            if len({b['n'] for b in batches}) != 1:
                raise ValueError('different batch sizes')
            def series(key):
                return [b[key] / b['n'] for b in batches]
            wall = series('wall_ns')
            m = statistics.median(wall)
            result[f'{cpu}:{test}'] = dict(ns=m, p90_ns=sorted(wall)[9],
                mad_pct=100 * statistics.median(abs(x - m) for x in wall) / m,
                thread_ns=statistics.median(series('thread_ns')),
                cycles=statistics.median(series('cycles')) or None,
                minflt=statistics.median(series('minflt')))
    return result


def snapshot(adb):
    info = dict(s.split('=', 1) for s in adb('shell', 'su -c ' + shlex.quote(PROBE)).splitlines() if '=' in s)
    if (info['device'], info['soc'], info['boot'], info['page']) != ('pudding', 'SM8850', '1', '4096'):
        raise ValueError('requires a booted Xiaomi 17 SM8850 with 4K pages')
    return info


def environment(info):
    keys = ('device', 'soc', 'ota', 'page', 'state', 'thermal', BATTERY + 'status')
    return {k: v for k, v in info.items() if k in keys or k.endswith(
        ('/scaling_max_freq', '/scaling_governor', '/enabled', '/defrag'))}


def record(args, first=None):
    def adb(*cmd, timeout=15):
        return subprocess.run([args.adb, '-s', args.serial, *cmd], check=True, timeout=timeout,
                              stdout=subprocess.PIPE, text=True, encoding='utf-8').stdout.strip()

    sha = hashlib.sha256(BINARY.read_bytes()).hexdigest()
    start = datetime.datetime.now(datetime.timezone.utc)
    before = snapshot(adb)
    print(before['release'], before['state'], before[BATTERY+'status'], before[BATTERY+'temp'], flush=True)
    if float(before['uptime']) < 300:
        raise ValueError('defer benchmark until at least five minutes after boot')
    if first and (sha != first['binary_sha256'] or before['release'] != first['before']['release']
                  or environment(before) != environment(first['before'])):
        raise ValueError('series interrupted: binary, kernel or environment changed')
    if int(before['thermal']) >= 2 or int(before[BATTERY+'temp']) >= 380:
        raise ValueError('device too warm; defer benchmark')
    if int(before[BATTERY+'capacity']) < 15:
        raise ValueError('low battery; defer benchmark')
    adb('shell', f'test ! -e {REMOTE} && test ! -L {REMOTE}')
    adb('push', str(BINARY), REMOTE)
    def verify():
        if adb('shell', f'sha256sum {REMOTE}').split()[0] != sha:
            raise ValueError('unexpected remote file; refusing execution or removal')
    try:
        verify()
        adb('shell', f'chmod 700 {REMOTE}')
        raw = adb('shell', 'timeout -k 2 90 ' + REMOTE, timeout=100)
    finally:
        verify()
        adb('shell', 'rm ' + REMOTE)
    after = snapshot(adb)
    if before['release'] != after['release'] or float(after['uptime']) < float(before['uptime']):
        raise ValueError('kernel changed during recording')
    data = dict(start_utc=start.isoformat(), binary_sha256=sha, before=before, after=after,
                csv=raw, summary=summary(raw))
    out = ROOT / 'evidence/device' / start.strftime('mi17-%Y%m%dT%H%M%SZ.json')
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2)
        stream.write('\n')
    print(out)
    return data


def matched(runs, cpu, test):
    # 每轮至少 5 批匹配，且各轮等权。大页成功、回退和混合批次不能互相替代。
    bins = []
    for samples in runs:
        groups = {}
        for r in range(1, 12):
            row = samples[cpu, test, r]
            khz = row['khz_before']
            if khz > 0 and khz == row['khz_after']:
                faults = row['minflt'] / row['n'] if test.startswith('fault_') else None
                groups.setdefault((khz, faults), []).append(row['wall_ns'] / row['n'])
        bins.append(groups)
    keys = set.intersection(*(set(g) for g in bins))
    if not keys:
        return None
    key = max(keys, key=lambda k: (min(len(g[k]) for g in bins), k))
    counts = [len(g[key]) for g in bins]
    if min(counts) < 5:
        return None
    return key, counts, [statistics.median(g[key]) for g in bins]


def compare(base, new):
    runs = base + new
    if min(len(base), len(new)) < 3:
        raise ValueError('need at least three independent runs per kernel')
    if len({x['start_utc'] for x in runs}) != len(runs):
        raise ValueError('duplicate run')
    if len({x['binary_sha256'] for x in runs}) != 1:
        raise ValueError('benchmark binary mismatch')
    for group in (base, new):
        if len({x[t]['release'] for x in group for t in ('before', 'after')}) != 1:
            raise ValueError('mixed kernel releases within group')
    for x in runs:
        display_identity(x)
        if float(x['before']['uptime']) < 300:
            raise ValueError('exclude early boot runs from steady-state comparison')
        for t in ('before', 'after'):
            if environment(x[t]) != environment(base[0]['before']):
                raise ValueError('device, OTA or runtime environment mismatch')
    rows = [parse(x['csv']) for x in runs]
    print('cpu:test                    base ns/op   new ns/op   delta+%  matched batches; run medians (ns/op)')
    for cpu in (4, 7):
        for test in TESTS:
            name = f'{cpu}:{test}'
            match = matched(rows, cpu, test)
            if not match:
                print(f'{name:25} insufficient matching batches')
                continue
            (khz, faults), counts, medians = match
            a = statistics.median(medians[:len(base)])
            b = statistics.median(medians[len(base):])
            path = '' if faults is None else f' faults/op={faults:g}'
            print(f'{name:25} {a:11.2f} {b:11.2f} {100*(1-b/a):+8.2f}% '
                  f'@{khz}kHz{path} n={counts};', [round(x, 2) for x in medians])


def display_identity(x):
    print(x['start_utc'], x['before']['release'], 'uptime', x['before']['uptime'],
          '->', x['after']['state'], x['after'][BATTERY+'temp'])


def record_series(args):
    first = None
    for i in range(3):
        print(f'Run {i+1}/3', flush=True)
        data = record(args, first)
        first = first or data
        display_identity(data)
        if environment(data['after']) != environment(first['before']):
            raise ValueError('runtime environment changed; retained partial evidence')
        print('cpu:test                     ns/op    MAD%    p90 batch   cycles/op  faults/op')
        for k, v in data['summary'].items():
            print(f"{k:25} {v['ns']:9.2f} {v['mad_pct']:7.2f} {v['p90_ns']:12.2f} "
                  f"{v['cycles'] if v['cycles'] else '-':>11} {v['minflt']:10.2f}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb', default='adb')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--serial', help='upload, run as shell, then remove the verified benchmark only')
    group.add_argument('--compare', type=pathlib.Path, nargs='+', metavar='BASE')
    parser.add_argument('--new', type=pathlib.Path, nargs='+', metavar='NEW')
    args = parser.parse_args()
    if args.serial:
        if args.new:
            parser.error('--new requires --compare')
        record_series(args)
    elif not args.new or min(len(args.compare), len(args.new)) < 3:
        parser.error('use --compare BASE1 BASE2 BASE3 --new NEW1 NEW2 NEW3')
    else:
        compare(*([json.loads(p.read_text(encoding='utf-8')) for p in group_paths]
                  for group_paths in (args.compare, args.new)))
