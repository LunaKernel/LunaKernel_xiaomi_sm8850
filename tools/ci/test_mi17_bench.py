# SPDX-License-Identifier: GPL-2.0-only
import contextlib
import io
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import mi17_bench as bench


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
