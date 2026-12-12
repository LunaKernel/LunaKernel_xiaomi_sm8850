# SPDX-License-Identifier: GPL-2.0-only
"""仅在机主确认已解锁、无通话、无浮窗且全程静置后显式调用；最后停留在设置。"""
import datetime
import json
import math
import re
import statistics
import time

COMPONENT = 'com.android.settings/.MiuiSettings'
TARGET = r'com\.android\.settings\/(com\.android\.settings)?\.MiuiSettings'
BATTERY = '/sys/class/power_supply/battery/'
# 设备端只判断状态，绝不回传窗口、通话或应用列表。两个卡槽均须明确空闲。
READY = r'''set -e
[ "$(getprop ro.build.version.release)" = 17 ]
[ "$(am get-current-user)" = 0 ]
[ "$(wm size)" = 'Physical size: 1220x2656' ]
[ "$(dumpsys power | sed -n 's/.*mWakefulness=//p' | head -n 1)" = Awake ]
[ "$(dumpsys window policy | sed -n 's/^[[:space:]]*showing=//p')" = false ]
[ "$(dumpsys telephony.registry | sed -n 's/^[[:space:]]*mCallState=//p' | tr -d '\n')" = 00 ]
'''
# 输入前同一 shell 内复检主屏全屏几何和唯一焦点，弹窗、分屏、格式不明一律停止。
FOCUS = rf'''[ "$(dumpsys window windows | sed -nE '
/^[[:space:]]*Window #[0-9]+ Window\{{[0-9a-f]+ u0 {TARGET}\}}:$/,/^[[:space:]]*Window #[0-9]+ Window\{{/ {{
  s/^[[:space:]]*mDisplayId=0 .*/main/p
  s/^.*[[:space:]](frame|mFrame)=\[0,0\]\[1220,2656\].*/full/p
}}')" = 'main
full' ]
[ "$(dumpsys window | sed -nE '/mCurrentFocus=/ {{
  s/^[[:space:]]*mCurrentFocus=Window\{{[0-9a-f]+ u0 {TARGET}\}}$/focused/
  s/^.*mCurrentFocus=.*$/other/
  p
}}')" = focused ]
'''
# 仅保留设置首页的帧表头及数值；不 reset，也不统计其他窗口。
FRAMES = rf'''dumpsys gfxinfo com.android.settings framestats | sed -nE '
/^[[:space:]]*Window: {TARGET}$/,/^[[:space:]]*Window: / {{
  /^Flags,/p
  /^[0-9]+,[-0-9.,]+$/p
}}' '''
COLD = READY + f'am start -W -S --user 0 -n {COMPONENT}'
HOME = 'sleep 0.6\n' + READY + FOCUS + 'input -d 0 keyevent KEYCODE_HOME'
HOT = 'sleep 0.6\n' + READY + f'am start -W --user 0 -n {COMPONENT}'
BASE = 'sleep 0.6\n' + READY + FOCUS + FRAMES
SCROLL = (READY + FOCUS + 'input -d 0 swipe 610 1640 610 1170 360\nsleep 0.45\n'
          + READY + FOCUS + FRAMES)


def launch(raw, expected):
    fields = dict(line.split(': ', 1) for line in raw.splitlines() if ': ' in line)
    if (fields.get('Status') != 'ok' or fields.get('LaunchState') != expected
            or not re.fullmatch(TARGET, fields.get('Activity', ''))
            or 'Error:' in raw or int(fields.get('TotalTime', 0)) <= 0):
        raise ValueError(f'expected a measured {expected} Settings launch')
    return dict(state=expected, total_ms=int(fields['TotalTime']), wait_ms=int(fields['WaitTime']))


def frames(raw):
    lines = raw.splitlines()
    if len(lines) < 2 or sum(line.startswith('Flags,') for line in lines) != 1:
        raise ValueError('missing or ambiguous Settings framestats')
    header = lines[0].split(',')
    result = []
    for line in lines[1:]:
        row = dict(zip(header, line.split(',')))
        result.append([int(row[k]) for k in ('Flags', 'IntendedVsync', 'FrameCompleted')])
    return result


