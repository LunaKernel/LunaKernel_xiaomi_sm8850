# SPDX-License-Identifier: GPL-2.0-only
"""定频 Binder：同版跨启动复测，或显式并列两版实测值，不推断因果。"""
import datetime
import re
from statistics import mean, median

METHODS = ('trace', 'count', 'timed')
CELLS = ((4, ''), (4, '_4k'), (7, ''), (7, '_4k'))
COLUMNS = ('round cpu test n wall_ns thread_ns khz_before khz_after minflt involuntary majflt voluntary '
           'nice p95_ns p99_ns supported prev_ns').split()
V2_COLUMNS = COLUMNS + ['window_ms']
WINDOW_MS = 300
IDENTITY = '''
echo slot=$(getprop ro.boot.slot_suffix)
echo notes_sha256=$(sha256sum /sys/kernel/notes | cut -d' ' -f1)
echo boot_sha256=$(sha256sum /proc/sys/kernel/random/boot_id | cut -d' ' -f1)
'''
# 只在首进程前检查一次。以实际间隔及累计计数器作差，不依赖开机时间或衰减均值。
IDLE = '''
for i in 0 1 2; do
    [ "$i" = 0 ] || sleep 2
    echo idle$i=$(cut -d' ' -f1 /proc/uptime) $(awk '$1=="cpu" {printf "%.0f %s", $2+$3+$4+$5+$6+$7+$8+$9, $5}' /proc/stat) $(sed -n '1s/^some .* total=//p' /proc/pressure/cpu)
done
'''


def idle_check(info):
    samples = [info.get(f'idle{i}', '').split() for i in range(3)]
    for a, b in zip(samples, samples[1:]):
        if len(a) != 4 or len(b) != 4:
            raise ValueError('missing preflight load samples')
        elapsed = float(b[0]) - float(a[0])
        total, idle, psi = (int(y) - int(x) for x, y in zip(a[1:], b[1:]))
        if not (1.9 <= elapsed <= 4 and total > 0 and 0 <= idle <= total and psi >= 0):
            raise ValueError('invalid preflight counters')
        busy, pressure = 100 * (total - idle) / total, psi / (10000 * elapsed)
        print(f'preflight {elapsed:.2f}s: non-idle={busy:.2f}% CPU PSI some={pressure:.2f}%')
        if busy > 20:
            raise ValueError('background load high; defer, no automatic retry')


def identity(info):
    if (not all(re.fullmatch('[0-9a-f]{64}', info.get(k, '')) for k in ('notes_sha256', 'boot_sha256'))
            or info.get('slot') not in ('_a', '_b') or info.get('boot') != '1'):
        raise ValueError('missing kernel, slot or boot identity')
    return (info['release'], info['version'], info['slot'], info['notes_sha256'], info['boot_sha256'])


def group_identity(group):
    ids = {identity(run[t]) for run in group for t in ('before', 'after')}
    if len(ids) != 1:
        raise ValueError('kernel or boot changed within series')
    return ids.pop()


def validate_groups(groups, *, contrast=False):
    identities = []
    for ordered in groups:
        if len(ordered) != 5:
            raise ValueError('expected five processes per boot')
        times = [datetime.datetime.fromisoformat(x['start_utc']) for x in ordered]
        if (any(t.utcoffset() != datetime.timedelta(0) for t in times)
                or (times[-1] - times[0]).total_seconds() > 150
                or any(float(a['after']['uptime']) > float(b['before']['uptime'])
                       for a, b in zip(ordered, ordered[1:]))):
            raise ValueError('inconsistent window timestamps')
        idle_check(ordered[0]['before'])
        if any('idle0' in x['before'] for x in ordered[1:]):
            raise ValueError('mixed collection series')
        identities.append(group_identity(ordered))
    if contrast:
        (rel_a, _, slot_a, notes_a, boot_a), (rel_b, _, slot_b, notes_b, boot_b) = identities
        if slot_a != slot_b or boot_a == boot_b or rel_a == rel_b or notes_a == notes_b:
            raise ValueError('window contrast requires same slot, distinct releases, notes and boots')
    elif len(groups) == 2:
        check_repeat(*identities)


def check_repeat(a, b):
    if a[:-1] != b[:-1] or a[-1] == b[-1]:
        raise ValueError('repeatability requires same kernel and slot, different boot')


def order():
    # 与设备端独立生成序列，每对轮的第二轮反向。
    for r in range(11):
        pair = max(0, r-1) // 2
        reverse = r > 0 and r % 2 == 0
        for i in range(2):
            side = i ^ (pair & 1) ^ reverse
            cpu = (4, 7)[side]
            yield cpu, 'gettid', r
            for j in range(2):
                full = j ^ side ^ ((pair >> 1) & 1) ^ reverse
                for k in ((2, 1, 0) if reverse else (0, 1, 2)):
                    yield cpu, METHODS[(pair + side + full + k) % 3] + ('_4k' if full else ''), r


