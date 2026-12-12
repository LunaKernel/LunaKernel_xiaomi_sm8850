# SPDX-License-Identifier: GPL-2.0-only
import contextlib
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import mi17_ui as ui

INFO = dict(device='pudding', soc='SM8850', ota='OS4.0.8.0.XPCCNXM', boot='1', page='4096',
            state='Awake', release='base', uptime='365', thermal='0', private='secret')
INFO.update({ui.BATTERY + k: v for k, v in [('status', 'Discharging'), ('temp', '251'), ('capacity', '62')]})
LAUNCH = f'Status: ok\nActivity: {ui.COMPONENT}\nTotalTime: 203\nWaitTime: 214\nLaunchState: '
TABLE = 'Flags,IntendedVsync,Other,FrameCompleted,\n0,1,0,200,\n'
NEW = TABLE + ''.join(f'0,{i + 1},0,{i + 1 + i * 1000000},\n' for i in range(1, 21))


class UiTests(unittest.TestCase):
    def test_record_three_independent_runs(self):
        adb = mock.Mock(side_effect=[LAUNCH + 'COLD', '42', '0\n' + LAUNCH + 'HOT', '42\n'+TABLE, NEW] * 3)
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            data = ui.record_ui(adb, lambda _: INFO, pathlib.Path(tmp), 3)
            text = next(pathlib.Path(tmp, 'evidence/device').glob('mi17-ui-*.json')).read_text()
            self.assertNotIn('secret', text)
            self.assertEqual(json.loads(text), data)
        self.assertTrue(data['complete'])
        with contextlib.redirect_stdout(io.StringIO()):
            ui.compare_ui(data, data | dict(start_utc='next'))
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                ui.compare_ui(data, data)
            with self.assertRaisesRegex(ValueError, 'environment'):
                ui.compare_ui(data, data | dict(start_utc='next', after=INFO | {ui.BATTERY+'temp': '320'}))
        self.assertEqual(data['median_ms']['scroll_p95'], 19)
        self.assertEqual(data['median_ms']['scroll_p99'], 20)
        self.assertEqual([c.args for c in adb.call_args_list],
                         [('shell', cmd) for cmd in (ui.COLD, ui.HOME, ui.HOT, ui.BASE, ui.SCROLL)] * 3)

    def test_unmeasured_resume_is_not_hot(self):
        raw = '0\n' + LAUNCH.replace('203', '0') + 'UNKNOWN (0)'
        sample, anchor = ui.resume('42', raw, '42\n'+TABLE)
        self.assertEqual(sample['state'], 'UNKNOWN (0)')
        self.assertEqual(sample['to_frame_ms'], .0002)
        self.assertEqual(ui.increment(anchor, ui.frames(NEW.replace('\n0,', '\n48,')))['count'], 20)
        for pid, text in [('43', raw), ('42', '1'+raw)]:
            with self.assertRaises(ValueError):
                ui.resume(pid, text, '42\n'+TABLE)

    def test_reject_unsafe_or_incomplete_samples(self):
        adb = mock.Mock()
        with self.assertRaises(ValueError):
            ui.record_ui(adb, lambda _: INFO, None, 2)
        self.assertEqual(ui.environment(INFO | dict(uptime='58'))['uptime'], '58')
        for bad in [dict(boot='0'), dict(uptime='nan'), dict(state='Asleep'), dict(device='other'),
                    dict(ota='other'), dict(thermal='2')]:
            with self.assertRaises(ValueError):
                ui.record_ui(adb, lambda _: INFO | bad, None)
        adb.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            adb.side_effect = [LAUNCH + 'COLD', '42', '0\n' + LAUNCH + 'WARM', '42\n'+TABLE]
            with self.assertRaises(ValueError):
                ui.record_ui(adb, lambda _: INFO, pathlib.Path(tmp))
            saved = next(pathlib.Path(tmp, 'evidence/device').glob('*.json'))
            self.assertFalse(json.loads(saved.read_text())['complete'])
            self.assertEqual(adb.call_count, 4)
        for anchor, table in [(1, TABLE), (99, NEW), (1, NEW + NEW), (1, NEW.replace('\n0,', '\n1,'))]:
            with self.assertRaises(ValueError):
                ui.increment(anchor, ui.frames(table))

    @unittest.skipUnless(shutil.which('sh'), 'needs local POSIX shell')
    def test_actual_guards_and_private_frame_filter_with_fake_services(self):
        # 仅运行宿主 sh；所有 Android 服务均由固定函数替代，无设备、无 adb。
        stub = r'''
getprop() { echo 17; }
am() { echo 0; }
wm() { echo 'Physical size: 1220x2656'; }
sleep() { :; }
input() { echo "gesture $*"; }
dumpsys() {
  case "$*" in
    power) echo ' mWakefulness=Awake';;
    'window policy') echo '      showing=false';;
    telephony.registry) printf '    mCallState=0\n    mCallState=0\n';;
    'window windows') printf ' Window #5 Window{f89 u0 com.android.settings/.MiuiSettings}:\n mDisplayId=0 task\n Frames: frame=[0,0][1220,2656]\n';;
    window) echo '  mCurrentFocus=Window{f89 u0 com.android.settings/.MiuiSettings}';;
    gfxinfo*) printf 'Window: secret\nFlags,Other\nWindow: com.android.settings/com.android.settings.MiuiSettings\nFlags,IntendedVsync,FrameCompleted,\n0,1,2,\nWindow: other\n0,2,3,\n';;
  esac
}
'''
        def run(code):
            return subprocess.run(['sh', '-c', code + ui.SCROLL], capture_output=True, text=True, timeout=5)
        ok = run(stub)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.splitlines(), ['gesture -d 0 swipe 610 1640 610 1170 360',
                                                   'Flags,IntendedVsync,FrameCompleted,', '0,1,2,'])
        for old, new in [('showing=false', 'showing=true'), ('mCallState=0', 'mCallState=1'),
                         ('mCurrentFocus=Window{f89 u0', 'mCurrentFocus=Window{f89 u1'),
                         ('[1220,2656]', '[1220,1300]'), ('echo 17', 'echo 16')]:
            result = run(stub.replace(old, new))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, '')
