#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""C1：只读预筛实际 C 编译命令；不执行归档内容，不预测性能。"""
import argparse
from collections import Counter
import csv
import io
from pathlib import Path, PurePosixPath
import shlex
import sys
import zipfile

REPORT = 'autofdo-compile-commands.current.tsv'
# 指定 Kbuild 编译单元，不按源文件名模糊匹配。C4 必须逐项独立复核。
GROUPS = (
    ('C3-mm', 'mm', 'page_alloc memory filemap memcontrol vmstat slub'),
    ('C3-mm', 'lib', 'maple_tree'),
    ('C3-vfs', 'fs', 'dcache namei open stat read_write'),
    ('C3-unix', 'net/unix', 'af_unix'),
    ('C3-epoll', 'fs', 'eventpoll eventfd'),
    ('C3-f2fs', 'fs/f2fs', 'namei dir data file node segment'),
    ('C4-core', 'kernel/sched', 'core'),
    ('C4-fair', 'kernel/sched', 'fair'),
    ('C4-futex', 'kernel/futex', 'waitwake core requeue pi syscalls'),
    ('C4-rcu', 'kernel/rcu', 'tree update'),
    ('C4-clock', 'kernel/time', 'sched_clock timekeeping hrtimer'),
    ('C4-lock', 'kernel/locking', 'mutex rwsem qspinlock'),
    ('C4-stats', 'kernel/sched', 'build_utility'),
    ('C4-stats', 'kernel/cgroup', 'rstat'),
    ('C4-stats', 'lib', 'percpu_counter'),
    ('keep', 'arch/arm64/kernel/pi', 'map_range'),
    ('keep', 'crypto', 'jitterentropy'),
    ('keep', 'lib/lz4', 'lz4_compress lz4hc_compress lz4_decompress'),
    ('keep', 'lib/lzo', 'lzo1x_decompress_safe'),
)
UNITS = {f'{folder}/.{name}.o.cmd': (group, f'{folder}/{name}')
         for group, folder, names in GROUPS for name in names.split()}
COLUMNS = 'group object state opt tune profile mlgo extra_alignment reason'.split()


def flags(row, unit):
    # 审计器保存的是 shlex.join 后的单阶段 argv，不接受包装脚本、响应文件或第二条命令。
    args = shlex.split(row['command'])
    if args and PurePosixPath(args[0]).name == 'ccache':
        args.pop(0)
    source = row['source']
    if (not args or PurePosixPath(args[0]).name != 'clang' or args.count('-c') != 1
            or args.count('-o') != 1 or args[-4:] != ['-c', '-o', unit + '.o', source]
            or not ('/' + source).endswith('/' + unit + '.c')
            or [a for a in args if a.endswith(('.c', '.S', '.bc', '.o'))] != [unit + '.o', source]
            or any(a.startswith('@') or a in (';', '&&', '||', '|') for a in args)):
        raise ValueError('ambiguous C producer')
    llvm = []
    driver = []
    tokens = iter(args[1:-4])
    for arg in tokens:
        if arg == '-mllvm':
            llvm.append(next(tokens, ''))
        elif arg.startswith('-mllvm='):
            llvm.append(arg.removeprefix('-mllvm='))
        elif arg == '--target':
            driver.append('--target=' + next(tokens, ''))
        else:
            driver.append(arg)
    if any(not a.startswith('-') for a in llvm):
        raise ValueError('invalid -mllvm')
    # 对照摘要与命令；-O 则按实际顺序取最后一项，保留 Kbuild 局部覆盖。
    for key, prefix, options in (
            ('target', '--target=', driver), ('effective_isa', '-march=', driver),
            ('effective_tune', '-mtune=', driver), ('profile', '-fprofile-sample-use=', driver),
            ('exttsp', '-enable-ext-tsp-block-placement=', llvm),
            ('exttsp_without_profile', '-ext-tsp-apply-without-profile=', llvm),
            ('autofdo_even_flow_distribution', '-sample-profile-even-flow-distribution=', llvm)):
        value = '--target=' + row[key] if key == 'target' else row[key]
        if [a for a in options if a.startswith(prefix)] != ([value] if value else []):
            raise ValueError('inconsistent or ambiguous ' + key)
    if str('-mgeneral-regs-only' in driver) != row['gpr_only']:
        raise ValueError('inconsistent gpr_only')
    return driver, llvm


