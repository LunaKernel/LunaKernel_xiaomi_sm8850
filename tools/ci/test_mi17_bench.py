# SPDX-License-Identifier: GPL-2.0-only
import contextlib
import hashlib
import io
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import mi17_bench as bench
import mi17_sensitivity as sensitivity


class SeriesTests(unittest.TestCase):
    def run_data(self, i):
        state = {'release': 'base' if i < 3 else 'new', 'uptime': '350', 'state': 'Awake',
                 bench.BATTERY + 'temp': '250', 'ota': '08'}
        return dict(start_utc=str(i), before=state, after=state.copy(), binary_sha256='same',
                    csv='unused', summary={})

    def test_three_independent_invocations(self):
        runs = [self.run_data(i) for i in range(3)]
        with mock.patch.object(bench, 'record', side_effect=runs) as record, \
                contextlib.redirect_stdout(io.StringIO()):
            bench.record_series('args')
        self.assertEqual(record.call_args_list, [mock.call('args', None)] + [mock.call('args', runs[0])] * 2)

    def test_reject_partial_duplicate_and_drift(self):
        base = [self.run_data(i) for i in range(3)]
        new = [self.run_data(i) for i in range(3, 6)]
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, 'three'):
                bench.compare(base[:2], new)
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                bench.compare(base, [new[0]] * 3)
            new[1]['after']['state'] = 'Asleep'
            with self.assertRaisesRegex(ValueError, 'environment'):
                bench.compare(base, new)

    def test_match_every_run_by_clock_and_fault_count(self):
        test = 'fault_4m_default'
        def series(n, faults=2):
            return {(7, test, i): dict(khz_before=2880000, khz_after=2880000 if i <= n else 0,
                                      minflt=faults * 6, wall_ns=6 * i, n=6) for i in range(1, 12)}
        runs = [series(11), series(7), series(5)]
        self.assertEqual(bench.matched(runs, 7, test), ((2880000, 2), [11, 7, 5], [6, 4, 3]))
        self.assertIsNone(bench.matched(runs + [series(4)], 7, test))
        self.assertIsNone(bench.matched(runs + [series(11, 1024)], 7, test))
        self.assertIsNotNone(bench.matched(runs + [series(11, 1024)], 7, test, by_fault=False))
        self.assertEqual(bench.matched([series(2)], 7, test, dynamic=True)[1], [11])
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            bench.show_fault_paths(runs + [series(11, 1024)], 7, test, 'fixed', 3)
        self.assertIn('faults/op=2, diagnostic ns/op only; base=[6.0, 4.0, 3.0] new=[None]', buf.getvalue())
        self.assertIn('faults/op=1024', buf.getvalue())


