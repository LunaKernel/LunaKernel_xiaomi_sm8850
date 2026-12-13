# SPDX-License-Identifier: GPL-2.0-only
import contextlib
import hashlib
import io
import itertools
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mi17_bench as bench
import mi17_condition as cond


def capture(serial=0):
    src = (bench.ROOT / 'tools/mi17_condition.h').read_text(encoding='utf-8')
    lines = [re.search(r'puts\("(round,cpu,.*?)"\);', src)[1]]
    # 依 C 端的调度生成可预知的 100/60/20 ns 历史残差，不依赖 Python 重放顺序。
    now = 1000000000 + serial
    for r in range(7):
        for side in range(2):
            big = (r + side) & 1
            cpu, khz = ((4, 2496000), (7, 2880000))[big]
            jobs = [(k, ('gettid', 'svc')[k ^ big ^ ((r >> 1) & 1)], 0, 'warm') for k in range(2)]
            for part in range(2):
                t = part ^ big ^ (r >= 4)
                for slot, base in enumerate([0, 1, 5, 2, 4, 3]):
                    arm = (base + r + 3 * big + 2 * t) % 6
                    jobs.append((slot, ('lookup', 'ping')[t], (4096, 32768)[arm//3],
                                 ('none', 'compute', 'sweep')[arm%3]))
            for slot, test, kb, prime in jobs:
                begin = now + 2000
                hist = begin + {0: 0, 4096: 100*65536, 32768: 60000000}[kb]
                lap = begin + 30*65536 if kb == 4096 else hist
                steps, ns = {'none': (0, 0), 'compute': (8192*5000, 64000000),
                             'sweep': (524288, 55000000), 'warm': (6500000, 8000000)}[prime]
                start = hist + ns + 300
                n = 128 if kb else 140000
                extra = (100, 60, 20)[cond.PRIMES.index(prime)] if kb == 32768 else 0
                thread = (1000 + extra + 10*(test == 'gettid') if r else 8000) * n
                end = start + thread + n
                ping_end = start + 1128 if test == 'ping' else 0
                repeat = (end+500, end+500+301*n, 300*n) if test == 'lookup' else (0, 0, 0)
                row = (r, cpu, slot, test, kb, 524288 if kb else 0, prime, steps, begin, lap, hist, hist+ns,
                       start, ping_end, end, thread, *repeat, 0 if kb else 16, n, khz, khz, -10, 0, 0, 0, 0)
                lines.append(','.join(map(str, row)))
                now = repeat[1] or end
    return '\n'.join(lines)


def series(boot=0):
    info = dict(release='6.12.92-android16-luna-g9236695f-4k', version='test', memlat_ms='12', boot='1',
                device='pudding', soc='SM8850', ota='OS4.0.8.0.XPCCNXM', page='4096', selinux='Enforcing', online='0-7',
                slot='_b', boot_sha256='ab'[boot]*64, notes_sha256='c'*64, state='Awake', thermal='0', zram_only='1')
    info.update({bench.BATTERY+'temp': '250', bench.BATTERY+'capacity': '60', bench.BATTERY+'status': 'Discharging'})
    control = dict(restore='0', battery_peak='252')
    for p, target in bench.CLOCKS.items():
        path = f'{bench.POLICY}{p}/'
        info[path+'related_cpus'] = '6 7' if p else '0 1 2 3 4 5'
        info[path+'scaling_governor'] = 'walt'
        info[path+'scaling_min_freq'] = '800000'
        info[path+'scaling_max_freq'] = '3200000'
        info[path+'scaling_available_frequencies'] = f'800000 {target} 3200000'
        for t, ticks in [('start', 30), ('end', 50)]:
            control[f'{t}.{p}.transitions'] = '1'
            control[f'{t}.{p}.residency'] = f'{target}:{ticks}'
            control[f'{t}.{p}.actual'] = str(target)
    idle = dict(idle0='59 10000 9000 0', idle1='61 11600 10500 12000', idle2='63 13200 12000 24000')
    runs = []
    for i in range(5):
        runs.append(dict(mode='condition', start_utc=f'2026-12-13T12:0{boot}:{i*10:02}+00:00',
                         series_utc=f'2026-12-13T12:0{boot}:00+00:00', complete=True,
                         before=info | dict(uptime=str(64+10*i)) | ({} if i else idle),
                         after=info | dict(uptime=str(73+10*i)), control=control.copy(),
                         binary_sha256='d'*64, controller_sha256='e'*64, csv=capture(boot*5+i)))
    return runs


class ConditionTests(unittest.TestCase):
    def test_each_directed_pair_and_position_once_per_core_and_target(self):
        for core, task in itertools.product((4, 7), ('lookup', 'ping')):
            cells = [(r, i, (h, p)) for r, c, i, t, h, p in cond.order() if r and c == core and t == task]
            self.assertEqual(len(cells), 36)
            self.assertEqual(len({(i, arm) for r, i, arm in cells}), 36)
            edges = [(x[2], y[2]) for x, y in zip(cells, cells[1:]) if x[0] == y[0]]
            self.assertCountEqual(edges, itertools.permutations(itertools.product(cond.HISTORIES, cond.PRIMES), 2))

    def test_full_matrix_and_costs(self):
        raw = capture()
        data = bench.summary(raw, 'condition')
        self.assertEqual(data['4:lookup:32768:none']['thread_ns'], 1100)
        self.assertEqual(data['4:lookup:32768:none']['wall_ns'], 1101)
        self.assertEqual(data['7:first-repeat:32768:sweep']['thread_ns'], 720)
        self.assertEqual(data['7:repeat:4096:compute']['max_gap_ns'], 500)
        ping = data['7:ping:4096:compute']
        self.assertEqual(ping['max_gap_ns'], 300)
        self.assertEqual((ping['lap_ns'], ping['rest_ns']), (30, 10))
        self.assertEqual((ping['first_ping_ns'], ping['rest_ping_ns']), (1128, 1000))
        self.assertNotIn('rest_ns', data['7:ping:32768:compute'])
        self.assertEqual(data['7:svc:0:warm']['thread_ns'], 1000)
        self.assertEqual(data['7:svc:0:warm']['sp_mod64'], [[16]])
        rows = bench.parse(raw, 'condition')
        self.assertEqual(len(rows), 196)
        self.assertEqual(cond.residual([rows], 7, 'ping', 'compute'), [[60]*6])
        # 即使绝对均值改善，单个序位决定方向时仍应在留一轮中看见反转。
        delta, lo, hi = cond.sensitivity([[100]*6]*5, [[101]*5+[-10]]*5)
        self.assertLess(delta, 0)
        self.assertLess(lo, 0)
        self.assertEqual(hi, 1)

    def test_corruption_not_silently_filtered(self):
        raw = capture()
        lines = raw.splitlines()
        for invalid in (lines[:-1], lines + lines[1:2], [lines[0], lines[2], lines[1], *lines[3:]]):
            with self.assertRaises(ValueError):
                bench.parse('\n'.join(invalid), 'condition')
        for select, field, value in [('lookup', 'history_steps', 1), ('lookup', 'repeat_start', 0),
                                     ('compute', 'prime_steps', 1), ('compute', 'prime_end', 1),
                                     ('sweep', 'prime_steps', 0), ('sweep', 'start', 0),
                                     ('ping', 'repeat_thread_ns', 1), ('ping', 'khz_after', 0), ('ping', 'ping_end', 0),
                                     ('lookup', 'lap_end', 1), ('gettid', 'sp_mod64', 1), ('svc', 'sp_mod64', 64),
                                     ('svc', 'nice', 0), ('gettid', 'n', 128), ('none', 'minflt', -1)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                bad = lines.copy()
                i = next(j for j, v in enumerate(lines) if f',{select},' in v)
                row = bad[i].split(',')
                row[cond.COLUMNS.index(field)] = str(value)
                bad[i] = ','.join(row)
                bench.parse('\n'.join(bad), 'condition')

    def test_wrong_kernel_or_boot_stops_before_upload(self):
        group = series()
        first = group[0]
        before = first['before']
        args = mock.Mock(mode='condition', release=before['release'], notes_sha256=before['notes_sha256'], repeat_of=None)
        with mock.patch.object(bench, 'connection'), mock.patch.object(bench, 'snapshot') as snapshot, \
                mock.patch.object(bench, 'binary') as binary, mock.patch.object(bench, 'execute') as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            binary.return_value.read_bytes.return_value = b'probe'
            snapshot.return_value = before | dict(notes_sha256='f'*64)
            with self.assertRaisesRegex(ValueError, 'notes'):
                bench.record(args)
            self.assertIn(cond.CONTEXT, snapshot.call_args.args[1])
            self.assertIn(bench.window.IDLE, snapshot.call_args.args[1])
            snapshot.return_value = before
            args.repeat_of = group
            with self.assertRaisesRegex(ValueError, 'controller changed'):
                bench.record(args)
            first.update(binary_sha256=hashlib.sha256(b'probe').hexdigest(),
                         controller_sha256=hashlib.sha256(bench.CONTROL.read_bytes()).hexdigest())
            with self.assertRaisesRegex(ValueError, 'different boot'):
                bench.record(args)
            execute.assert_not_called()

    def test_same_image_five_processes_never_splice_or_contrast(self):
        a, b = series(), series(1)
        self.assertIn(bench.REMOTE + ' condition </dev/null', bench.fixed_script(a[0]['before'], 'condition'))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.compare(a[::-1], b)
            self.assertIn('change vs compute=-40.00', out.getvalue())
            self.assertIn('CPU shift vs none (4/32 MiB)=+0.00/-80.00', out.getvalue())
            self.assertIn('boot2-boot1 CPU=+0.00', out.getvalue())
            self.assertIn('wrapper - direct CPU by process: [10.0, 10.0, 10.0, 10.0, 10.0]', out.getvalue())
            with self.assertRaisesRegex(ValueError, 'five processes'):
                bench.compare(a[:4])
            with self.assertRaisesRegex(ValueError, 'OTA08'):
                bench.compare([x | {k: x[k] | dict(ota='wrong') for k in ('before', 'after')} for x in a])
            for changes, msg in [(dict(series_utc='other'), 'mixed condition'), (dict(complete=False), 'incomplete'),
                                 (dict(binary_sha256='f'*64), 'binary mismatch'),
                                 (dict(control=b[-1]['control'] | {'restore': '1'}), 'restore'),
                                 (dict(control=b[-1]['control'] | {'battery_peak': '281'}), 'temperature'),
                                 (dict(after=b[-1]['after'] | {'boot_sha256': 'f'*64}), 'changed within')]:
                with self.subTest(msg=msg), self.assertRaisesRegex(ValueError, msg):
                    bench.compare(a, b[:-1] + [b[-1] | changes])
            for run in b:
                for key in ('before', 'after'):
                    run[key]['notes_sha256'] = '9'*64
            with self.assertRaisesRegex(ValueError, 'same kernel'):
                bench.compare(a, b)
