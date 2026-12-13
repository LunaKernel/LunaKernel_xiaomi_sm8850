# SPDX-License-Identifier: GPL-2.0-only
"""使用与编译审计和 LLVM 22 记录同形的内存样本，不依赖本地缓存或工具链。"""
from contextlib import redirect_stdout
import csv
import io
from pathlib import Path
import sys
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mi17_mlgo as mlgo


def entry(unit='mm/filemap', extra=''):
    folder, name = unit.rsplit('/', 1)
    row = dict(object=f'{folder}/.{name}.o.cmd', stage='clang-c', target='aarch64-linux-gnu',
               source='/common/' + unit + '.c', effective_isa='-march=armv9.1-a',
               effective_tune='-mtune=oryon-1', profile='-fprofile-sample-use=/common/kernel.afdo',
               gpr_only='True', exttsp='-enable-ext-tsp-block-placement=true',
               exttsp_without_profile='-ext-tsp-apply-without-profile=false',
               autofdo_even_flow_distribution='-sample-profile-even-flow-distribution=false',
               frontend_threads='')
    row['command'] = ('ccache clang --target={target} {effective_isa} {effective_tune} -mgeneral-regs-only '
                      '-O2 -falign-functions=4 {profile} -mllvm {exttsp} -mllvm {exttsp_without_profile} '
                      '-mllvm {autofdo_even_flow_distribution} {extra} -c -o {unit}.o {source}'
                      ).format(extra=extra, unit=unit, **row)
    return row


def tsv(*rows):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, rows[0], delimiter='\t')
    writer.writeheader()
    writer.writerows(rows)
    stream.seek(0)
    return stream


def screen(*rows):
    return {r[1]: dict(zip(mlgo.COLUMNS, r)) for r in mlgo.screen(tsv(*rows))}


def record(stage, kind, fn='f', **fields):
    tag = '!Missed' if stage == 'regalloc' else '!Analysis'
    args = ''.join(f"  - {k}:    '{v}'\n" for k, v in fields.items())
    return f'--- {tag}\nPass:  {stage}\nName:  {kind}\nFunction:  {fn}\nArgs:\n{args}...\n'


class RemarksTests(unittest.TestCase):
    stack = record('prologepilog', 'StackSize', NumStackBytes=32)
    spills = record('regalloc', 'SpillReloadCopies', NumSpills=2, TotalSpillsCost='1.500000e+00',
                    NumFoldedReloads=3, TotalFoldedReloadsCost='4.000000e-02')

    def test_function_not_loop_and_missing_is_not_zero(self):
        text = (self.stack + self.spills + self.spills.replace('SpillReloadCopies', 'LoopSpillReloadCopies')
                + record('prologepilog', 'StackSize', 'leaf', NumStackBytes=0)
                + record('sample-profile-impl', 'AppliedSamples', NumSamples=0)
                + record('sample-profile-impl', 'AppliedSamples', NumSamples=50))
        with redirect_stdout(io.StringIO()) as out:
            mlgo.compare_remarks(mlgo.remarks(text), mlgo.remarks(text.replace("'32'", "'16'")))
        fn, leaf = csv.DictReader(io.StringIO(out.getvalue()), delimiter='\t')
        self.assertEqual((fn['function'], fn['positive_records_base'], fn['stack_B_new']), ('f', '1', '16'))
        self.assertEqual((fn['NumSpills_base'], fn['TotalSpillsCost_base']), ('2', '1.5'))
        self.assertEqual((fn['NumReloads_new'], fn['NumFoldedReloads_new']), ('0', '3'))
        self.assertEqual((leaf['stack_B_base'], leaf['NumSpills_base']), ('0', ''))

    def test_ambiguous_incomplete_or_unpaired_reports(self):
        sample = self.stack + self.spills
        for broken in ('', self.stack, self.spills, sample[:-5], sample + self.stack, sample + self.spills,
                       sample.replace('TotalSpillsCost', 'Other'), sample.replace('NumSpills', 'Name'),
                       sample.replace('1.500000e+00', 'nan'), sample.replace('1.500000e+00', '1.0e+999'),
                       sample.replace('!Missed', '!Analysis'), sample.replace('Args:', 'Args2:'),
                       sample.replace('  - NumSpills:', '- NumSpills:'), sample.replace("'2'", "'2.5'"),
                       sample.replace('Function:', 'Name:'), sample.replace('NumSpills:', "NumSpills: '1'\n  - NumSpills:")):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                mlgo.remarks(broken)
        with self.assertRaisesRegex(ValueError, 'function set'):
            mlgo.compare_remarks(mlgo.remarks(sample), mlgo.remarks(sample.replace('  f\n', '  g\n')))