def increment(anchor, rows):
    if not any(v == anchor for _, v, _ in rows):
        raise ValueError('frame buffer replaced or wrapped')
    # 只计有效的新帧；这是 HWUI 完成耗时，不是屏幕实际呈现间隔。
    samples = [[v, end] for flags, v, end in rows if not flags and anchor < v < end < 2**63 - 1]
    if len(samples) < 10:
        raise ValueError('insufficient new scroll frames')
    ms = sorted((end - v) / 1e6 for v, end in samples)
    return dict(anchor_ns=anchor, frames_ns=samples, count=len(ms),
                p95_ms=ms[math.ceil(.95 * len(ms)) - 1], p99_ms=ms[math.ceil(.99 * len(ms)) - 1])


def environment(info):
    keys = ('device', 'soc', 'ota', 'boot', 'page', 'state', 'thermal', 'release', 'uptime',
            BATTERY + 'temp', BATTERY + 'status', BATTERY + 'capacity')
    state = {k: info[k] for k in keys}
    if (tuple(state[k] for k in keys[:6]) != ('pudding', 'SM8850', 'OS4.0.8.0.XPCCNXM', '1', '4096', 'Awake')
            or float(state['uptime']) < 300 or int(state['thermal']) >= 2
            or int(state[BATTERY + 'temp']) >= 380 or int(state[BATTERY + 'capacity']) < 15):
        raise ValueError('requires an awake, steady Xiaomi 17 OTA08')
    state.update({k: v for k, v in info.items() if k.endswith((
        '/scaling_min_freq', '/scaling_max_freq', '/scaling_governor', '/enabled', '/defrag', '/comp_algorithm'))})
    return state


def compare_ui(base, new):
    for data in (base, new):
        if (not data['complete'] or data['component'] != COMPONENT or len(data['samples']) < 3
                or len(data['samples']) != data['requested']):
            raise ValueError('incomplete UI series')
    if base['start_utc'] == new['start_utc']:
        raise ValueError('duplicate UI series')
    def conditions(info):
        omit = ('release', 'uptime', BATTERY+'temp', BATTERY+'capacity')
        return {k: v for k, v in environment(info).items() if k not in omit}
    states = [run[t] for run in (base, new) for t in ('before', 'after')]
    temps = [int(s[BATTERY+'temp']) for s in states]
    if any(conditions(s) != conditions(states[0]) for s in states) or max(temps) - min(temps) > 30:
        raise ValueError('UI environment mismatch')
    for key, a in base['median_ms'].items():
        b = new['median_ms'][key]
        print(f'{key}: {a:.2f} -> {b:.2f} ms ({100*(1-b/a):+.2f}%)')


def record_ui(adb, snapshot, root, runs=5):
    if runs < 3:
        raise ValueError('need at least three independent UI runs')
    start = datetime.datetime.now(datetime.timezone.utc)
    deadline = time.monotonic() + 55

    def shell(command):
        remaining = deadline - time.monotonic()
        if remaining < 3:
            raise TimeoutError('UI budget exhausted')
        return adb('shell', command, timeout=min(remaining, 10))

    before = environment(snapshot(adb))
    data = dict(start_utc=start.isoformat(), component=COMPONENT, before=before,
                requested=runs, complete=False, samples=[])
    out = root / 'evidence/device' / start.strftime('mi17-ui-%Y%m%dT%H%M%S%fZ.json')
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8') as stream:
        print(out, flush=True)
        try:
            for i in range(runs):
                sample = {'run': i + 1}
                data['samples'].append(sample)
                sample['cold'] = launch(shell(COLD), 'COLD')
                shell(HOME)
                sample['hot'] = launch(shell(HOT), 'HOT')
                anchor = max(v for _, v, _ in frames(shell(BASE)))
                sample['scroll'] = increment(anchor, frames(shell(SCROLL)))
            after = data['after'] = environment(snapshot(adb))
            if (float(after['uptime']) < float(before['uptime']) or any(
                    before[k] != after[k] for k in ('release', 'thermal', BATTERY + 'status'))):
                raise ValueError('UI environment changed')
            data['median_ms'] = {key: statistics.median(s[group][field] for s in data['samples'])
                                 for key, group, field in [('cold', 'cold', 'total_ms'), ('hot', 'hot', 'total_ms'),
                                                           ('scroll_p95', 'scroll', 'p95_ms'),
                                                           ('scroll_p99', 'scroll', 'p99_ms')]}
            data['complete'] = True
        finally:
            json.dump(data, stream, indent=2)
            stream.write('\n')
    print('Settings UI medians (ms):', data['median_ms'])
    return data