def classify(row, group, unit):
    if row is None:
        return 'not-built', '', '', '', '', '', 'no saved command'
    if row['stage'] != 'clang-c' or row['target'] != 'aarch64-linux-gnu':
        return 'special', '', '', '', '', '', row['stage'] + '/' + row['target']
    driver, llvm = flags(row, unit)
    opt = next((a for a in reversed(driver) if a.startswith('-O')), '')
    advisors = {'regalloc-enable-advisor', 'regalloc-enable-priority-advisor', 'enable-ml-inliner'}
    mlgo = [a for a in llvm if a.lstrip('-').partition('=')[0] in advisors]
    align = [a for a in driver if a.startswith(('-falign-', '-fno-align-')) and a != '-falign-functions=4']
    align += [a for a in llvm if 'align' in a.partition('=')[0]]
    names = [a.lstrip('-').partition('=')[0] for a in mlgo + align]
    if len(names) != len(set(names)):
        raise ValueError('duplicate experiment option')
    reasons = []
    if group == 'keep':
        reasons.append('preserve object policy')
    if opt != '-O2':
        reasons.append('non-O2')
    if not row['profile'].endswith('/kernel.afdo'):
        reasons.append('missing kernel.afdo')
    if row['effective_tune'] != '-mtune=oryon-1' or not row['effective_isa']:
        reasons.append('check ISA/tune')
    if row['gpr_only'] != 'True' or '-mno-general-regs-only' in driver:
        reasons.append('not GPR-only')
    if (row['exttsp'] != '-enable-ext-tsp-block-placement=true'
            or row['exttsp_without_profile'] != '-ext-tsp-apply-without-profile=false'
            or row['autofdo_even_flow_distribution'] != '-sample-profile-even-flow-distribution=false'):
        reasons.append('check ExtTSP/Profi')
    special = ('-flto', '-mcpu=', '-funroll-', '-fno-unroll-', '-fno-profile-sample-use',
               '-fno-inline', '-mstrict-align', '-mno-unaligned-access', '-emit-llvm', '-Xclang')
    reasons.extend(a for a in driver if a.startswith(special))
    if mlgo or align:
        state = 'mixed'
        reasons.append('existing experiment; not a control')
    elif reasons:
        state = 'special'
    elif group.startswith('C4-'):
        state = 'review'
        reasons.append('independent wakeup/synchronization review')
    else:
        state = 'candidate'
        reasons.append('register allocation only')
    return (state, opt, row['effective_tune'], PurePosixPath(row['profile']).name,
            ' '.join(mlgo), ' '.join(align), '; '.join(reasons))


def screen(stream):
    reader = csv.DictReader(stream, delimiter='\t', strict=True)
    header = reader.fieldnames or []
    required = ('object stage target source effective_isa effective_tune profile gpr_only exttsp '
                'exttsp_without_profile autofdo_even_flow_distribution command').split()
    if len(set(header)) != len(header) or not set(required).issubset(header):
        raise ValueError('invalid compile audit header')
    selected = {}
    for row in reader:
        obj = row['object']
        if None in row or None in row.values() or not obj:
            raise ValueError(f'malformed audit row {reader.line_num}')
        if obj in UNITS:
            if obj in selected:
                raise ValueError('duplicate producer: ' + obj)
            selected[obj] = row
    if not selected:
        raise ValueError('no targeted objects in compile audit')
    results = []
    for obj, (group, unit) in UNITS.items():
        try:
            results.append((group, obj, *classify(selected.get(obj), group, unit)))
        except ValueError as exc:
            raise ValueError(f'{obj}: {exc}') from exc
    return results


def load(path):
    if path.name == REPORT:
        with path.open(encoding='utf-8', newline='') as stream:
            return screen(stream)
    with zipfile.ZipFile(path) as archive:
        files = [m for m in archive.infolist() if PurePosixPath(m.filename).name == REPORT]
        if len(files) != 1:
            raise ValueError('expected exactly one ' + REPORT)
        with archive.open(files[0]) as raw, io.TextIOWrapper(raw, encoding='utf-8', newline='') as stream:
            return screen(stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audit', type=Path, help='audit ZIP or ' + REPORT)
    args = parser.parse_args()
    try:
        results = load(args.audit)
    except (OSError, ValueError, zipfile.BadZipFile, csv.Error) as exc:
        parser.error(str(exc))
    writer = csv.writer(sys.stdout, delimiter='\t', lineterminator='\n')
    writer.writerow(COLUMNS)
    writer.writerows(results)
    counts = Counter(row[2] for row in results)
    states = ('candidate', 'review', 'special', 'mixed', 'not-built')
    print(*(f'{key}={counts[key]}' for key in states), file=sys.stderr)


if __name__ == '__main__':
    main()
