#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Record one SM8850 benchmark or compare two saved, unmodified runs."""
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


def record(args):
    def adb(*cmd, timeout=15):
        return subprocess.run([args.adb, '-s', args.serial, *cmd], check=True, timeout=timeout,
                              stdout=subprocess.PIPE, text=True, encoding='utf-8').stdout.strip()

    sha = hashlib.sha256(BINARY.read_bytes()).hexdigest()
    start = datetime.datetime.now(datetime.timezone.utc)
    before = snapshot(adb)
    print(before['release'], before['state'], before[BATTERY+'status'], before[BATTERY+'temp'], flush=True)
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


def matched(rows, new, key):
    # Only use sustained common clock bins. Endpoint samples cannot rule out
    # transitions within a batch; never extrapolate from unmatched frequencies.
    cpu, test = key.split(':')
    def bins(samples):
        groups = {}
        for r in range(1, 12):
            row = samples[int(cpu), test, r]
            khz = row['khz_before']
            if khz > 0 and khz == row['khz_after']:
                groups.setdefault(khz, []).append(row['wall_ns'] / row['n'])
        return groups
    left, right = bins(rows), bins(new)
    n, khz = max(((min(len(left[k]), len(right[k])), k) for k in left.keys() & right.keys()),
                 default=(0, 0))
    if n < 5:
        return 'insufficient'
    first, second = left[khz], right[khz]
    diff = 100 * (1 - statistics.median(second) / statistics.median(first))
    return f'{diff:+.2f}% @{khz}kHz n={len(first)}/{len(second)}'


def display(a, b=None):
    metrics = summary(a['csv'])
    if b:
        if a['binary_sha256'] != b['binary_sha256'] or a['before']['ota'] != b['before']['ota']:
            raise ValueError('benchmark binary or OTA mismatch')
        other = summary(b['csv'])
        base_rows, new_rows = parse(a['csv']), parse(b['csv'])
    runs = [a] if not b else [a, b]
    for x in runs:
        print(x['start_utc'], x['before']['release'], '->', x['after']['state'], x['after'][BATTERY+'temp'])
    for key in ('state', 'thermal', BATTERY+'status', *(k for k in a['before'] if k.endswith('/scaling_max_freq'))):
        if len({x[when][key] for x in runs for when in ('before', 'after')}) > 1:
            print('CAUTION: changed', key)
    print('cpu:test                     ns/op    MAD%    p90 batch   cycles/op  faults/op',
          '  new ns/op  delta+%   new MAD%  cycles+%  same-clock delta+%' if b else '')
    for k, v in metrics.items():
        line = (f"{k:25} {v['ns']:9.2f} {v['mad_pct']:7.2f} {v['p90_ns']:12.2f} "
                f"{v['cycles'] if v['cycles'] else '-':>11} {v['minflt']:10.2f}")
        if b:
            w = other[k]
            line += f" {w['ns']:11.2f} {100*(1-w['ns']/v['ns']):9.2f} {w['mad_pct']:10.2f}"
            if v['cycles'] and w['cycles']:
                line += f" {100*(1-w['cycles']/v['cycles']):10.2f}"
            else:
                line += '          -'
            line += '  ' + matched(base_rows, new_rows, k)
        print(line)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb', default='adb')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--serial', help='upload, run as shell, then remove the verified benchmark only')
    group.add_argument('--compare', type=pathlib.Path, nargs=2, metavar=('BASE', 'NEW'))
    args = parser.parse_args()
    if args.serial:
        display(record(args))
    else:
        display(*(json.loads(p.read_text(encoding='utf-8')) for p in args.compare))
