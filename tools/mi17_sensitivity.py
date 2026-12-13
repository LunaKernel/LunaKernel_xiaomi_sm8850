# SPDX-License-Identifier: GPL-2.0-only
"""五进程离线复核：先报原始结果，再检查孤立批次、进程影响与历史偏移。"""
import argparse
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, median

import mi17_bench as bench


def cell(batches, metrics):
    # 同核、同载荷、同组。双侧对称；5% 下限避免在 MAD 为零或很小时放大计时量化。
    bounds, flagged = {}, set()
    ops = sum(x['n'] for x in batches)
    for key in metrics:
        values = [x[key] / x['n'] for x in batches]
        center = median(values)
        width = max(0.05 * center, 4.5 * 1.4826 * median(abs(v - center) for v in values))
        bounds[key] = (center - width, center + width)
        flagged.update(i for i, v in enumerate(values) if abs(v - center) > width)

    result = {}
    for key in metrics:
        raw = sum(x[key] for x in batches) / ops
        limited = raw
        if len(flagged) == 1:
            row = batches[next(iter(flagged))]
            lo, hi = bounds[key]
            cost = row[key] / row['n']
            limited += (min(hi, max(lo, cost)) - cost) * row['n'] / ops
        result[key] = raw, limited
    return result, sorted(flagged)


def series(records, tests, metrics, rounds):
    # 先按每格实际操作数汇总，后等权。留一进程也必须重算分母。
    totals = {key: [] for key in metrics}
    for cpu, test in tests:
        rows = [r[cpu, test, j] for r in records for j in range(1, rounds + 1)]
        costs, flags = cell(rows, metrics)
        if flags:
            where = [(i // rounds + 1, i % rounds + 1) for i in flags]
            print(f'  {cpu}:{test} process/round={where}', 'limited' if len(flags) == 1 else 'multiple: unchanged')
        for key in metrics:
            omitted = []
            for i in range(len(records)):
                rest = rows[:i*rounds] + rows[(i+1)*rounds:]
                omitted.append(sum(x[key] for x in rest) / sum(x['n'] for x in rest))
            totals[key].append((*costs[key], *omitted))
    return {key: list(map(mean, zip(*cells))) for key, cells in totals.items()}


def ordered(group, mode):
    if len(group) != 5 or any(x.get('mode') != mode for x in group):
        raise ValueError('expected five records of the same mode')
    starts = [datetime.fromisoformat(x['start_utc']) for x in group]
    if any(t.utcoffset() != timedelta(0) for t in starts) or len(set(starts)) != 5:
        raise ValueError('expected five distinct UTC timestamps')
    group = [x for _, x in sorted(zip(starts, group))]
    if (max(starts) - min(starts) > timedelta(seconds=150)
            or any(float(a['after']['uptime']) > float(b['before']['uptime']) for a, b in zip(group, group[1:]))):
        raise ValueError('inconsistent process window')
    return group


def report(base, sample, old=None):
    mode = base[0]['mode']
    if mode not in ('window', 'paths', 'peer', 'rename'):
        raise ValueError('expected window, paths, peer or rename')
    groups = [ordered(g, mode) for g in ([base, sample] if old is None else [base, sample, old])]
    a, b = (g[0]['before'] for g in groups[:2])
    contrast = mode == 'window' and a['release'] != b['release']
    if old is not None:
        anchor = groups[2][0]['before']
        if (a['release'], a['version']) != (anchor['release'], anchor['version']):
            raise ValueError('old and current baseline must use the same kernel')
        if max(datetime.fromisoformat(g[-1]['start_utc']) for g in groups[1:]) >= datetime.fromisoformat(
                groups[0][0]['start_utc']):
            raise ValueError('historical sample and anchor must precede current baseline')
        bench.compare(groups[2], groups[0])
        bench.compare(groups[2], groups[1], window_contrast=contrast)
    bench.compare(*groups[:2], window_contrast=contrast)
    rows = [[bench.parse(x['csv'], mode) for x in g] for g in groups]
    if mode == 'window':
        suites = {m: [(c, m+s) for c, s in bench.window.CELLS] for m in ('timed', 'count')}
    elif mode in ('paths', 'rename'):
        suites = {t: [(4, t), (7, t)] for t in bench.SUITES[mode]}
    else:
        suites = {t: [(4, t), (7, t)] for t in bench.PEER}
        suites['roundtrip+cross'] = [(c, t) for c in (4, 7) for t in bench.PEER]
        for name, group in zip(('base', 'sample', 'old-base'), rows):
            trips = [x for run in group for (_, _, r), x in run.items() if r]
            ratio = sum(x['total_cpu_ns'] for x in trips) / sum(x['wall_ns'] for x in trips)
            print(name, 'peer total CPU/wall (raw only):', round(ratio, 4))
    metrics = ('wall_ns',) if mode == 'peer' else ('thread_ns', 'wall_ns')
    print('Sensitivity only; ns/op, positive = higher cost. Omit one process per side, not a confidence interval.')
    for label, tests in suites.items():
        results = []
        for name, group in zip(('base', 'sample', 'old-base'), rows):
            print(label, name)
            results.append(series(group, tests, metrics, 10 if mode == 'window' else 11))
        for key in metrics:
            current, observed = results[0][key], results[1][key]
            reference = results[-1][key] if old is not None else current
            raw, limited = [100*(observed[i]/reference[i]-1) for i in (0, 1)]
            gaps = [100*(y/x-1) for x in reference[2:] for y in observed[2:]]
            sensitive = min(raw, limited, *gaps) <= 0 <= max(raw, limited, *gaps)
            print(f'{label} {key} base={current[0]:.2f} sample={observed[0]:.2f}', end=' ')
            if old is not None:
                # 仅换算量纲，不消除环境误差；比例等于历史样本相对当时基线的比值。
                factor = current[0]/reference[0]
                print(f'old-base={reference[0]:.2f} factor={factor:.6f} estimated={observed[0]*factor:.2f}', end=' ')
            print(f'raw={raw:+.3f}% limited={limited:+.3f}% omit=[{min(gaps):+.3f},{max(gaps):+.3f}]%',
                  'direction uncertain' if sensitive else '')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('--base', '--sample', '--old-base'):
        parser.add_argument(flag, type=Path, nargs=5, required=flag != '--old-base', metavar='JSON')
    args = parser.parse_args()
    report(*(bench.load_runs(paths, None) if paths else None for paths in (args.base, args.sample, args.old_base)))