def validate(key, row, expected):
    method = key[1].split('_')[0]
    n, prev, wall = row['n'], row['prev_ns'], row['wall_ns']
    p95, p99 = row['p95_ns'], row['p99_ns']
    if key != expected or row['supported'] != 1:
        raise ValueError(f'window order mismatch: {key}')
    if 'window_ms' in row and row['window_ms'] != WINDOW_MS:
        raise ValueError('unexpected window duration')
    if method == 'timed':
        target = row.get('window_ms', 100) * 1_000_000
        valid = n % 8 == 0 and prev < target <= wall and (n == 8) == (prev == 0)
    elif method == 'count':
        valid = n == 128 and 0 < prev < wall
    else:
        valid = n == (128 if method == 'trace' else 140000) and prev == 0
    if not valid or not (0 < p95 <= p99 <= wall if method == 'trace' else p95 == p99 == 0):
        raise ValueError(f'window endpoint, count or tail mismatch: {key}')


def duration_ms(runs):
    # v1 未记录时长，固定为 100 ms。禁止从实际耗时猜测协议。
    durations = {run[4, 'timed', 0].get('window_ms', 100) for run in runs}
    if len(durations) != 1:
        raise ValueError('mixed window durations')
    return durations.pop()


def summarize(runs):
    # 先在同一格内按总工作量计算，再等权合成。不能按新模式各格实际完成数加权。
    target = duration_ms(runs) * 1_000_000
    result = {}
    for cpu, suffix in CELLS:
        for method in METHODS + (() if suffix else ('gettid',)):
            test = method + suffix
            batches = [run[cpu, test, r] for run in runs for r in range(1, 11)]
            def total(key):
                return sum(b[key] for b in batches)
            n, wall = total('n'), total('wall_ns')
            cell = result[f'{cpu}:{test}'] = dict(ops=n, wall_ns=wall/n, thread_ns=total('thread_ns')/n,
                                                   ops_s=1e9*n/wall)
            if method == 'trace':
                for k in ('p95_ns', 'p99_ns'):
                    cell[k] = median(b[k] for b in batches)
            if method == 'timed':
                cell['max_overrun_ns'] = max(b['wall_ns'] for b in batches) - target
    for method in METHODS:
        cells = [result[f'{cpu}:{method}{suffix}'] for cpu, suffix in CELLS]
        equal = result['equal:'+method] = {k: mean(c[k] for c in cells) for k in ('thread_ns', 'wall_ns')}
        equal['ops_s'] = 1e9 / equal['wall_ns']
    return result


def gap(x, y):
    # 对调两次启动或将 wall 换为其倒数，绝对对称差不变。
    return 200 * abs(x-y) / (x+y)


def batch_mad(group, method, metric, mad):
    # 每进程每格各算十轮相对 MAD；不把不同核的成本差当作批次波动。
    deviations = []
    for run in group:
        for cpu, suffix in CELLS:
            batches = [run[cpu, method+suffix, r] for r in range(1, 11)]
            deviations.append(mad([row[metric] / row['n'] for row in batches]))
    return median(deviations)


def report(groups, mad, *, contrast=False):
    ms = duration_ms(run for group in groups for run in group)
    totals = [summarize(group) for group in groups]
    processes = [[summarize([run]) for run in group] for group in groups]
    print(f'window: 10 rounds/cell, trace=128 incl. timers, count=128, timed={ms}ms; '
          'equal ops/s = reciprocal equal-cell wall; tail = median batch quantile (trace only)')
    if contrast:
        print('different kernels, descriptive only: boot1=base, boot2=new; temperature checked within each '
              'series only; no causal attribution. Positive = lower cost or higher throughput.')
    for label in totals[0]:
        for i, group in enumerate(totals):
            c = group[label]
            details = ' '.join(f'{k}={c[k]}' for k in ('ops', 'p95_ns', 'p99_ns', 'max_overrun_ns') if k in c)
            print(f"boot{i+1} {label:14} CPU={c['thread_ns']:.2f} wall={c['wall_ns']:.2f} ns/op "
                  f"{c['ops_s']:.2f} ops/s {details}")
        if contrast:
            a, b = (g[label] for g in totals)
            print(f"{label:14} observed CPU drop={100*(1-b['thread_ns']/a['thread_ns']):+.4f}% "
                  f"wall drop={100*(1-b['wall_ns']/a['wall_ns']):+.4f}% "
                  f"throughput change={100*(b['ops_s']/a['ops_s']-1):+.4f}%")
        for metric in ('thread_ns', 'wall_ns'):
            values = [g[label][metric] for g in totals]
            series = [[p[label][metric] for p in group] for group in processes]
            text = f'{label:14} {metric} process MAD%={[round(mad(s), 4) for s in series]}'
            if len(groups) == 2 and not contrast:
                text += f' boot gap={gap(*values):.4f}%'
            if label.startswith('equal:'):
                method = label.split(':')[1]
                if len(groups) == 2 and not contrast:
                    gaps = [gap(*(g[f'{cpu}:{method}{suffix}'][metric] for g in totals)) for cpu, suffix in CELLS]
                    text += f' mean cell gap={mean(gaps):.4f}%'
                text += f' median batch MAD%={[round(batch_mad(g, method, metric, mad), 4) for g in groups]}'
                text += f' runs={[[round(x, 2) for x in s] for s in series]}'
            print(text)
    if len(groups) == 2 and not contrast:
        print('same kernel, two boots: one descriptive gap per method, not evidence of kernel savings')
