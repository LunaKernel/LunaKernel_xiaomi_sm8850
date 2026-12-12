# SPDX-License-Identifier: GPL-2.0-only
import contextlib
import io
import pathlib
import sys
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