class ControlledTests(unittest.TestCase):
    def setUp(self):
        self.info = dict(uptime='350', state='Awake', thermal='0', zram_only='1',
                         release='6.12.92-android16-luna-g1d377a03-4k', version='test')
        self.info.update({bench.BATTERY+'temp': '250', bench.BATTERY+'capacity': '60'})
        for p, target in bench.CLOCKS.items():
            d = f'{bench.POLICY}{p}/'
            self.info[d+'scaling_min_freq'] = '800000'
            self.info[d+'scaling_max_freq'] = '3200000'
            self.info[d+'scaling_available_frequencies'] = f'800000 {target} 3200000'
            self.info[d+'related_cpus'] = '6 7' if p else '0 1 2 3 4 5'
            self.info[d+'scaling_governor'] = 'walt'

    def csv(self, mode, serial=0):
        src = (bench.ROOT / 'tools/mi17_bench.c').read_text(encoding='utf-8')
        header = re.search(r'puts\("(round,cpu,.*?)"\);', src)[1]
        lines = [header]
        for cpu, khz in ((4, 2496000), (7, 2880000)):
            for test in bench.SUITES[mode]:
                for r in range(12):
                    lines.append(f'{r},{cpu},{test},10,{500 + serial},300,0,{khz},{khz},1,0,0,1,0,13,'
                                 f'{-10 if mode == "fixed" else 0},0,100,200,1')
        return '\n'.join(lines)

    def test_full_suite_and_quality_gates(self):
        sources = ''.join((bench.ROOT / 'tools' / name).read_text(encoding='utf-8')
                          for name in ('mi17_bench.c', 'mi17_memory.h'))
        self.assertCountEqual(re.findall(r'\] = \{"(\w+)", [0-9]+\}', sources), bench.FIXED)
        raw = self.csv('fixed')
        stats = bench.summary(raw, 'fixed')
        self.assertEqual(stats['4:binder_ping']['p99_ns'], 200)
        self.assertIsNone(stats['7:refault_256k']['ns'])
        self.assertIsNone(stats['7:stat']['cycles'])
        for bad in (raw.replace(',-10,', ',0,', 1), raw.replace(',2496000,', ',787200,', 1),
                    raw.rsplit('\n', 1)[0], raw + '\n' + raw.splitlines()[1], self.csv('dynamic')):
            with self.assertRaises(ValueError):
                bench.parse(bad, 'fixed')

    def test_isolated_diag_protocol_and_controls(self):
        self.assertEqual((len(bench.FIXED), len(bench.DYNAMIC), len(bench.DIAG)), (48, 12, 42))
        self.assertNotEqual(bench.binary('diag'), bench.binary('fixed'))
        self.assertEqual(bench.binary('fixed'), bench.binary('dynamic'))
        src = (bench.ROOT / 'tools/mi17_diag.h').read_text(encoding='utf-8')
        lines = [re.search(r'puts\("(round,cpu,.*?)"\);', src)[1]]
        for (cpu, t, r), slot in bench.diag_order():
            n = bench.DIAG[t]
            khz = 2496000 if cpu == 4 else 2880000
            wall = n * (110 if t.endswith('_sync') and r else 100)
            faults = n * 16 if t.startswith('touch_') else 0
            ack = 2 if t.startswith('binder_object_') else 0
            lines.append(f'{r},{cpu},{t},{n},{wall},200,{khz},{khz},{faults},0,0,0,-10,100,150,1,'
                         f'{slot},2000000,100001000,{ack}')
        raw = '\n'.join(lines)
        self.assertTrue(lines[1].startswith('0,4,stat_write_5ms,'))
        stats = bench.summary(raw, 'diag')
        self.assertEqual(stats['4:binder_object_cpu']['ref_acks'], 22)
        self.assertEqual(stats['7:binder_plain_idle']['p99_ns'], 150)
        self.assertIsNone(stats['7:stat_cpu']['cycles'])
        samples = bench.parse(raw, 'diag')
        pair = ('touch_cow_64k_sync', 'touch_cow_64k_write', 'wall_ns')
        self.assertEqual(bench.paired_cost(samples, 4, *pair), 10)
        for r in range(1, 8):
            samples[4, pair[0], r]['minflt'] = 1
        self.assertIsNone(bench.paired_cost(samples, 4, *pair))
        for bad in ('\n'.join([lines[0], lines[2], lines[1], *lines[3:]]), raw.replace('100001000', '1', 1),
                    raw.replace('100001000,0', '100001000,2', 1), raw.replace('2496000', '500000', 1),
                    raw.replace(',-10,', ',0,', 1), raw.replace('stat_write_5ms,512', 'stat_write_5ms,1', 1)):
            with self.assertRaises(ValueError):
                bench.parse(bad, 'diag')
        with self.assertRaises(ValueError):
            bench.parse(raw, 'fixed')

    def peer_csv(self, serial=0):
        src = (bench.ROOT / 'tools/mi17_peer.h').read_text(encoding='utf-8')
        lines = [re.search(r'puts\("(round,cpu,.*?)"\);', src)[1]]
        for r in range(12):
            # 两端各有 5 个慢批但不重合；两侧中位数之和 40 不等于同批总量中位数 120。
            caller, peer = (100 if r < 6 else 20), (100 if 6 <= r <= 10 else 20)
            if not r:
                caller = peer = 5000
            for cpu in ((7, 4) if r % 2 else (4, 7)):
                khz = 2496000 if cpu == 4 else 2880000
                for test, other in [('futex_roundtrip', 5 if cpu == 4 else 6), ('futex_cross', 11 - cpu)]:
                    pk = 2496000 if other < 6 else 2880000
                    lines.append(f'{r},{cpu},{test},384,{384*12000+serial},{384*caller},{khz},{khz},0,0,0,0,'
                                 f'-10,16000,20000,1,{other},{384*peer},{pk},{pk}')
        return '\n'.join(lines)

    def test_paths_pair_order_and_work_units(self):
        self.assertEqual(len({bench.binary(m) for m in bench.CLAMPED}), len(bench.CLAMPED))
        source = (bench.ROOT / 'tools/mi17_paths.h').read_text(encoding='utf-8')
        lines = [re.search(r'puts\("(round,cpu,.*?)"\);', source)[1]]
        for cpu, name, r in bench.path_order():
            khz = bench.CLOCKS[0 if cpu == 4 else 6]
            lines.append(f'{r},{cpu},{name},{bench.PATHS[name]},10240,5120,{khz},{khz},0,0,0,0,-10,1')
        raw = '\n'.join(lines)
        stats = bench.summary(raw, 'paths')
        self.assertEqual(len(stats), 10)
        self.assertEqual(stats['4:lookup_first']['thread_ns'], 40)
        self.assertEqual(stats['7:vma_teardown']['ns'], 10240)
        self.assertEqual(stats['4:vma_split_merge']['valid'], 11)
        for bad in [raw.replace('lookup_first,128', 'lookup_first,127', 1), raw.replace(',2496000,', ',1,', 1),
                    raw.replace('vma_teardown,1,', 'vma_teardown,256,', 1), '\n'.join(lines[:-1]),
                    '\n'.join([lines[0], lines[2], lines[1], *lines[3:]]), self.csv('fixed')]:
            with self.assertRaises(ValueError):
                bench.parse(bad, 'paths')

    def test_rename_is_opt_in_and_checks_whole_series(self):
        self.assertIn(bench.REMOTE + ' rename </dev/null', bench.fixed_script(self.info, 'rename'))
        self.assertIn(bench.REMOTE + ' fixed </dev/null', bench.fixed_script(self.info, 'paths'))
        source = (bench.ROOT / 'tools/mi17_rename.h').read_text(encoding='utf-8')
        lines = [re.search(r'puts\("(round,cpu,.*?)"\);', source)[1]]
        for r in range(12):
            for cpu in ((7, 4) if r % 2 else (4, 7)):
                khz = bench.CLOCKS[0 if cpu == 4 else 6]
                for i in range(3):
                    t = ('rename_move', 'rename_exchange', 'rename_exists')[(r+i) % 3]
                    lines.append(f'{r},{cpu},{t},31,62000,31000,{khz},{khz},0,0,0,0,-10,1')
        raw = '\n'.join(lines)
        self.assertEqual(bench.summary(raw, 'rename')['7:rename_exchange']['thread_ns'], 1000)
        for bad in (raw.replace(',31,', ',32,', 1), raw.replace(',-10,1', ',-10,0', 1),
                    raw.replace('rename_exists', 'lookup_hit', 1), '\n'.join(lines[:-1]),
                    '\n'.join([lines[0], lines[2], lines[1], *lines[3:]])):
            with self.assertRaises(ValueError):
                bench.parse(bad, 'rename')
        with self.assertRaises(ValueError):
            bench.parse(raw, 'paths')
        base, new, _ = self.window_groups()
        for i, x in enumerate(base + new):
            x.update(mode='rename', csv=raw.replace('62000', str(62000+i), 1))
            if i >= 5:
                for key in ('before', 'after'):
                    x[key].update(release='6.12.92-android16-luna-g9c89b1c8-4k', notes_sha256='f'*64)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            sensitivity.report(base, new)
            for name in bench.RENAME:
                self.assertIn(name + ' thread_ns base=1000.00', out.getvalue())
            with self.assertRaisesRegex(ValueError, 'five processes'):
                bench.compare(base[:4])
            new[-1]['after']['boot_sha256'] = 'c'*64
            with self.assertRaisesRegex(ValueError, 'changed within'):
                bench.compare(base, new)

    def test_peer_pairing_and_protocol(self):
        self.assertEqual(len({bench.binary(m) for m in ('fixed', 'diag', 'peer')}), 3)
        self.assertIn('peer', bench.CLAMPED)
        raw = self.peer_csv()
        stats = bench.summary(raw, 'peer')['4:futex_cross']
        self.assertEqual((stats['thread_ns'], stats['peer_ns'], stats['total_cpu_ns']), (20, 20, 120))
        self.assertEqual((stats['peer_cpu'], stats['khz'], stats['peer_khz']), (7, 2496000, 2880000))
        self.assertEqual((stats['valid'], stats['p99_ns'], stats['cycles']), (11, 20000, None))
        lines = raw.splitlines()
        for bad in [self.csv('fixed'), raw.rsplit('\n', 1)[0], '\n'.join([lines[0], lines[2], lines[1], *lines[3:]]),
                    raw.replace(',384,', ',383,', 1), raw.replace(',16000,', ',21000,', 1),
                    raw.replace('peer_ns', 'old_ns'), raw.replace('peer_ns', 'peer_ns,peer_ns'), raw.rsplit(',', 1)[0],
                    raw.replace(',20000,', ',5000000,', 1), raw.replace(',1,5,', ',1,4,', 1),
                    raw.replace(',5,1920000,', ',5,0,', 1), raw.replace(',2496000,', ',1,', 1),
                    raw.replace(',2880000,2880000\n', ',1,2880000\n', 1),
                    raw.replace(',2880000,2880000\n', ',2880000,1\n', 1)]:
            with self.assertRaises(ValueError):
                bench.parse(bad, 'peer')
        for mode in ('legacy', 'fixed', 'dynamic', 'diag'):
            with self.assertRaises(ValueError):
                bench.parse(raw, mode)

    def control(self):
        control = dict(restore='0', battery_peak='255')
        for p, khz in bench.CLOCKS.items():
            for t, ticks in [('start', 30), ('end', 50)]:
                control[f'{t}.{p}.transitions'] = '1'
                control[f'{t}.{p}.residency'] = f'{khz}:{ticks}'
                control[f'{t}.{p}.actual'] = str(khz)
        return control

    def test_process_sampling_preserves_multiplicity_and_time_blocks(self):
        a, b = [100, 100, 100, 100, 200], [100] * 5
        # 重抽五次，异常值出现次数服从 Bin(5, 1/5)，2.5% 和 97.5% 分位数为 0 和 3。
        self.assertEqual(bench.process_sensitivity(a, b, 10),
                         dict(delta=2, shift=0, band=(0, 6), single=(0, 2.5), adjacent=(0, 10/3)))
        self.assertEqual(bench.process_sensitivity(b, a, 10)['band'], (-6, 0))
        self.assertEqual(bench.process_sensitivity(a, a, 10)['band'], (-4, 4))  # 两侧不能同号配对抽
        self.assertEqual(bench.process_sensitivity([200, 100, 100, 100, 200], b, 10)['adjacent'],
                         (10/3, 20/3))  # 时间块不首尾相连
        with self.assertRaises(ValueError):
            bench.process_sensitivity(a + [100], b, 10)

    def test_fixed_ping_uses_complete_processes_only_after_comparison_gates(self):
        def run(i):
            # 两核反向波动，四格总量不变。A 每轮 CPU4 4k 多 100 ns，预热的巨大差异应排除。
            def change(match):
                r, cpu, test = match.group(1, 2, 3)
                v = 300 + i * (10 if cpu == '4' else -10)
                if i < 5 and cpu == '4' and test == 'binder_ping_4k':
                    v += 100 if int(r) else 90000
                return f'{r},{cpu},{test},10,500,{v},'
            raw = re.sub(r'(?m)^(\d+),([47]),(binder_ping(?:_4k)?),10,\d+,300,', change, self.csv('fixed', i))
            before = self.info | {'uptime': str(350+20*i), 'cpu_psi': 'some avg10=1.0 total=100'}
            after = before | {'uptime': str(370+20*i), 'cpu_psi': f'some avg10=1.0 total={200100 if i < 5 else 400100}'}
            start = f'2026-12-12T12:{i//3:02d}:{20*(i%3):02d}+00:00'
            return dict(start_utc=start, binary_sha256='abc', controller_sha256='xyz', mode='fixed',
                        before=before, after=after, csv=raw, complete=True, control=self.control())
        a, b = [run(i) for i in reversed(range(5))], [run(i) for i in range(5, 10)]
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            bench.compare(a, b)
        lines = buf.getvalue().splitlines()
        primary = next(s for s in lines if s.startswith('PING thread_ns all:equal'))
        self.assertIn('saving=+2.50 HL=+2.50 band=[+2.50,+2.50] single=[+2.50,+2.50] adjacent=[+2.50,+2.50]',
                      primary)
        self.assertIn('runs= [30.0, 31.0, 32.0, 33.0, 34.0,', next(s for s in lines if 'thread_ns cpu4:empty' in s))
        self.assertTrue(any('cpu4:4k-empty' in s and 'saving=+10.00' in s for s in lines))
        self.assertIn('context CPU PSI some %: [1.00,1.00] [2.00,2.00] DISJOINT (diagnostic only)', lines)
        self.assertIn('same release: check repeatability, not an optimization', lines)
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            bench.compare(a)
            bench.compare(a[:3], b)
            bench.compare(a, b[:-1] + [b[-1] | {'start_utc': '2026-12-12T13:00:00+00:00'}])
            b[0]['after'][bench.BATTERY+'temp'] = '281'
            with self.assertRaisesRegex(ValueError, 'temperature'):
                bench.compare(a, b)
        self.assertIn('requires five processes', buf.getvalue())
        self.assertIn('inconsistent process window', buf.getvalue())
        self.assertNotIn(' band=', buf.getvalue())

    def test_peer_compares_same_batch_totals_and_rejects_mixed_series(self):
        control = self.control()
        runs = [dict(start_utc=str(i), binary_sha256='abc', controller_sha256='xyz', mode='peer',
                     before=self.info, after=dict(self.info, uptime='370'), csv=self.peer_csv(i),
                     complete=True, control=control) for i in range(6)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.compare(runs[:3], runs[3:])
            self.assertIn('image and boot identity unverified', out.getvalue())
            self.assertIn('@2496000kHz peer=CPU7@2880000kHz', out.getvalue())
            self.assertIn('total_cpu_ns all-valid base=112.73 ns/op ops=12672 slow=0/33', out.getvalue())
            for delta in [dict(mode='fixed'), dict(binary_sha256='other'), dict(controller_sha256='other'),
                          dict(control=control | {'restore': '2'}), dict(csv=self.csv('fixed'))]:
                with self.assertRaises(ValueError):
                    bench.compare(runs[:3], runs[3:5] + [runs[-1] | delta])

    def test_peer_and_paths_keep_boot_and_collection_boundaries(self):
        base, new, _ = self.window_groups()
        for i, x in enumerate(base + new):
            x.update(mode='peer', csv=self.peer_csv(i))
        with contextlib.redirect_stdout(io.StringIO()):
            bench.compare(base, new)
            for mode in ('peer', 'paths'):
                mixed = [x | dict(mode=mode) for x in base[:3] + new[3:]]
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'changed within'):
                    bench.compare(mixed)
            with self.assertRaisesRegex(ValueError, 'missing kernel'):
                bench.compare(base[:-1] + [base[-1] | dict(after=self.info | dict(uptime='101'))])
            for x in new:
                x['series_utc'] = new[0]['start_utc']
            bench.compare(new[::-1])
            with self.assertRaisesRegex(ValueError, 'mixed collection'):
                bench.compare(new[:-1] + [new[-1] | dict(series_utc='other')])
            for x in new:
                for t in ('before', 'after'):
                    x[t]['notes_sha256'] = 'f'*64
            with self.assertRaisesRegex(ValueError, 'conflicting kernel'):
                bench.compare(base, new)
            with self.assertRaisesRegex(ValueError, 'same kernel'):
                sensitivity.report(new, base, base)

    def test_peer_records_identity_without_window_preflight(self):
        before = self.info | dict(boot='1', slot='_b', notes_sha256='c'*64, boot_sha256='a'*64)
        before[bench.BATTERY+'status'] = 'Discharging'
        args = mock.Mock(mode='peer', release=before['release'], repeat_of=None)
        raw = ''.join(f'@{k}={v}\n' for k, v in self.control().items()) + self.peer_csv()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bench, 'ROOT', pathlib.Path(tmp)), \
                mock.patch.object(bench, 'connection'), mock.patch.object(bench, 'binary') as binary, \
                mock.patch.object(bench, 'snapshot') as probe, mock.patch.object(bench, 'execute') as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            binary.return_value.read_bytes.return_value = b'test'
            probe.side_effect = [before, before | dict(uptime='351'), before | dict(boot_sha256='b'*64)]
            execute.return_value = raw
            first = bench.record(args)
            self.assertEqual(first['series_utc'], first['start_utc'])
            self.assertEqual(probe.call_args.args[1], bench.window.IDENTITY)
            with self.assertRaisesRegex(ValueError, 'changed boot'):
                bench.record(args, first)
            execute.assert_called_once()

    def test_series_rejects_mixed_and_duplicate_data(self):
        runs = [dict(start_utc=str(i), binary_sha256='abc', controller_sha256='xyz', mode='dynamic',
                     before=self.info, after=dict(self.info, uptime='370'), csv=self.csv('dynamic', i),
                     complete=True) for i in range(3)]
        with contextlib.redirect_stdout(io.StringIO()):
            bench.compare(runs)
            for delta in (dict(mode='fixed'), dict(csv=runs[0]['csv']), dict(complete=False),
                          dict(after=self.info | {bench.BATTERY+'temp': '290'}), dict(controller_sha256='x')):
                with self.assertRaises(ValueError):
                    bench.compare(runs[:2] + [runs[-1] | delta])

    def test_archive_replay_reads_whole_mode_and_checks_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'evidence.zip'
            runs = [dict(mode='fixed', binary_sha256=hashlib.sha256(b'bin').hexdigest(),
                         controller_sha256=hashlib.sha256(b'ctl').hexdigest(), start_utc=i) for i in range(5)]
            with zipfile.ZipFile(path, 'w') as z:
                z.writestr('work/tools/luna-mi17-bench-v2', b'bin')
                z.writestr('tools/mi17_control.sh', b'ctl')
                z.writestr('evidence/device/mi17-dynamic-1.json', 'unrelated')
                for i in reversed(range(5)):
                    z.writestr(f'evidence/device/mi17-fixed-{i}.json', json.dumps(runs[i]))
            self.assertEqual(bench.load_runs([path], 'fixed'), runs)
            with self.assertRaisesRegex(ValueError, 'archived runs'):
                bench.load_runs([path], 'diag')
            with zipfile.ZipFile(path, 'a') as z:
                z.writestr('evidence/device/mi17-fixed-5.json', json.dumps(runs[0] | {'controller_sha256': 'bad'}))
            with self.assertRaisesRegex(ValueError, 'controller mismatch'):
                bench.load_runs([path], 'fixed')

    def test_cumulative_uses_operations_and_keeps_slow_batches(self):
        batches = [[dict(n=2, wall_ns=200, thread_ns=80) for _ in range(5)] for _ in range(2)]
        batches[1].append(dict(n=5, wall_ns=1000, thread_ns=200))
        self.assertEqual(bench.cumulative(batches, 'wall_ns'),
                         dict(ns=120, ops=25, batches=11, slow=1, threshold_ns=125, extra_ns=20, runs=[100, 2000/15]))
        self.assertEqual(bench.cumulative(batches, 'thread_ns')['slow'], 0)
        with self.assertRaises(ValueError):
            bench.cumulative(batches, 'p99_ns')
        self.assertIsNone(bench.cumulative([batches[0][:4], batches[1]], 'wall_ns'))

    def test_fixed_baseline_exposes_distribution_shift(self):
        base = [dict(n=2, total_cpu_ns=200) for _ in range(5)]
        new = [dict(n=3, total_cpu_ns=600) for _ in range(5)]
        new.append(dict(n=4, total_cpu_ns=500))  # 恰好等于基线阈值，不计慢批。
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.report_cost('4:futex_cross', 'all-valid', [base, new], 1, True, ('total_cpu_ns',))
        self.assertIn('ops=19 slow=0/6', out.getvalue())
        self.assertIn('slow_vs_base=5/6 (>125.00 ns/op)', out.getvalue())

    def test_replay_reports_all_paths_without_spurious_delta(self):
        def make(i):
            raw = self.csv('dynamic', i)
            for r in range(12):
                # 预热尖峰不可计入；新组含一次跨频慢批，缺页路径均不同。
                old = f'{r},7,fault_256k_default,10,{500+i},300,0,2880000,2880000,1,'
                wall = 99999 if not r else (2000 if r == 1 and i >= 3 else 1000)
                faults = 2 if i >= 3 else 1
                raw = raw.replace('\n' + old, f'\n{r},7,fault_256k_default,10,{wall},300,0,2880000,800000,{faults},')
            return dict(start_utc=str(i), binary_sha256='same', controller_sha256='same', mode='dynamic',
                        before=self.info, after=dict(self.info, uptime='370'), csv=raw, complete=True)

        base, new = [make(i) for i in range(3)], [make(i) for i in range(3, 6)]
        def report(thp=False):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                bench.compare(base, new, thp)
            return '\n'.join(line for line in out.getvalue().splitlines() if line.startswith('7:fault_256k_default'))
        text = report()
        self.assertIn('new kHz at start={2880000: 33} changed=33/33', text)
        self.assertIn('all-valid (descriptive) base=100.00 ns/op ops=330 slow=0/33', text)
        self.assertIn('new=109.09 ns/op ops=330 slow=3/33 extra=9.09', text)
        self.assertIn('insufficient matching', text)
        self.assertNotIn('slow_vs_base', text)
        self.assertNotIn('%', text)
        self.assertIn('(-9.09%)', report(True))
        for run in new:
            for r in range(2, 7):
                prefix = f'{r},7,fault_256k_default,10,1000,300,0,2880000,800000,'
                run['csv'] = run['csv'].replace(prefix + '2,', prefix + '1,')
        text = report()
        self.assertIn('all-valid (descriptive)', text)
        self.assertIn('matched base=100.00', text)
        self.assertIn('new=100.00 ns/op ops=150 slow=0/15', text)

    def window_csv(self, serial=0, timed_scale=1, ms=100):
        lines = [','.join(bench.window.COLUMNS if ms == 100 else bench.window.V2_COLUMNS)]
        for cpu, test, r in bench.window.order():
            khz = 2496000 if cpu == 4 else 2880000
            method = test.split('_')[0]
            n = 140000 if test == 'gettid' else 128
            prev = 1200000 if method == 'count' else 0
            wall = 1500000
            if method == 'timed':
                # 预热、核间工作量不等，首轮少完成一半事务；保留 100 us 越界。
                n = 8 if not r else (4000 if r == 1 else 8000) * (2 if cpu == 7 else 1) * timed_scale
                wall, prev = ms*1_000_000 + 100000, (ms*1_000_000 - 10000 if r else 0)
            tail = '15000,16000' if method == 'trace' else '0,0'
            lines.append(f'{r},{cpu},{test},{n},{wall},{wall//2+serial},{khz},{khz},0,0,0,1,-10,{tail},1,{prev}')
            if ms != 100:
                lines[-1] += f',{ms}'
        return '\n'.join(lines)

    def test_window_300ms_endpoints_and_protocol_separation(self):
        raw = self.window_csv(ms=300)
        cell = bench.summary(raw, 'window')['4:timed']
        self.assertEqual(cell['max_overrun_ns'], 100000)
        self.assertAlmostEqual(cell['ops_s'], 76000/3.001)
        for bad in (raw.replace(',300100000,', ',299999999,', 1),
                    raw.replace(',299990000,', ',300000000,', 1),
                    raw.replace(',300\n', ',100\n', 1), self.window_csv(ms=200)):
            with self.assertRaises(ValueError):
                bench.parse(bad, 'window')
        base, new, _ = self.window_groups()
        for i, x in enumerate(new):
            x['csv'] = self.window_csv(i, ms=300)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.compare(new)
            self.assertIn('timed=300ms', out.getvalue())
            with self.assertRaisesRegex(ValueError, 'mixed window durations'):
                bench.compare(base, new)

    def test_window_uses_actual_elapsed_total_ops_and_equal_cells(self):
        raw = self.window_csv()
        data = bench.summary(raw, 'window')
        self.assertEqual(data['4:timed']['ops'], 76000)
        self.assertEqual(data['4:timed']['max_overrun_ns'], 100000)
        self.assertAlmostEqual(data['4:timed']['ops_s'], 76000/1.001)
        self.assertAlmostEqual(data['equal:timed']['wall_ns'], 1001000000/76000 * .75)
        self.assertAlmostEqual(data['equal:timed']['ops_s'], 76000/1.001 / .75)
        self.assertEqual(data['4:trace']['p99_ns'], 16000)
        self.assertNotIn('p99_ns', data['4:timed'])
        self.assertEqual(bench.window.gap(50, 100), bench.window.gap(1/50, 1/100))
        lines = raw.splitlines()
        for bad in ('\n'.join([lines[0], lines[2], lines[1], *lines[3:]]), '\n'.join(lines[:-1]),
                    raw.replace(',100100000,', ',99999999,', 1), raw.replace(',99990000\n', ',100000000\n', 1),
                    raw.replace(',4000,', ',4001,', 1), raw.replace(',128,', ',120,', 1),
                    raw.replace('15000,16000', '0,0', 1), raw.replace('2496000', '800000', 1),
                    raw.replace(',-10,', ',0,', 1), raw.replace('prev_ns', 'other')):
            with self.assertRaises(ValueError):
                bench.parse(bad, 'window')
        with self.assertRaises(ValueError):
            bench.parse(raw, 'fixed')

    def test_isolated_batch_sensitivity_keeps_weights_and_clusters(self):
        metrics = ('thread_ns', 'wall_ns')
        rows = [dict(n=1, thread_ns=100, wall_ns=200) for _ in range(50)]
        rows[1] = dict(n=2, thread_ns=400, wall_ns=300)
        costs, flagged = sensitivity.cell(rows, metrics)
        self.assertEqual(flagged, [1])
        self.assertEqual(costs['thread_ns'][0], 5300/51)
        self.assertAlmostEqual(costs['thread_ns'][1], 5110/51)
        self.assertAlmostEqual(costs['wall_ns'][1], 10180/51)
        self.assertEqual(rows[1]['thread_ns'], 400)
        rows[2]['wall_ns'] = 500
        costs, flagged = sensitivity.cell(rows, metrics)
        self.assertEqual(flagged, [1, 2])
        for raw, limited in costs.values():
            self.assertEqual(raw, limited)

    def test_history_uses_matching_anchor_and_reports_uncertainty(self):
        old, base, _ = self.window_groups()
        sample = []
        for i, x in enumerate(old):
            info = dict(release='6.12.92-android16-luna-g9c89b1c8-4k', notes_sha256='f'*64, boot_sha256='e'*64)
            sample.append(x | dict(start_utc=x['start_utc'].replace('12:00:', '11:59:'),
                                   before=x['before'] | info, after=x['after'] | info,
                                   csv=self.window_csv(10+i, timed_scale=2)))
            base[i]['csv'] = self.window_csv(5+i, timed_scale=4)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            sensitivity.report(base, sample[::-1], old)
            self.assertIn('factor=0.250000 estimated=', out.getvalue())
            self.assertIn('raw=-50.000% limited=-50.000% omit=[-50.000,-50.000]%', out.getvalue())
            self.assertIn('direction uncertain', out.getvalue())
            with self.assertRaisesRegex(ValueError, 'same kernel'):
                sensitivity.report(base, old, sample)
            with self.assertRaisesRegex(ValueError, 'precede'):
                sensitivity.report(old, sample, base)
            with self.assertRaisesRegex(ValueError, 'five records'):
                sensitivity.report(base, sample[:-1])
            sample[0]['csv'] = self.window_csv(21, ms=300)
            with self.assertRaisesRegex(ValueError, 'mixed window durations'):
                sensitivity.report(base, sample, old)

    def window_groups(self):
        idle = dict(idle0='59 10000 9000 0', idle1='61 11600 10500 12000', idle2='63 13200 12000 24000')
        info = self.info | dict(boot='1', slot='_b', notes_sha256='c'*64, boot_sha256='a'*64)
        def make(i):
            before = info | dict(uptime=str(64+8*(i%5)), boot_sha256=('a' if i < 5 else 'b')*64)
            return dict(start_utc=f'2026-12-12T12:0{i//5}:{8*(i%5):02}+00:00', mode='window',
                        binary_sha256='d'*64, controller_sha256='e'*64, control=self.control(), complete=True,
                        csv=self.window_csv(i), before=before | ({} if i%5 else idle),
                        after=before | dict(uptime=str(70+8*(i%5))))
        return [make(i) for i in range(5)], [make(i) for i in range(5, 10)], idle

    def test_window_contrast_is_explicit_and_descriptive(self):
        base, new, _ = self.window_groups()
        key = bench.BATTERY+'temp'
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, 'distinct releases'):
                bench.compare(base, new, window_contrast=True)
            with self.assertRaisesRegex(ValueError, 'two window series'):
                bench.compare(base, window_contrast=True)
            for i, x in enumerate(new):
                for t in ('before', 'after'):
                    x[t].update(release='6.12.92-android16-luna-g9c89b1c8-4k', notes_sha256='f'*64)
                # 同样的时间完成双倍工作量：单位耗时减半，吞吐翻倍。
                x['csv'] = self.window_csv(i, timed_scale=2)
            with self.assertRaisesRegex(ValueError, 'same kernel'):
                bench.compare(base, new)
            for x in new:
                for t in ('before', 'after'):
                    x[t][key] = '290'
            with contextlib.redirect_stdout(io.StringIO()) as out:
                bench.compare(base, new, window_contrast=True)
            self.assertIn('different kernels, descriptive only', out.getvalue())
            self.assertIn('wall drop=+50.0000% throughput change=+100.0000%', out.getvalue())
            self.assertIn('median batch MAD%=[0.0, 0.0]', out.getvalue())
            self.assertNotIn('boot gap=', out.getvalue())
            for delta in (dict(boot_sha256='a'*64), dict(slot='_a'), dict(notes_sha256='c'*64),
                          dict(release=self.info['release'])):
                bad = [x | {k: x[k] | delta for k in ('before', 'after')} for x in new]
                with self.assertRaisesRegex(ValueError, 'distinct releases'):
                    bench.compare(base, bad, window_contrast=True)
            new[-1]['after'][key] = '321'
            with self.assertRaisesRegex(ValueError, 'temperature'):
                bench.compare(base, new, window_contrast=True)

    def test_window_requires_two_distinct_matching_boots_and_low_load(self):
        base, new, idle = self.window_groups()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(ValueError, 'timestamps'):
                bench.compare(base, new[:-1] + [new[-1] | dict(start_utc='2026-12-12T12:09:00+00:00')])
            bench.compare(base[::-1], new)
            self.assertIn('equal:timed', out.getvalue())
            self.assertIn('mean cell gap=', out.getvalue())
            self.assertIn('same kernel, two boots', out.getvalue())
            for delta in (dict(boot_sha256='a'*64), dict(slot='_a'), dict(notes_sha256='a'*64)):
                with self.assertRaisesRegex(ValueError, 'different boot'):
                    bench.compare(base, [x | {k: x[k] | delta for k in ('before', 'after')} for x in new])
            with self.assertRaisesRegex(ValueError, 'five processes'):
                bench.compare(base[1:], new)
            with self.assertRaisesRegex(ValueError, 'changed within'):
                bench.compare(base[:-1] + [base[-1] | dict(after=new[0]['after'] | dict(uptime='102'))])
            with self.assertRaisesRegex(ValueError, 'temperature'):
                bench.compare(base, new[:-1] + [new[-1] | dict(after=new[-1]['after'] | {bench.BATTERY+'temp':'281'})])
            bench.window.idle_check(idle | dict(idle2='63 13200 11780 134400'))
            self.assertIn('non-idle=20.00% CPU PSI some=6.12%', out.getvalue())
            for bad in ('63 13200 11779 24000', '63 13200 12000 11999', '63 1000 12000 24000', ''):
                with self.assertRaises(ValueError):
                    bench.window.idle_check(idle | dict(idle2=bad))

    def test_window_low_temperature_exception_checks_actual_peak(self):
        key = bench.BATTERY + 'temp'
        first = dict(before={key: '216'}, after={key: '220'}, control=dict(battery_peak='220'))
        second = dict(before={key: '250'}, after={key: '255'}, control=dict(battery_peak='255'))
        bench.check_temperatures([first], 'window', second['before'])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.check_temperatures([first, second], 'window', report=True)
        self.assertIn('low-temperature exception: spread=3.9 C, peak=25.5 C', out.getvalue())
        for mode in ('fixed', 'dynamic', 'diag', 'peer'):
            with self.assertRaisesRegex(ValueError, 'temperature'):
                bench.check_temperatures([first, second], mode)
        with self.assertRaisesRegex(ValueError, 'temperature'):
            bench.check_temperatures([first], 'window', {key: '256'})
        with self.assertRaisesRegex(ValueError, 'temperature'):
            bench.check_temperatures([first, second | dict(control=dict(battery_peak='256'))], 'window')
        bench.check_temperatures([second], 'window', {key: '280'})  # 原 3 °C 规则仍有效

    def test_window_preflight_refuses_before_upload(self):
        before = self.info | dict(boot='1', slot='_b', notes_sha256='c'*64, boot_sha256='a'*64,
                                  idle0='59 10000 9000 0', idle1='61 11600 10500 12000', idle2='63 13200 12000 24000')
        status = {bench.BATTERY+'status': 'Discharging'}
        before.update(status)
        ref = dict(before=before, after=before, control=self.control(), binary_sha256=hashlib.sha256(b'test').hexdigest(),
                   controller_sha256=hashlib.sha256(bench.CONTROL.read_bytes()).hexdigest())
        args = mock.Mock(mode='window', release=before['release'], notes_sha256='c'*64, repeat_of=[ref]*5)
        with mock.patch.object(bench, 'connection') as connect, mock.patch.object(bench, 'snapshot') as probe, \
                mock.patch.object(bench, 'binary') as binary, mock.patch.object(bench, 'execute') as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            binary.return_value.read_bytes.return_value = b'test'
            repeat = before | dict(boot_sha256='b'*64)
            for state, reason in [(before, 'different boot'), (repeat | dict(notes_sha256='d'*64), 'notes'),
                                  (repeat | dict(idle1='61 11600 9500 12000'), 'load high'),
                                  (repeat | {bench.BATTERY+'status': 'Charging'}, 'environment'),
                                  (repeat | {bench.BATTERY+'temp': '281'}, 'temperature')]:
                probe.return_value = state
                with self.assertRaisesRegex(ValueError, reason):
                    bench.record(args)
            execute.assert_not_called()
            connect.return_value.assert_not_called()
            self.assertIn(bench.window.IDLE, probe.call_args.args[1])

    def test_completed_boot_does_not_require_five_minutes(self):
        info = self.info | dict(boot='1', uptime='75.5')
        bench.ready(info)
        for bad in (dict(boot='0'), dict(uptime='nan'), dict(uptime='-1')):
            with self.assertRaises(ValueError):
                bench.ready(info | bad)
        runs = [dict(start_utc=str(i), binary_sha256='abc', mode='dynamic', before=info,
                     after=info | dict(uptime='80'), csv=self.csv('dynamic', i), complete=True) for i in range(3)]
        with contextlib.redirect_stdout(io.StringIO()):
            bench.compare(runs)

    def test_must_not_expand_existing_frequency_limits(self):
        bench.ready(self.info)
        for k, v in [('scaling_min_freq', '3000000'), ('scaling_max_freq', '2000000'),
                     ('scaling_available_frequencies', '123')]:
            with self.assertRaises(ValueError):
                bench.fixed_script(self.info | {bench.POLICY+'6/'+k: v})

    @unittest.skipUnless(shutil.which('sh') and sys.platform == 'linux', 'uses host POSIX shell')
    def test_actual_controller_restore_on_failure_and_success(self):
        # 用虚拟 sysfs 和替身命令执行真实控制逻辑，不向主机进程发信号或调优先级。
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for p, target in bench.CLOCKS.items():
                policy = root / f'policy{p}'
                (policy / 'stats').mkdir(parents=True)
                for key in ('scaling_min_freq', 'scaling_max_freq', 'scaling_available_frequencies'):
                    (policy / key).write_text(self.info[f'{bench.POLICY}{p}/{key}'])
                (policy / 'cpuinfo_cur_freq').write_text(str(target))
                (policy / 'stats/total_trans').write_text('100')
                (policy / 'stats/time_in_state').write_text(f'{target} 90\n800000 100\n')
            (root / 'status').write_text('State: T\nUid: 2000 2000 2000 2000\n')
            stub = '''pid=12345
lo0=800000 hi0=3200000 lo6=800000 hi6=3200000
id() { echo 0; }
getprop() { case "$1" in ro.product.device) echo pudding;; ro.soc.model) echo SM8850;; *) echo OS4.0.8.0.XPCCNXM;; esac; }
renice() { test "$*" = '-n -10 -p 12345'; }
taskset() { case "$*" in '10 cat ./policy0/cpuinfo_cur_freq'|'80 cat ./policy6/cpuinfo_cur_freq') cat "$3";; esac; }
readlink() { [ ! -e done ] && echo "$exe"; }
signal_mock() { [ "$1" = -CONT ] && echo yes > started; }
sleep() {
    if [ "$1" = 0.5 ] && [ -e started ]; then
        echo done > done
        for file in policy*/stats/time_in_state; do sed -i 's/ 90$/ 120/' "$file"; done
    fi
}
'''
            script = bench.CONTROL.read_text(encoding='utf-8').replace('/sys/devices/system/cpu/cpufreq', '.')
            script = script.replace(bench.BATTERY+'temp', 'temp').replace('/proc/$pid/status', 'status')
            script = script.replace('kill -', 'signal_mock -')
            self.assertNotIn('/sys/', script)
            for temp, fail_at in [('381', None), ('250', 'echo 2880000 > "$p6/scaling_min_freq"'),
                                  ('250', 'sleep 0.12'), ('250', None)]:
                (root / 'temp').write_text(temp)
                code = script.replace(fail_at, 'false') if fail_at else script
                proc = subprocess.run(['sh', '-c', stub+code], cwd=tmp, capture_output=True, text=True, timeout=6)
                for p in bench.CLOCKS:
                    for key in ('scaling_min_freq', 'scaling_max_freq'):
                        self.assertEqual((root / f'policy{p}' / key).read_text().strip(), self.info[f'{bench.POLICY}{p}/{key}'])
                if fail_at or temp == '381':
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn('@restore=', proc.stdout)
                else:
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    meta = dict(s[1:].split('=', 1) for s in proc.stdout.splitlines())
                    bench.validate_control(meta)
                    for delta in ({'restore': '2'}, {'end.6.transitions': '101'}, {'end.0.actual': '1'},
                                  {'end.0.residency': '2496000:120 800000:101'}):
                        with self.assertRaises(ValueError):
                            bench.validate_control(meta | delta)
