#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""只读预筛 C 编译命令，或逐函数对照一对 LLVM 22 优化记录。不执行归档内容，不预测性能。"""
import argparse
from collections import Counter
import csv
import io
import math
from pathlib import Path, PurePosixPath
import re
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
    ('C4-lock', 'kernel/locking', 'mutex rwsem qspinlock spinlock'),
    ('C4-lock', 'lib', 'lockref'),
    ('C4-entry', 'arch/arm64/kernel', 'syscall'),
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
    attrs = [a for a in llvm if a.lstrip('-').partition('=')[0] in
             ('force-attribute', 'force-remove-attribute', 'forceattrs-csv-path')]
    # Kbuild 默认启用 split；抵消拆分或改变样本消费的对象不能再充当空白对照。
    layout = [a for a in llvm if a.lstrip('-').partition('=')[0] in
              ('salvage-stale-profile', 'disable-ra-fsprofile-loader', 'disable-layout-fsprofile-loader')]
    layout += [a for a in driver if a in ('-fno-split-machine-functions', '-mno-global-merge', '-mglobal-merge')]
    align = [a for a in driver if a.startswith(('-falign-', '-fno-align-')) and a != '-falign-functions=4']
    align += [a for a in llvm if 'align' in a.partition('=')[0]]
    names = [a.lstrip('-').partition('=')[0] for a in mlgo + align + layout]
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
    if mlgo or align or attrs or layout:
        state = 'mixed'
        reasons.extend(attrs)
        reasons.extend(layout)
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


# LLVM 22 的函数级记录；Total*Cost 是后端估值，不能当作周期或相加排名。
COUNTERS = ('Spills', 'Reloads', 'FoldedSpills', 'FoldedReloads', 'VRCopies')
COSTS = tuple('Total' + c.removeprefix('VR') + 'Cost' for c in COUNTERS)
REG_FIELDS = tuple('Num' + c for c in COUNTERS) + COSTS


def remarks(text):
    """解析指定三个 pass 的 .opt.yaml 子集；不反序列化任意 YAML。"""
    stack, regs, samples = {}, {}, Counter()
    docs = re.split(r'^--- ', text, flags=re.M)
    if docs[0] or len(docs) == 1:
        raise ValueError('expected LLVM optimization records')
    for doc in docs[1:]:
        fields = re.findall(r'^(Pass|Name|Function):[ \t]+(.*)$', doc, re.M)
        if ([k for k, _ in fields] != ['Pass', 'Name', 'Function'] or not doc.endswith('...\n')
                or doc.count('\n...') != 1 or not re.fullmatch(r'[\w.$]+', fields[2][1])):
            raise ValueError('malformed LLVM record')
        stage, kind, fn = (v for _, v in fields)
        tag = '!Missed' if stage == 'regalloc' else '!Analysis'
        if not doc.startswith(tag + '\n') or doc.count('\nArgs:\n') != 1:
            raise ValueError('unexpected LLVM record format: ' + fn)
        if (stage, kind) == ('regalloc', 'LoopSpillReloadCopies'):
            continue  # 已包含在函数记录里，不能再加一次。
        values = {}
        for line in doc[:-4].partition('\nArgs:\n')[2].splitlines():
            item = re.fullmatch(r'  - (\w+):[ \t]*(.*)', line)
            if not item:
                raise ValueError('malformed LLVM argument: ' + fn)
            key, value = item.groups()
            if key in ('String', 'Function', 'LineOffset', 'Discriminator'):
                continue
            number = r"'[0-9]+(?:\.[0-9]+(?:e[+-]?[0-9]+)?)?'" if key in COSTS else r"'[0-9]+'"
            if key in values or not re.fullmatch(number, value):
                raise ValueError(f'invalid {key}: {fn}')
            values[key] = (float if key in COSTS else int)(value[1:-1])
        if (stage, kind) == ('sample-profile-impl', 'AppliedSamples') and values.keys() == {'NumSamples'}:
            samples[fn] += values['NumSamples'] > 0
        elif (stage, kind) == ('prologepilog', 'StackSize') and values.keys() == {'NumStackBytes'}:
            if fn in stack:
                raise ValueError('duplicate StackSize: ' + fn)
            stack[fn] = values['NumStackBytes']
        elif (stage, kind) == ('regalloc', 'SpillReloadCopies'):
            if (fn in regs or not values or values.keys() - set(REG_FIELDS)
                    or any((n in values) != (c in values) or not math.isfinite(values.get(c, 0))
                           for n, c in zip(REG_FIELDS, COSTS))):
                raise ValueError('invalid register allocation record: ' + fn)
            regs[fn] = tuple(values.get(k, 0) for k in REG_FIELDS)
        else:
            raise ValueError(f'unexpected record: {stage}/{kind} {fn}')
    if not stack or not regs or regs.keys() - stack.keys():
        raise ValueError('missing stack or register allocation evidence')
    # 无函数级分配记录不补零；内联后消失的符号不归给其他函数。
    missing = (None,) * len(REG_FIELDS)
    return {fn: (samples[fn], size, *regs.get(fn, missing)) for fn, size in stack.items()}


def compare_remarks(base, new):
    if base.keys() != new.keys():
        raise ValueError('function set changed; check inputs and inlining')
    writer = csv.writer(sys.stdout, delimiter='\t', lineterminator='\n')
    writer.writerow(['function', *(f'{key}_{side}' for key in ('positive_records', 'stack_B', *REG_FIELDS)
                                   for side in ('base', 'new'))])
    for fn in sorted(base):
        writer.writerow([fn, *(v for pair in zip(base[fn], new[fn]) for v in pair)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('audit', nargs='?', type=Path, help='audit ZIP or ' + REPORT)
    group.add_argument('--remarks', nargs=2, type=Path, metavar=('BASE', 'NEW'),
                       help='同一已核对输入的两个 .opt.yaml；只列观测值，不替代输入核验')
    args = parser.parse_args()
    try:
        if args.remarks:
            return compare_remarks(*(remarks(p.read_text(encoding='utf-8')) for p in args.remarks))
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
