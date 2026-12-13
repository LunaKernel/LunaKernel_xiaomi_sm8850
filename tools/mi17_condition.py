# SPDX-License-Identifier: GPL-2.0-only
"""固定前序 A/A 校准：分开报告条件偏移、历史残差和跨启动漂移，不筛选基线。"""
import csv
import io
from itertools import zip_longest
from statistics import mean, stdev

CONTEXT = '''
read -r period < /sys/devices/system/cpu/bus_dcvs/memlat_settings/sample_ms || period=unknown
echo memlat_ms=$period
'''
COLUMNS = ('round cpu slot test history_kib history_steps prime prime_steps begin lap_end history_end prime_end '
           'start ping_end end thread_ns repeat_start repeat_end repeat_thread_ns sp_mod64 n khz_before khz_after nice '
           'minflt majflt voluntary involuntary').split()
ROUNDS = range(1, 7)
PRIMES = ('none', 'compute', 'sweep')
HISTORIES = (4096, 32768)
STEPS = 524288


def order():
    # 独立重建六阶序列，用位置和前驱共同约束原始采样，不能只验各臂总数。
    for r in range(7):
        for cpu in ((7, 4) if r % 2 else (4, 7)):
            prime = cpu == 7
            controls = ('gettid', 'svc')
            tests = ('lookup', 'ping')
            for i, test in enumerate(controls[::-1] if prime != (r in (2, 3, 6)) else controls):
                yield r, cpu, i, test, 0, 'warm'
            for test in (tests[::-1] if prime != (r >= 4) else tests):
                first = r + 3 * prime + 2 * (test == 'ping')
                for slot, delta in enumerate((0, 1, -1, 2, -2, 3)):
                    arm = (first + delta) % 6
                    yield r, cpu, slot, test, HISTORIES[arm // 3], PRIMES[arm % 3]


def parse(raw, clocks):
    reader = csv.DictReader(io.StringIO(raw))
    if reader.fieldnames != COLUMNS:
        raise ValueError('condition-v1 header mismatch')
    rows = {}
    last = 0
    for row, expected in zip_longest(reader, order()):
        if row is None or expected is None or None in row or None in row.values():
            raise ValueError('malformed condition trial')
        v = {k: val if k in ('test', 'prime') else int(val) for k, val in row.items()}
        key = tuple(v[k] for k in ('round', 'cpu', 'slot', 'test', 'history_kib', 'prime'))
        if key != expected or any(v[k] < 0 for k in COLUMNS if k not in ('test', 'prime', 'nice')):
            raise ValueError(f'condition order or counters: {key}')
        r, cpu, _, test, history, prime = key
        if v['nice'] != -10 or not v['khz_before'] == v['khz_after'] == clocks[0 if cpu == 4 else 6]:
            raise ValueError(f'condition priority or frequency drift: {key}')
        steps = v['prime_steps']
        hist = v['history_end'] - v['begin']
        lap = v['lap_end'] - v['begin']
        prep = v['prime_end'] - v['history_end']
        if (v['n'] != (128 if history else 140000) or v['history_steps'] != (STEPS if history else 0)
                or not (lap > 0 if history else lap == 0)
                or not (lap < hist if history == 4096 else lap == hist)):
            raise ValueError(f'condition workload: {key}')
        if v['sp_mod64'] not in ((0,) if history else (0, 16, 32, 48)):
            raise ValueError(f'condition stack offset: {key}')
        if prime == 'compute':
            valid = steps > 0 and steps % 8192 == 0 and prep >= (64000000 if cpu == 4 else 47000000)
        else:
            valid = steps == {'none': 0, 'warm': 6500000, 'sweep': STEPS}[prime]
            valid = valid and (prep == 0 if prime == 'none' else prep > 0)
        if not valid or not (last < v['begin'] and v['prime_end'] <= v['start'] < v['end'] and v['thread_ns']):
            raise ValueError(f'condition primer or timestamps: {key}')
        if test == 'ping':
            if not v['start'] < v['ping_end'] < v['end']:
                raise ValueError(f'missing first PING time: {key}')
        elif v['ping_end']:
            raise ValueError(f'unexpected PING time: {key}')
        if test == 'lookup':
            if not (v['end'] <= v['repeat_start'] < v['repeat_end'] and v['repeat_thread_ns']):
                raise ValueError(f'missing adjacent repeat: {key}')
        elif v['repeat_start'] or v['repeat_end'] or v['repeat_thread_ns']:
            raise ValueError(f'unexpected repeat: {key}')
        last = v['repeat_end'] or v['end']
        v.update(wall_ns=v['end'] - v['start'], repeat_wall_ns=v['repeat_end'] - v['repeat_start'],
                 history_ns=hist, prime_ns=prep, gap_ns=v['start'] - v['prime_end'])
        rows[cpu, test, history, prime, r] = v
    return rows


def batches(runs, cpu, test, history, prime):
    target = 'lookup' if test in ('repeat', 'first-repeat') else test
    return [[run[cpu, target, history, prime, r] for r in ROUNDS] for run in runs]


def cost(row, test, metric):
    first, repeat = row[metric], row['repeat_' + metric]
    if test == 'repeat':
        return repeat
    return first - repeat if test == 'first-repeat' else first


def summary(runs):
    result = {}
    cells = [(test, 0, 'warm') for test in ('gettid', 'svc')]
    cells += [(t, h, p) for t in ('lookup', 'repeat', 'first-repeat', 'ping') for p in PRIMES for h in HISTORIES]
    for cpu in (4, 7):
        for test, history, prime in cells:
            group = batches(runs, cpu, test, history, prime)
            rows = [v for run in group for v in run]
            # 固定 n；每个进程完整六轮，先算进程均值。差值允许为负，不以其作除数。
            proc = [sum(cost(v, test, 'thread_ns') for v in run) / sum(v['n'] for v in run) for run in group]
            gaps = [v['repeat_start'] - v['end'] if test == 'repeat' else v['gap_ns'] for v in rows]
            cell = result[f'{cpu}:{test}:{history}:{prime}'] = dict(
                thread_ns=mean(proc), wall_ns=sum(cost(v, test, 'wall_ns') for v in rows) / sum(v['n'] for v in rows),
                runs=proc, history_ms=mean(v['history_ns'] for v in rows) / 1e6,
                prime_ms=mean(v['prime_ns'] for v in rows) / 1e6,
                max_gap_ns=max(gaps))
            if history == 4096 and test in ('lookup', 'ping'):
                cell['lap_ns'] = mean(v['lap_end'] - v['begin'] for v in rows) / (STEPS // 8)
                cell['rest_ns'] = mean(v['history_end'] - v['lap_end'] for v in rows) / (STEPS * 7 // 8)
            if test == 'ping':
                cell['first_ping_ns'] = mean(v['ping_end'] - v['start'] for v in rows)
                cell['rest_ping_ns'] = mean((v['end'] - v['ping_end']) / (v['n'] - 1) for v in rows)
            if not history:
                cell['sp_mod64'] = [sorted({v['sp_mod64'] for v in run}) for run in group]
    return result


def residual(runs, cpu, test, prime):
    # 同进程、同核、同轮，先逐对取差；带符号均值之外另看绝对差，防止正负抵消。
    small, large = (batches(runs, cpu, test, h, prime) for h in HISTORIES)
    return [[(cost(b, test, 'thread_ns') - cost(a, test, 'thread_ns')) / a['n']
             for a, b in zip(x, y)] for x, y in zip(small, large)]


def sensitivity(direct, primed):
    # 负值表示预处理后绝对历史差缩小。逐进程或同序号整轮留一，不能据此删除样本。
    diff = [[abs(y) - abs(x) for x, y in zip(a, b)] for a, b in zip(direct, primed)]
    means = [mean(row) for row in diff]
    omitted = [(sum(s) - x) / (len(s) - 1) for s in (means, list(map(mean, zip(*diff)))) for x in s]
    return mean(means), min(omitted), max(omitted)


def report(groups, records):
    print('condition-v1: same image calibration only; ns/op, no selection or correction; '
          'trial counters include history and primer. MEMLAT snapshots are endpoints only.')
    baseline = None
    for boot, (runs, group) in enumerate(zip(groups, records), 1):
        rows = [v for run in runs for v in run.values() if v['round']]
        periods = sorted({x[t].get('memlat_ms', 'unknown') for x in group for t in ('before', 'after')})
        gaps = sorted(v['gap_ns'] for v in rows)
        counts = {k: sum(v[k] for v in rows) for k in ('minflt', 'majflt', 'voluntary', 'involuntary')}
        print(f'boot{boot} memlat_ms={periods} start gap ns p95={gaps[(len(gaps)*95-1)//100]} max={max(gaps)} '
              f'over 5us={sum(g>5000 for g in gaps)}/{len(rows)} {counts}')
        totals = summary(runs)
        for label, cell in totals.items():
            proc = cell['runs']
            sd = stdev(proc)
            cv = 'n/a' if ':first-repeat:' in label else f"{100 * sd / cell['thread_ns']:.2f}%"
            text = (f"{label} CPU={cell['thread_ns']:.2f} wall={cell['wall_ns']:.2f} process SD={sd:.2f} CV={cv} "
                    f"runs={[round(t, 2) for t in proc]} history/prime ms={cell['history_ms']:.2f}/"
                    f"{cell['prime_ms']:.2f} max_gap_ns={cell['max_gap_ns']}")
            if 'lap_ns' in cell:
                text += f" history lap1/rest wall ns/step={cell['lap_ns']:.2f}/{cell['rest_ns']:.2f}"
            if 'first_ping_ns' in cell:
                text += f" PING first/rest wall={cell['first_ping_ns']:.2f}/{cell['rest_ping_ns']:.2f}"
            if 'sp_mod64' in cell:
                text += f" user SP mod 64={cell['sp_mod64']}"
            if baseline:
                text += f" boot2-boot1 CPU={cell['thread_ns'] - baseline[label]['thread_ns']:+.2f} ns/op"
            print(text)
        for cpu in (4, 7):
            wrapper, svc = (totals[f'{cpu}:{t}:0:warm']['runs'] for t in ('gettid', 'svc'))
            diff = [round(a-b, 2) for a, b in zip(wrapper, svc)]
            print(f'{cpu} gettid wrapper - direct CPU by process: {diff}')
            for test in ('lookup', 'repeat', 'first-repeat', 'ping'):
                by_prime = {p: residual(runs, cpu, test, p) for p in PRIMES}
                for prime, pairs in by_prime.items():
                    values = [x for p in pairs for x in p]
                    text = (f'{cpu}:{test}:{prime} paired history 32-4 MiB CPU={mean(values):+.2f} '
                            f'mean|gap|={mean(map(abs, values)):.2f}')
                    if prime != 'none':
                        shifts = [totals[f'{cpu}:{test}:{h}:{prime}']['thread_ns'] -
                                  totals[f'{cpu}:{test}:{h}:none']['thread_ns'] for h in HISTORIES]
                        text += f' CPU shift vs none (4/32 MiB)={shifts[0]:+.2f}/{shifts[1]:+.2f}'
                    for other in PRIMES[:PRIMES.index(prime)]:
                        delta, lo, hi = sensitivity(by_prime[other], pairs)
                        text += f' |gap| change vs {other}={delta:+.2f} omit process/round=[{lo:+.2f},{hi:+.2f}]'
                    print(text)
        baseline = totals