class MLGOTests(unittest.TestCase):
    def test_exact_paths_and_independent_review(self):
        other = entry('drivers/mm/filemap')
        result = screen(other, other, entry('mm/memcontrol'), entry('mm/vmstat'), entry('fs/f2fs/node'),
                        entry('kernel/sched/core'), entry('kernel/futex/core'))
        self.assertNotIn(other['object'], result)
        self.assertEqual(result['mm/.filemap.o.cmd']['state'], 'not-built')
        for obj in ('mm/.memcontrol.o.cmd', 'mm/.vmstat.o.cmd', 'fs/f2fs/.node.o.cmd'):
            self.assertEqual(result[obj]['state'], 'candidate')
        for obj in ('kernel/sched/.core.o.cmd', 'kernel/futex/.core.o.cmd'):
            self.assertEqual(result[obj]['state'], 'review')

    def test_historical_mix_is_not_a_control(self):
        units = ('fs/dcache fs/eventpoll fs/namei fs/open kernel/futex/waitwake kernel/sched/core '
                 'kernel/sched/fair lib/maple_tree mm/filemap mm/memory mm/page_alloc mm/slub net/unix/af_unix')
        advisor = '-regalloc-enable-advisor=release'
        extra = f'-mllvm {advisor} -falign-loops=16 -mllvm -max-bytes-for-alignment=8'
        rows = [entry(unit, extra) for unit in units.split()]
        result = screen(*rows)
        for row in rows:
            item = result[row['object']]
            self.assertEqual(item['state'], 'mixed')
            self.assertEqual(item['mlgo'], advisor)
            self.assertEqual(item['extra_alignment'], '-falign-loops=16 -max-bytes-for-alignment=8')

    def test_single_experiments_and_macro_lookalikes(self):
        for flag in ('-mllvm=-regalloc-enable-advisor=release', '-falign-loops=16',
                     '-mllvm=-max-bytes-for-alignment=8', '-falign-functions=32'):
            with self.subTest(flag=flag):
                self.assertEqual(screen(entry(extra=flag))['mm/.filemap.o.cmd']['state'], 'mixed')
        macro = entry(extra="'-DNOTE=-regalloc-enable-advisor=release -falign-loops=16'")
        self.assertEqual(screen(macro)['mm/.filemap.o.cmd']['state'], 'candidate')

    def test_forced_callee_is_not_a_blank_control(self):
        opt = '-force-attribute=rcu_read_unlock_special:noinline'
        item = screen(entry('kernel/rcu/tree', '-mllvm ' + opt))['kernel/rcu/.tree.o.cmd']
        self.assertEqual((item['state'], item['mlgo']), ('mixed', ''))
        self.assertIn(opt, item['reason'])

    def test_overridden_machine_weights_are_not_controls(self):
        for unit, extra in [('arch/arm64/kernel/syscall', '-mllvm -salvage-stale-profile=true'),
                            ('kernel/locking/mutex', '-mllvm -disable-ra-fsprofile-loader=true'),
                            ('kernel/locking/rwsem', '-mllvm=--disable-layout-fsprofile-loader=true'),
                            ('kernel/locking/spinlock', '-mllvm -disable-layout-fsprofile-loader=true'),
                            ('lib/lockref', '-fno-split-machine-functions'), ('fs/dcache', '-mno-global-merge')]:
            row = entry(unit, '-fsplit-machine-functions ' + extra)
            item = screen(row)[row['object']]
            self.assertEqual((item['state'], item['mlgo'], item['extra_alignment']), ('mixed', '', ''))
            self.assertIn(extra.split()[-1].removeprefix('-mllvm='), item['reason'])
        regular = entry('kernel/locking/spinlock', "-fsplit-machine-functions '-DNOTE=-fno-split-machine-functions'")
        self.assertEqual(screen(regular)[regular['object']]['state'], 'review')
        with self.assertRaisesRegex(ValueError, 'duplicate experiment'):
            screen(entry(extra='-mllvm -disable-ra-fsprofile-loader=true -mllvm=--disable-ra-fsprofile-loader=false'))

    def test_effective_opt_and_exceptions(self):
        for unit, extra, opt in [('lib/lz4/lz4_compress', '-O3', '-O3'), ('crypto/jitterentropy', '-O0', '-O0'),
                                 ('lib/lzo/lzo1x_decompress_safe', '', '-O2'),
                                 ('arch/arm64/kernel/pi/map_range', '-Os -mstrict-align', '-Os'),
                                 ('mm/filemap', '-O3', '-O3'), ('mm/memory', '-flto=thin', '-O2')]:
            row = entry(unit, extra)
            item = screen(row)[row['object']]
            self.assertEqual((item['state'], item['opt']), ('special', opt))
        row = entry()
        row['command'] = row['command'].replace(row['profile'], '')
        row['profile'] = ''
        self.assertIn('kernel.afdo', screen(row)[row['object']]['reason'])

    def test_ambiguous_and_stale_commands_fail_closed(self):
        row = entry()
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            screen(row, dict(row, stage='clang-asm'))
        with self.assertRaisesRegex(ValueError, 'duplicate experiment'):
            screen(entry(extra='-mllvm -regalloc-enable-advisor=release -mllvm=--regalloc-enable-advisor=default'))
        with self.assertRaisesRegex(ValueError, 'invalid -mllvm'):
            screen(entry(extra='-mllvm'))
        cmd = row['command']
        for bad in ('echo ' + cmd, cmd + ' ; echo other', cmd.replace('mm/filemap.o', 'other.o'),
                    cmd.replace('filemap.c', 'memory.c'), cmd.replace('-O2', '@flags'),
                    cmd.replace('oryon-1', 'other'), cmd.replace('-O2', '--target=host -O2'),
                    cmd.replace('=true', '=false'), cmd + " '"):
            with self.subTest(command=bad), self.assertRaisesRegex(ValueError, 'filemap'):
                screen(dict(row, command=bad))
        with self.assertRaisesRegex(ValueError, 'header'):
            mlgo.screen(io.StringIO('object\tobject\n'))

    def test_zip_requires_exactly_one_current_report(self):
        archive = io.BytesIO()
        archive.name = 'audit.zip'
        with zipfile.ZipFile(archive, 'w') as bundle:
            bundle.writestr(mlgo.REPORT.replace('current', 'preflight'), 'ignore')
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            mlgo.load(archive)
        with zipfile.ZipFile(archive, 'a') as bundle:
            bundle.writestr(mlgo.REPORT, tsv(entry()).getvalue())
        self.assertEqual(mlgo.load(archive), mlgo.screen(tsv(entry())))
        with zipfile.ZipFile(archive, 'a') as bundle:
            bundle.writestr('other/' + mlgo.REPORT, tsv(entry()).getvalue())
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            mlgo.load(archive)
