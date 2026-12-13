"""Exercise the real preflight/final saved-command audit, without building bitcode."""
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit_compile_commands as audit
import mi17_binder as binder


class CompilerAuditTests(unittest.TestCase):
    baseline_units = {'mm/.slub.o.cmd': 'mm/slub', 'fs/.dcache.o.cmd': 'fs/dcache'}
    mlgo_units = {**baseline_units, 'kernel/sched/.fair.o.cmd': 'kernel/sched/fair',
                  'fs/f2fs/.namei.o.cmd': 'fs/f2fs/namei'}
    syscall = 'arch/arm64/kernel/syscall'
    syscall_cmd = 'arch/arm64/kernel/.syscall.o.cmd'
    syscall_flags = ('-fno-split-machine-functions -mllvm -salvage-stale-profile=true '
                     '-mllvm -disable-ra-fsprofile-loader=true -mllvm -disable-layout-fsprofile-loader=true')
    rcu = 'kernel/rcu/tree'
    rcu_cmd = 'kernel/rcu/.tree.o.cmd'
    rcu_flag = '-mllvm -force-attribute=rcu_read_unlock_special:noinline'
    page = 'mm/page_alloc'
    page_cmd = 'mm/.page_alloc.o.cmd'
    pcp_flag = '-mllvm -force-attribute=free_pcppages_bulk:noinline'
    compact = ('-mllvm -force-attribute=dput:minsize -mno-global-merge '
               '-mllvm -force-attribute=__preempt_count_dec_and_test:alwaysinline')
    migrate_flag = '-mllvm -force-attribute=migrate_enable:optsize'
    lse_flags = '-mllvm -disable-ra-fsprofile-loader=true -mllvm -disable-layout-fsprofile-loader=true'
    lock_units = {'kernel/locking/.mutex.o.cmd': 'kernel/locking/mutex',
                  'kernel/locking/.rwsem.o.cmd': 'kernel/locking/rwsem',
                  'lib/.lockref.o.cmd': 'lib/lockref',
                  'kernel/locking/.spinlock.o.cmd': 'kernel/locking/spinlock'}

    def layout_flags(self, unit):
        return ('-fno-split-machine-functions ' if unit == 'lib/lockref' else '') + self.lse_flags

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = '/common/gki/aarch64/afdo/kernel.afdo'
        self.unit = 'arch/arm64/kernel/pi/map_range'
        self.record = 'arch/arm64/kernel/pi/.map_range.o.cmd'
        layout = '-enable-ext-tsp-block-placement=1 -ext-tsp-apply-without-profile=0'
        autofdo = '-sample-profile-even-flow-distribution=1'
        llvm = layout + ' ' + autofdo
        self.clang = ('ccache clang --target=aarch64-linux-gnu -march=arch -mtune=tune '
                      '-mgeneral-regs-only -c ' + ' '.join('-mllvm ' + arg for arg in llvm.split()))
        rust = ("rustc --target=aarch64-unknown-none-softfloat -Ctarget-cpu=generic "
                "-Ztune-cpu=tune -Ctarget-feature=-neon -Ccodegen-units=1 -Zprofile-sample-use=prof "
                f"'-Cllvm-args={llvm}'")
        self.rust = rust
        for name in ('mm/.filemap.o.cmd', 'fs/f2fs/.node.o.cmd',
                     'rust/helpers/.helpers.bc.cmd'):
            self.save(name, self.clang + ' -fprofile-sample-use=prof src.c')
        self.save('rust/.kernel.o.cmd', rust + ' src.rs; ' + self.clang + ' src.bc')
        self.save('rust/.core.o.cmd', rust + ' -Zthreads=8 src.rs')
        for record, unit in self.mlgo_units.items():
            self.save(record, self.producer(unit))
        self.save(self.syscall_cmd, self.producer(self.syscall))
        self.save(self.rcu_cmd, self.producer(self.rcu))
        self.save(self.page_cmd, self.producer(self.page))
        self.save(audit.SCHED_CMD, self.producer('kernel/sched/core'))
        for record, unit in self.lock_units.items():
            self.save(record, self.producer(unit))
        self.argv = ['audit', str(self.root), self.profile, 'arch', 'tune', '-neon', str(self.root / 'report.tsv'),
                     'toolchain', layout, '8', autofdo]

    def producer(self, unit, extra=''):
        if unit in (self.syscall, self.rcu, self.page, 'fs/dcache', 'kernel/sched/core', *self.lock_units.values()):
            extra = ('-fdebug-info-for-profiling -mllvm -enable-fs-discriminator=true '
                     '-mllvm -improved-fs-discriminator=true -fsplit-machine-functions ' + extra)
        return (self.clang.replace(' -c ', ' ') + ' -O2 -fprofile-sample-use=prof ' + extra
                + f' -c -o {unit}.o /common/{unit}.c')

    def save(self, name, cmd):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        units = {**self.mlgo_units, **self.lock_units, self.syscall_cmd: self.syscall, self.rcu_cmd: self.rcu,
                  self.page_cmd: self.page, audit.SCHED_CMD: 'kernel/sched/core', audit.BINDER_CMD: audit.BINDER_UNIT}
        target = units[name] + '.o' if name in units else 'obj'
        path.write_text(f'savedcmd_{target} := ' + cmd.replace('sample-use=prof', 'sample-use=' + self.profile) + '\n')

    def run_audit(self, *flags):
        with mock.patch.object(sys, 'argv', [*self.argv, *flags]), mock.patch.object(audit, 'audit_bitcode'), \
                contextlib.redirect_stdout(io.StringIO()):
            audit.main()

    def test_only_final_requires_real_strict_aligned_early_c_producer(self):
        self.run_audit('--preflight')
        with self.assertRaisesRegex(SystemExit, 'missing required compiler stage: .*map_range.o.cmd/clang-c'):
            self.run_audit()
        tail = ' -o ' + self.unit + '.o ' + self.unit + '.c'
        cmd = self.clang + ' -mno-strict-align -mstrict-align' + tail
        self.save(self.record, cmd)
        self.run_audit()
        for invalid, message in [
                (cmd.replace(' -mstrict-align', ''), 'strict alignment lost'),
                (cmd + ' -mno-strict-align', 'strict alignment lost'),
                (cmd + ' -munaligned-access', 'strict alignment lost'),
                (cmd.replace('-mstrict-align', '-mstrict-align-extra'), 'strict alignment lost'),
                (cmd.replace(self.unit + '.c', self.unit + '.S'), 'missing required compiler stage'),
                (cmd.replace(self.unit + '.o', 'other.o'), 'missing actual early boot C producer'),
                ('echo ' + cmd, 'missing actual early boot C producer'),
                (cmd.replace('--target=aarch64-linux-gnu', '--target=x86_64-linux-gnu'),
                 'missing required compiler stage')]:
            with self.subTest(command=invalid):
                self.save(self.record, invalid)
                with self.assertRaisesRegex(SystemExit, message):
                    self.run_audit()
        self.run_audit('--preflight')  # stale map_range command is out of scope

    def configure(self, switch, digest=binder.MAP_SHA256, thread='0'):
        source = (binder.MAP.parent / 'build.sh').read_text()
        script = source[:source.index('\nverify_autofdo_compile_commands() {')] + '''
        HOST_WORKSPACE_DIR=$1 AUDIT_DIR=$2 RUST_BINDER_REMAP=$3 RUST_BINDER_REMAP_SHA256=$4 RUST_BINDER_THREAD_COLD=$5
        MAKE_ARGS=(CLANG_AUTOFDO_PROFILE=prof)
        configure_binder_remap
        printf '%s\\n' "${MAKE_ARGS[@]}" "${BINDER_AUDIT_ARGS[@]}"
        '''
        return subprocess.run(['bash', '-c', script, 'fixture', str(binder.MAP.parents[1]), str(self.root),
                               switch, digest, thread], capture_output=True, text=True, timeout=10)

    def binder_stages(self, thread='0'):
        self.save(self.record, self.clang + f' -mstrict-align -o {self.unit}.o {self.unit}.c')
        result = self.configure('1', thread=thread)
        self.assertEqual(result.returncode, 0, result.stderr)
        profile, flags, option, *extra = result.stdout.splitlines()
        self.assertEqual((profile, option), ('CLANG_AUTOFDO_PROFILE=prof', '--binder-remap'))
        self.assertEqual(extra, ['--binder-thread-cold'] if thread == '1' else [])
        self.assertTrue(flags.startswith('RUSTFLAGS_rust_binder_main.o='))
        unit = audit.BINDER_UNIT
        producer = (f'OBJTREE={self.root} {self.rust} {flags.split("=", 1)[1]} '
                    f'--emit=llvm-bc={unit}.bc /common/{unit}.rs')
        consumer = self.clang.replace(' -c ', ' ') + f' -c {unit}.m.bc -o {unit}.o'
        return producer, consumer

    def test_binder_off_and_preflight_do_not_require_fresh_binder(self):
        self.assertEqual(self.configure('0').stdout.splitlines(), ['CLANG_AUTOFDO_PROFILE=prof'])
        self.assertNotEqual(self.configure('x').returncode, 0)
        self.assertNotEqual(self.configure('1', 'bad').returncode, 0)
        producer, consumer = self.binder_stages()
        self.assertNotEqual(self.configure('1').returncode, 0)  # cannot reuse remarks
        self.save(audit.BINDER_CMD, producer + '; ' + consumer)
        self.run_audit('--preflight', '--binder-remap')
        with self.assertRaisesRegex(SystemExit, 'unexpected Binder remap or remarks while disabled'):
            self.run_audit()
        self.save(audit.BINDER_CMD, self.rust + ' src.rs; ' + consumer)
        self.run_audit()

    def test_binder_thread_creation_is_cold_only_on_its_rustc_producer(self):
        for remap, thread in [('0', '1'), ('1', '2'), ('1', '')]:
            self.assertNotEqual(self.configure(remap, thread=thread).returncode, 0)
        producer, consumer = self.binder_stages(thread='1')
        attr = '-force-attribute=' + audit.THREAD_NEW + ':cold'
        flag = '-Cllvm-args=' + attr
        flags = ('--binder-remap', '--binder-thread-cold')
        good = producer + '; ' + consumer
        self.assertEqual(good.count(flag), 1)
        self.save(audit.BINDER_CMD, good)
        self.run_audit('--preflight', *flags)
        with self.assertRaisesRegex(SystemExit, 'requires Binder remap'):
            self.run_audit(flags[1])
        with self.assertRaisesRegex(SystemExit, 'function attribute'):
            self.run_audit(flags[0])
        record = self.root / audit.BINDER_CMD
        record.write_text(record.read_text().replace('savedcmd_' + audit.BINDER_UNIT, 'savedcmd_wrong'))
        with self.assertRaisesRegex(SystemExit, 'mismatched saved target'):
            self.run_audit(*flags)
        for bad in [good.replace(flag, ''), good.replace(flag, flag + ' ' + flag),
                    good.replace(':cold', ':noinline'), good.replace(audit.THREAD_NEW, audit.THREAD_LOOKUP),
                    good.replace(' -c ', ' -mllvm ' + attr + ' -c ')]:
            self.save(audit.BINDER_CMD, bad)
            with self.subTest(command=bad), self.assertRaisesRegex(SystemExit, 'function attribute'):
                self.run_audit(*flags)
        self.save(audit.BINDER_CMD, good)
        symbol = f'00000000000020b0 l     F .text.unlikely.\t00000000000005f0 {audit.THREAD_NEW}\n'
        text = (symbol + f'0000000000015080 <{audit.THREAD_LOOKUP}>:\n'
                '  0000000000015244:  R_AARCH64_CALL26\t.text.unlikely.+0x20b0\n')
        with mock.patch.object(audit, 'audit_binder'), \
                mock.patch.object(audit.subprocess, 'check_output', return_value=text) as dump:
            self.run_audit(*flags)
            self.assertEqual(dump.call_args.args[0][-1], self.root / (audit.BINDER_UNIT + '.o'))
            for bad in [symbol + text, text.replace('F .text.unlikely.', 'F .text.'),
                        text.replace('+0x20b0', '+0x20b4'), text.replace('CALL26', 'JUMP26'),
                        text.replace(audit.THREAD_LOOKUP, 'other'), text + text.splitlines(True)[-1]]:
                dump.return_value = bad
                with self.subTest(dump=bad), self.assertRaisesRegex(SystemExit, 'Binder AutoFDO audit failed'):
                    self.run_audit(*flags)
        self.save('rust/.core.o.cmd', self.rust + ' -Zthreads=8 ' + flag + ' src.rs')
        with self.assertRaisesRegex(SystemExit, 'function attribute'):
            self.run_audit('--preflight', *flags)

    def test_binder_only_rejects_mixed_stale_and_duplicate_commands(self):
        producer, consumer = self.binder_stages()
        for cmd, message in [
                (producer, 'missing required compiler stage'),
                (producer + '; ' + producer + '; ' + consumer, 'duplicate Binder'),
                (self.rust + ' src.rs; ' + consumer, 'ambiguous Binder'),
                (producer.replace(str(binder.MAP), '/old/map') + '; ' + consumer, 'ambiguous Binder'),
                (producer.replace('-Zprofile-sample-use=prof', '-Zprofile-sample-use=old -Zprofile-sample-use=prof')
                 + '; ' + consumer, 'rustc producer'),
                (producer.replace('binder-remarks', 'previous') + '; ' + consumer, 'ambiguous Binder'),
                ('echo ' + producer + '; ' + consumer, 'rustc producer'),
                (producer.replace('.bc ', '.other.bc ') + '; ' + consumer, 'rustc producer'),
                (producer + '; ' + consumer.replace('.m.bc', '.bc'), 'bitcode consumer'),
                (producer + '; ' + consumer + ' -fprofile-sample-use=prof', 'duplicate AutoFDO'),
                (producer + '; ' + consumer + ' -mllvm --sample-profile-remapping-file=m', 'misplaced Binder'),
                (producer.replace('-Cremark=', '-Cllvm-args=-sample-profile-remapping-file=m -Cremark=')
                 + '; ' + consumer, 'ambiguous Binder')]:
            with self.subTest(cmd=cmd), self.assertRaisesRegex(SystemExit, message):
                self.save(audit.BINDER_CMD, cmd)
                self.run_audit('--binder-remap')
        self.save(audit.BINDER_CMD, producer + '; ' + consumer)
        for option in ('--codegen llvm-args=', '--codegen=llvm-args='):
            self.save('rust/.core.o.cmd', self.rust + f' -Zthreads=8 {option}-sample-profile-remapping-file=m src.rs')
            with self.assertRaisesRegex(SystemExit, 'misplaced Binder'):
                self.run_audit('--binder-remap')
        self.save('rust/.core.o.cmd', self.rust + ' -Zthreads=8 src.rs')
        for extra, message in [('-mllvm=-sample-profile-remapping-file=map', 'misplaced Binder'),
                               ('-mllvm -regalloc-enable-advisor=release', 'misplaced MLGO'),
                               ('-falign-loops=16', 'alignment'), ('-mllvm -max-bytes-for-alignment=8', 'alignment')]:
            with self.subTest(flag=extra), self.assertRaisesRegex(SystemExit, message):
                self.save('mm/.filemap.o.cmd', self.clang + ' -fprofile-sample-use=prof ' + extra + ' src.c')
                self.run_audit('--binder-remap')

    def test_object_make_scope_and_rollback(self):
        source = (binder.MAP.parent / 'build.sh').read_text()
        script = source[:source.index('\nverify_autofdo_compile_commands() {')] + '''
        MAKE_ARGS=() SM8850_SLUB_DCACHE_MLGO=$1 SM8850_FAIR_MLGO=$2 SM8850_F2FS_NAMEI_MLGO=$3 RUST_BINDER_REMAP=$4
        SM8850_SYSCALL_IR_PROFILE=$5 SM8850_NOINLINE=$6 SM8850_PAGE_ALLOC_MLGO=$7
        SM8850_DPUT_COMPACT=$8 SM8850_MIGRATE_COMPACT=$9 SM8850_LSE_LAYOUT=${10}
        configure_object_flags
        echo "audit:${OBJECT_AUDIT_ARGS[*]}"
        make -s --no-print-directory "${MAKE_ARGS[@]}" recurse
        '''
        (self.root / 'Makefile').write_text('recurse:\n\t+$(MAKE) mm/slub.o fs/dcache.o kernel/sched/fair.o '
                                            'fs/f2fs/namei.o fs/namei.o fs/f2fs/dir.o kernel/futex/syscalls.o '
                                            'arch/arm64/kernel/syscall.o fs/syscall.o kernel/rcu/tree.o fs/tree.o '
                                            'mm/page_alloc.o fs/page_alloc.o kernel/locking/mutex.o fs/mutex.o '
                                            'kernel/locking/rwsem.o fs/rwsem.o lib/lockref.o fs/lockref.o '
                                            'kernel/locking/spinlock.o fs/spinlock.o kernel/locking/qspinlock.o '
                                            'kernel/sched/core.o fs/core.o fs/fair.o fs/slub.o rust/kernel.o\n'
                                            '%.o:\n\t@echo "$@:$(CFLAGS_KERNEL)"\n')

        def probe(base, fair, namei, binder_switch='1', syscall='0', noinline='0', page='0', dput='0', migrate='0',
                  lse='0'):
            args = ['bash', '-c', script, 'probe', base, fair, namei, binder_switch, syscall, noinline, page, dput,
                    migrate, lse]
            return subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=10)

        flags = '-mllvm -regalloc-enable-advisor=release'
        for base, fair, namei, arg in [('0', '0', '0', ''), ('1', '0', '0', '--slub-dcache-mlgo'),
                                       ('1', '1', '0', '--slub-dcache-mlgo --fair-mlgo'),
                                       ('1', '1', '1', '--slub-dcache-mlgo --fair-mlgo --f2fs-namei-mlgo')]:
            opt = flags if base == '1' else ''
            for syscall in (('0', '1') if fair == '1' else ('0',)):
                result = probe(base, fair, namei, syscall=syscall)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    'audit:' + arg + (' --syscall-ir-profile' if syscall == '1' else ''),
                    'mm/slub.o:' + opt, 'fs/dcache.o:' + opt,
                    'kernel/sched/fair.o:' + (flags if fair == '1' else ''),
                    'fs/f2fs/namei.o:' + (flags if namei == '1' else ''),
                    'fs/namei.o:', 'fs/f2fs/dir.o:', 'kernel/futex/syscalls.o:',
                    'arch/arm64/kernel/syscall.o:' + (self.syscall_flags if syscall == '1' else ''),
                    'fs/syscall.o:', 'kernel/rcu/tree.o:', 'fs/tree.o:', 'mm/page_alloc.o:', 'fs/page_alloc.o:',
                    'kernel/locking/mutex.o:', 'fs/mutex.o:',
                    'kernel/locking/rwsem.o:', 'fs/rwsem.o:', 'lib/lockref.o:', 'fs/lockref.o:',
                    'kernel/locking/spinlock.o:', 'fs/spinlock.o:', 'kernel/locking/qspinlock.o:',
                    'kernel/sched/core.o:', 'fs/core.o:', 'fs/fair.o:', 'fs/slub.o:', 'rust/kernel.o:'])
                if fair == '1':
                    extra = probe(base, fair, namei, syscall=syscall, noinline='rcu_read_unlock_special')
                    self.assertEqual(extra.returncode, 0, extra.stderr)
                    expected = result.stdout.splitlines()
                    expected[0] += ' --noinline=rcu_read_unlock_special'
                    expected[expected.index('kernel/rcu/tree.o:')] += self.rcu_flag
                    self.assertEqual(extra.stdout.splitlines(), expected)
                    both = probe(base, fair, namei, syscall=syscall, page='1',
                                 noinline='rcu_read_unlock_special free_pcppages_bulk')
                    self.assertEqual(both.returncode, 0, both.stderr)
                    expected[0] = ('audit:' + arg + ' --page-alloc-mlgo' + (' --syscall-ir-profile' if syscall == '1' else '')
                                   + ' --noinline=rcu_read_unlock_special --noinline=free_pcppages_bulk')
                    expected[expected.index('mm/page_alloc.o:')] += flags + ' ' + self.pcp_flag
                    self.assertEqual(both.stdout.splitlines(), expected)
                    compact = probe(base, fair, namei, syscall=syscall, page='1', dput='1',
                                    noinline='rcu_read_unlock_special free_pcppages_bulk')
                    self.assertEqual(compact.returncode, 0, compact.stderr)
                    expected[0] = expected[0].replace(' --noinline=', ' --dput-compact --noinline=', 1)
                    expected[expected.index('fs/dcache.o:' + flags)] += ' ' + self.compact
                    self.assertEqual(compact.stdout.splitlines(), expected)
                    migrate = probe(base, fair, namei, syscall=syscall, page='1', dput='1', migrate='1',
                                    noinline='rcu_read_unlock_special free_pcppages_bulk')
                    self.assertEqual(migrate.returncode, 0, migrate.stderr)
                    expected[0] = expected[0].replace(' --noinline=', ' --migrate-compact --noinline=', 1)
                    expected[expected.index('kernel/sched/core.o:')] += self.migrate_flag
                    self.assertEqual(migrate.stdout.splitlines(), expected)
                    locks = probe(base, fair, namei, syscall=syscall, page='1', dput='1', migrate='1',
                                  lse='mutex rwsem lockref spinlock',
                                  noinline='rcu_read_unlock_special free_pcppages_bulk')
                    self.assertEqual(locks.returncode, 0, locks.stderr)
                    for unit in self.lock_units.values():
                        lock_arg = ' --lse-layout=' + Path(unit).name
                        expected[0] = expected[0].replace(' --noinline=', lock_arg + ' --noinline=', 1)
                        expected[expected.index(unit + '.o:')] += self.layout_flags(unit)
                    self.assertEqual(locks.stdout.splitlines(), expected)
        for unit in self.lock_units.values():
            single = probe('1', '1', '0', lse=Path(unit).name)
            self.assertEqual(single.returncode, 0, single.stderr)
            self.assertEqual([s for s in single.stdout.splitlines() if 'fsprofile-loader' in s],
                             [unit + '.o:' + self.layout_flags(unit)])
        for bad in ('', ' ', 'unknown', 'mutex ', 'mutex mutex', 'mutex\nx', 'kernel/locking/mutex.o'):
            self.assertNotEqual(probe('1', '1', '0', lse=bad).returncode, 0)
        self.assertNotEqual(probe('1', '0', '0', lse='mutex').returncode, 0)
        for fair, switch in [('0', '1'), ('1', ''), ('1', '2')]:
            self.assertNotEqual(probe('1', fair, '0', dput=switch).returncode, 0)
            self.assertNotEqual(probe('1', fair, '0', migrate=switch).returncode, 0)
        single = probe('1', '1', '0', noinline='free_pcppages_bulk')
        self.assertIn('mm/page_alloc.o:' + self.pcp_flag, single.stdout.splitlines())
        for page, names in [('1', '0'), ('1', 'rcu_read_unlock_special'), ('2', 'free_pcppages_bulk')]:
            self.assertNotEqual(probe('1', '1', '0', noinline=names, page=page).returncode, 0)
        for bad in ('unknown', '', ' ', 'rcu_read_unlock_special:alwaysinline', 'rcu_read_unlock_special\nx',
                    'rcu_read_unlock_special rcu_read_unlock_special'):
            self.assertNotEqual(probe('1', '1', '0', noinline=bad).returncode, 0)
        self.assertNotEqual(probe('1', '0', '0', noinline='rcu_read_unlock_special').returncode, 0)
        for switches in [('1', '0', '0', '0'), ('1', '1', '0', '0'), ('1', '1', '1', '0'),
                         ('0', '0', '0', '1', '1'), ('1', '0', '0', '1', '1'), ('1', '1', '0', '1', '2'),
                         ('2', '0', '0'), ('0', '1', '0'), ('1', '2', '0'), ('1', '0', '1'), ('1', '1', '2')]:
            self.assertNotEqual(probe(*switches).returncode, 0)

    def test_mlgo_requires_exact_producers_on_top_of_binder(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--f2fs-namei-mlgo')
        opt = '-mllvm -regalloc-enable-advisor=release'
        with self.assertRaisesRegex(SystemExit, 'requires Binder'):
            self.run_audit('--preflight', flags[1])
        with self.assertRaisesRegex(SystemExit, 'requires SLUB/dcache'):
            self.run_audit('--preflight', flags[0], flags[2])
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], flags[3])
        for record, unit in self.baseline_units.items():
            self.save(record, self.producer(unit, opt))
        self.run_audit('--preflight', *flags[:2])
        with self.assertRaisesRegex(SystemExit, 'fair.o.cmd: missing'):
            self.run_audit('--preflight', *flags[:3])
        self.save('kernel/sched/.fair.o.cmd', self.producer('kernel/sched/fair', opt))
        with self.assertRaisesRegex(SystemExit, 'fair.o.cmd: .*misplaced MLGO'):
            self.run_audit('--preflight', *flags[:2])
        self.run_audit('--preflight', *flags[:3])
        with self.assertRaisesRegex(SystemExit, 'namei.o.cmd: missing'):
            self.run_audit('--preflight', *flags)
        self.save('fs/f2fs/.namei.o.cmd', self.producer('fs/f2fs/namei', opt))
        with self.assertRaisesRegex(SystemExit, 'namei.o.cmd: .*misplaced MLGO'):
            self.run_audit('--preflight', *flags[:3])
        self.run_audit('--preflight', *flags)
        with self.assertRaisesRegex(SystemExit, 'misplaced MLGO'):
            self.run_audit('--preflight', flags[0])
        for record, unit in self.mlgo_units.items():
            cmd = self.producer(unit, opt)
            for bad, error in [('', 'missing required'), (cmd + '; ' + cmd, 'duplicate C compiler'),
                               (cmd.replace(opt, ''), 'MLGO advisor'), (cmd.replace(opt, opt + ' ' + opt), 'MLGO advisor'),
                               (cmd.replace('release', 'default'), 'MLGO advisor'),
                               (cmd.replace('-O2', '-O3'), 'C producer'), ('echo ' + cmd, 'C producer'),
                               (cmd.replace('-mgeneral-regs-only', ''), 'C producer'),
                               (cmd.replace(unit + '.o', 'other.o'), 'C producer'),
                               (cmd.replace(unit + '.c', 'other.c'), 'C producer')]:
                self.save(record, bad)
                for scope in [('--preflight',), ()]:
                    with self.subTest(cmd=bad, scope=scope), self.assertRaisesRegex(SystemExit, error):
                        self.run_audit(*scope, *flags)
            self.save(record, cmd)
        for bad in [self.rust + ' -Cllvm-args=--regalloc-enable-advisor=release src.rs',
                    self.clang + ' -mllvm=-regalloc-enable-advisor=release src.bc',
                    'clang -mllvm -enable-ml-inliner=release runner.c -o runner']:
            self.save('other/.leak.o.cmd', bad)
            with self.assertRaisesRegex(SystemExit, 'misplaced MLGO'):
                self.run_audit(*flags)

    def test_syscall_profile_is_complete_and_scoped_to_one_c_producer(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--syscall-ir-profile')
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], flags[-1])
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
        cmd = self.producer(self.syscall, self.syscall_flags)
        self.run_audit('--preflight', *flags[:-1])
        self.save(self.syscall_cmd, cmd)
        self.run_audit('--preflight', *flags)
        with self.assertRaisesRegex(SystemExit, 'syscall IR profile'):
            self.run_audit('--preflight', *flags[:-1])
        for bad, error in [('', 'missing required'), (cmd + '; ' + cmd, 'duplicate C compiler'),
                           (cmd.replace('syscall.c', 'other.c'), 'C producer'),
                           (cmd.replace('syscall.o', 'other.o'), 'C producer'),
                           (cmd.replace('-O2', '-O3'), 'C producer'),
                           (cmd.replace('-O2', '-O2 -fno-profile-sample-use'), 'C producer'),
                           (cmd.replace('-fno-split-machine-functions', ''), 'syscall IR profile'),
                           (cmd.replace('-c -o', '-fsplit-machine-functions -c -o'), 'syscall IR profile'),
                           (cmd.replace('-mllvm -salvage-stale-profile=true', ''), 'syscall IR profile'),
                           (cmd.replace('ra-fsprofile-loader=true', 'ra-fsprofile-loader=false'), 'syscall IR profile'),
                           (cmd.replace('-mllvm -disable-layout-fsprofile-loader=true', ''), 'syscall IR profile'),
                           (cmd.replace('-O2', '-O2 -mllvm=--salvage-stale-profile=true'), 'syscall IR profile')]:
            self.save(self.syscall_cmd, bad)
            for scope in [('--preflight',), ()]:
                with self.subTest(cmd=bad, scope=scope), self.assertRaisesRegex(SystemExit, error):
                    self.run_audit(*scope, *flags)
        self.save(self.syscall_cmd, cmd)
        for bad in [self.rust + ' -Cllvm-args=--disable-ra-fsprofile-loader=true src.rs',
                    self.clang + ' -mllvm=-disable-layout-fsprofile-loader=true src.bc',
                    'clang -mllvm -salvage-stale-profile=true runner.c -o runner',
                    'clang -fno-split-machine-functions other.c -o other.o']:
            self.save('other/.leak.o.cmd', bad)
            with self.assertRaisesRegex(SystemExit, 'misplaced IR profile'):
                self.run_audit(*flags)

    def test_noinline_needs_one_direct_call_and_only_on_rcu_producer(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--noinline=rcu_read_unlock_special')
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], flags[-1])
        for bad in (flags[-1], '--noinline=unknown'):
            with self.assertRaisesRegex(SystemExit, 'unknown or duplicate'):
                self.run_audit('--preflight', *flags, bad)
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
        for bad in ('', self.rcu_flag + ' ' + self.rcu_flag, self.rcu_flag.replace('special', 'other'),
                    self.rcu_flag.replace('noinline', 'alwaysinline'), '-mllvm -force-attribute=noinline',
                    self.rcu_flag + ' -mllvm -force-remove-attribute=rcu_read_unlock_special:noinline'):
            self.save(self.rcu_cmd, self.producer(self.rcu, bad))
            for scope in [('--preflight',), ()]:
                with self.subTest(bad=bad, scope=scope), self.assertRaisesRegex(SystemExit, 'function attribute'):
                    self.run_audit(*scope, *flags)
        self.save(self.rcu_cmd, self.producer(self.rcu, self.rcu_flag))
        with self.assertRaisesRegex(SystemExit, 'function attribute'):
            self.run_audit('--preflight', *flags[:-1])
        self.save(audit.BINDER_CMD, '; '.join(self.binder_stages()))
        label = '0000000000000004 <__rcu_read_unlock>:\n'
        call = '  000000000000002c: R_AARCH64_CALL26 .text.hot.rcu_read_unlock_special\n'
        with mock.patch.object(audit, 'audit_binder'), \
                mock.patch.object(audit.subprocess, 'check_output', return_value=label + call) as dump:
            self.run_audit('--preflight', *flags)
            self.run_audit(*flags)
            self.assertEqual(dump.call_count, 2)
            self.assertEqual(dump.call_args.args[0][-2:], ['--disassemble-symbols=__rcu_read_unlock',
                                                          self.root / 'kernel/rcu/tree.o'])
            for text in (label, label + call * 2, label + call.rstrip() + '.cold',
                         label.replace('unlock', 'lock') + call, label + call.replace('CALL26', 'JUMP26')):
                dump.return_value = text
                with self.assertRaisesRegex(SystemExit, 'expected one direct call'):
                    self.run_audit('--preflight', *flags)
        for bad in [self.rust + ' -Cllvm-args=--force-attribute=x:noinline src.rs',
                    self.clang + ' -mllvm=-force-attribute=rcu_read_unlock_special:noinline src.bc',
                    'clang -mllvm -forceattrs-csv-path=attrs.csv runner.c -o runner',
                    self.producer('fs/tree', self.rcu_flag)]:
            self.save('fs/.tree.o.cmd', bad)
            with self.assertRaisesRegex(SystemExit, 'misplaced function attribute'):
                self.run_audit(*flags)

    def test_compact_dput_is_local_preserves_advisor_and_checks_frame(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--dput-compact')
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], flags[-1])
        advisor = '-mllvm -regalloc-enable-advisor=release'
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, advisor))
        self.save(audit.BINDER_CMD, '; '.join(self.binder_stages()))
        self.run_audit('--preflight', *flags[:-1])
        good = self.producer('fs/dcache', advisor + ' ' + self.compact)
        self.save(audit.DCACHE_CMD, good)
        with self.assertRaisesRegex(SystemExit, 'function attribute'):
            self.run_audit('--preflight', *flags[:-1])
        asm = ('0000000000000004 <dput>:\n    8: a9bd7bfd  stp x29, x30, [sp, #-48]!\n'
               '  28: R_AARCH64_CALL26 lockref_put_return\n  120: R_AARCH64_CALL26 lockref_mark_dead\n')
        with mock.patch.object(audit, 'audit_binder'), \
                mock.patch.object(audit.subprocess, 'check_output', return_value=asm) as dump:
            self.run_audit('--preflight', *flags)
            self.run_audit(*flags)
            self.assertEqual(dump.call_count, 2)
            self.assertEqual(dump.call_args.args[0][-1], self.root / 'fs/dcache.o')
            for bad in [asm.replace('48', '96'), asm.replace('dput', 'other'), asm + asm,
                        asm.replace('lockref_mark_dead', '__dentry_kill'), asm + ' T __preempt_count_dec_and_test\n']:
                dump.return_value = bad
                with self.subTest(dump=bad), self.assertRaisesRegex(SystemExit, 'expected compact dput'):
                    self.run_audit('--preflight', *flags)
        for bad, reason in [(good.replace(advisor, ''), 'MLGO advisor'),
                            (good.replace('minsize', 'optsize'), 'function attribute'),
                            (good.replace('dput:', 'dget:'), 'function attribute'),
                            (good.replace('alwaysinline', 'noinline'), 'function attribute'),
                            (good.replace('-mno-global-merge', ''), 'global merge'),
                            (good.replace('-c -o', '-mglobal-merge -c -o'), 'global merge'),
                            (good.replace('-c -o', '-mllvm -enable-global-merge=true -c -o'), 'global merge')]:
            self.save(audit.DCACHE_CMD, bad)
            for scope in (('--preflight',), ()):
                with self.subTest(command=bad), self.assertRaisesRegex(SystemExit, reason):
                    self.run_audit(*scope, *flags)
        self.save(audit.DCACHE_CMD, good)
        self.save('mm/.slub.o.cmd', self.producer('mm/slub', advisor + ' -mno-global-merge'))
        with self.assertRaisesRegex(SystemExit, 'misplaced global merge'):
            self.run_audit('--preflight', *flags)

    def test_migrate_compact_targets_only_the_scheduler_exit(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--migrate-compact')
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], flags[-1])
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
        self.save(audit.BINDER_CMD, '; '.join(self.binder_stages()))
        good = self.producer('kernel/sched/core', self.migrate_flag)
        self.save(audit.SCHED_CMD, good)
        with self.assertRaisesRegex(SystemExit, 'function attribute'):
            self.run_audit('--preflight', *flags[:-1])
        asm = ('0000000000000004 <migrate_enable>:\n    8: d10103ff  sub sp, sp, #64\n'
               '  c8: R_AARCH64_CALL26 __set_cpus_allowed_ptr\n  d4: R_AARCH64_CALL26 preempt_schedule\n')
        with mock.patch.object(audit, 'audit_binder'), \
                mock.patch.object(audit.subprocess, 'check_output', return_value=asm) as dump:
            self.run_audit('--preflight', *flags)
            self.run_audit(*flags)
            self.assertEqual(dump.call_count, 2)
            self.assertEqual(dump.call_args.args[0][-2:], ['--disassemble-symbols=migrate_enable',
                                                          self.root / 'kernel/sched/core.o'])
            for bad in (asm.replace('#64', '#96'), asm.replace('ptr', 'ptr_locked'),
                        asm.replace('CALL26', 'JUMP26'), asm.replace('preempt_schedule', '__set_cpus_allowed_ptr')):
                dump.return_value = bad
                with self.assertRaisesRegex(SystemExit, 'expected compact migrate_enable'):
                    self.run_audit('--preflight', *flags)
        for opt in ['', self.migrate_flag + ' ' + self.migrate_flag, self.migrate_flag.replace('enable', 'disable'),
                    self.migrate_flag.replace('optsize', 'minsize'), '-mllvm -force-attribute=__set_cpus_allowed_ptr:noinline']:
            self.save(audit.SCHED_CMD, self.producer('kernel/sched/core', opt))
            for scope in (('--preflight',), ()):
                with self.subTest(opt=opt), self.assertRaisesRegex(SystemExit, 'function attribute'):
                    self.run_audit(*scope, *flags)
        self.save(audit.SCHED_CMD, good)
        self.save('fs/.core.o.cmd', self.producer('fs/core', self.migrate_flag))
        with self.assertRaisesRegex(SystemExit, 'misplaced function attribute'):
            self.run_audit(*flags)

    def test_lse_layout_keeps_split_and_fallback(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--lse-layout=mutex')
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], flags[-1])
        for invalid in (flags[-1], '--lse-layout=unknown'):
            with self.assertRaisesRegex(SystemExit, 'unknown or duplicate'):
                self.run_audit('--preflight', *flags, invalid)
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
        self.save(audit.BINDER_CMD, '; '.join(self.binder_stages()))
        cmd = 'kernel/locking/.mutex.o.cmd'
        good = self.producer(self.lock_units[cmd], self.lse_flags)
        self.save(cmd, good)
        with self.assertRaisesRegex(SystemExit, 'LSE layout flags'):
            self.run_audit('--preflight', *flags[:-1])
        asm = ('0004 <mutex_lock>:\n  8: 1400000d b 0x3c\n  c: c8e97c28 casa x9, x8, [x1]\n'
               '  20: d65f0bff retaa\n  3c: c85ffc29 ldaxr x9, [x1]\n  44: c80b7c28 stxr w11, x8, [x1]\n'
               '00e8 <mutex_unlock>:\n  fc: 1400001d b 0x170\n 108: c8a8fc09 casl x8, x9, [x0]\n'
               ' 120: d65f0bff retaa\n 170: aa1f03ea mov x10, xzr\n'
               ' 178: c85f7c08 ldxr x8, [x0]\n 184: c80afc09 stlxr w10, x9, [x0]\n')
        with mock.patch.object(audit, 'audit_binder'), \
                mock.patch.object(audit.subprocess, 'check_output', return_value=asm) as dump:
            self.run_audit('--preflight', *flags)
            self.run_audit(*flags)
            self.assertEqual(dump.call_count, 2)
            self.assertEqual(dump.call_args.args[0][-1], self.root / 'kernel/locking/mutex.o')
            for bad in (asm + asm, asm.replace('casa', 'cas'), asm.replace('stlxr', 'stxr'),
                        asm.replace('b 0x170', 'b 0x184'), asm.replace('b 0x3c', 'b 0xc'),
                        asm.replace('170: aa1f03ea mov x10, xzr', '170: 14000005 b 0x184'),
                        asm.replace('c: c8e97c28', 'c: 14000003 b 0x18\n  18: c8e97c28')):
                dump.return_value = bad
                with self.assertRaisesRegex(SystemExit, 'LSE'):
                    self.run_audit('--preflight', *flags)
        for opt in ('', self.syscall_flags, self.lse_flags + ' ' + self.lse_flags,
                    self.lse_flags.replace('true', 'false'), self.lse_flags.split(' -mllvm')[0],
                    self.lse_flags + ' -fno-split-machine-functions', self.lse_flags + ' -mllvm -salvage-stale-profile=true'):
            self.save(cmd, self.producer(self.lock_units[cmd], opt))
            for scope in (('--preflight',), ()):
                with self.subTest(opt=opt), self.assertRaisesRegex(SystemExit, 'LSE layout flags'):
                    self.run_audit(*scope, *flags)
        self.save(cmd, good)
        self.save('fs/.mutex.o.cmd', self.producer('fs/mutex', self.lse_flags))
        with self.assertRaisesRegex(SystemExit, 'misplaced IR profile'):
            self.run_audit(*flags)

    def test_lse_layout_switches_are_independent_of_mlgo(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo')
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
        for record, unit in self.lock_units.items():
            name = Path(unit).name
            option = '--lse-layout=' + name
            cmd = self.producer(unit, self.layout_flags(unit))
            self.save(record, cmd)
            with mock.patch.object(audit, 'audit_lse_layout') as check:
                self.run_audit('--preflight', *flags, option)
                check.assert_called_once_with(self.root, 'toolchain', name)
            self.save(record, cmd.replace('-c -o', '-mllvm -regalloc-enable-advisor=release -c -o'))
            with self.assertRaisesRegex(SystemExit, 'misplaced MLGO'):
                self.run_audit('--preflight', *flags, option)
            self.save(record, self.producer(unit))
            with self.assertRaisesRegex(SystemExit, 'invalid LSE layout flags'):
                self.run_audit('--preflight', *flags, option)

    def test_lockref_keeps_success_in_line_with_relaxed_atomics(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--lse-layout=lockref')
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
        for invalid in (self.lse_flags, self.syscall_flags, self.layout_flags('lib/lockref') + ' -fsplit-machine-functions'):
            self.save('lib/.lockref.o.cmd', self.producer('lib/lockref', invalid))
            with self.assertRaisesRegex(SystemExit, 'LSE layout flags'):
                self.run_audit('--preflight', *flags)
        self.save('lib/.lockref.o.cmd', self.producer('lib/lockref', self.layout_flags('lib/lockref')))
        asm = ''.join(f'0004 <lockref_{name}>:\n  8: 1400000d b 0x3c\n  c: c8ab7c0c cas x11, x12, [x0]\n'
                      f'  20: {ret}\n  3c: c85f7c0b ldxr x11, [x0]\n  48: c80d7c0c stxr w13, x12, [x0]\n'
                      for name, ret in [('get', 'd65f0bff retaa'), ('get_not_zero', 'd65f0bff retaa'),
                                        ('get_not_dead', 'd65f0bff retaa'), ('put_return', 'd65f03c0 ret')])
        with mock.patch.object(audit.subprocess, 'check_output', return_value=asm) as dump:
            self.run_audit('--preflight', *flags)
            self.assertEqual(dump.call_args.args[0][-1], self.root / 'lib/lockref.o')
            for bad in (asm.replace(' cas ', ' casa ', 1), asm.replace('stxr', 'stlxr'), asm.replace('ret\n', 'nop\n')):
                dump.return_value = bad
                with self.assertRaisesRegex(SystemExit, 'LL/SC'):
                    self.run_audit('--preflight', *flags)

    def test_page_allocator_mlgo_needs_separate_pcp_drain(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo')
        advisor = '-mllvm -regalloc-enable-advisor=release'
        pcp = '--noinline=free_pcppages_bulk'
        with self.assertRaisesRegex(SystemExit, 'requires separate PCP'):
            self.run_audit('--preflight', *flags, '--page-alloc-mlgo', '--noinline=rcu_read_unlock_special')
        for record, unit in self.mlgo_units.items():
            if unit != 'fs/f2fs/namei':
                self.save(record, self.producer(unit, advisor))
        self.save(audit.BINDER_CMD, '; '.join(self.binder_stages()))
        self.save(self.page_cmd, self.producer(self.page, self.pcp_flag))
        text = ('0000000000000004 <free_unref_folios>:\n'
                '  0000000000000244: R_AARCH64_CALL26 .text.hot.free_pcppages_bulk\n')
        both = (*flags, '--page-alloc-mlgo', pcp)
        with mock.patch.object(audit, 'audit_binder'), \
                mock.patch.object(audit.subprocess, 'check_output', return_value=text) as dump:
            self.run_audit('--preflight', *flags, pcp)
            with self.assertRaisesRegex(SystemExit, 'MLGO advisor'):
                self.run_audit(*both)
            good = self.producer(self.page, advisor + ' ' + self.pcp_flag)
            self.save(self.page_cmd, good)
            self.run_audit(*both)
            self.assertEqual(dump.call_args.args[0][-2:], ['--disassemble-symbols=free_unref_folios',
                                                          self.root / 'mm/page_alloc.o'])
            with self.assertRaisesRegex(SystemExit, 'MLGO advisor'):
                self.run_audit('--preflight', *flags, pcp)
            dump.return_value = text.replace('free_unref_folios', 'free_unref_page')
            with self.assertRaisesRegex(SystemExit, 'expected one direct call'):
                self.run_audit('--preflight', *both)
        for bad, error in [(good.replace(self.pcp_flag, ''), 'function attribute'),
                           (good.replace(self.pcp_flag, self.rcu_flag), 'function attribute'),
                           (good.replace('free_pcppages_bulk', 'rmqueue_bulk'), 'function attribute'),
                           (good.replace('-fsplit-machine-functions', ''), 'slow path flags'),
                           (good.replace(advisor, advisor + ' ' + advisor), 'MLGO advisor'),
                           (good.replace('-O2', '-O2 -fno-inline'), 'C producer')]:
            self.save(self.page_cmd, bad)
            for scope in (('--preflight',), ()):
                with self.subTest(command=bad), self.assertRaisesRegex(SystemExit, error):
                    self.run_audit(*scope, *both)

    def test_binder_final_uses_current_rustc_ir_remarks_and_profile(self):
        producer, consumer = self.binder_stages()
        self.save(audit.BINDER_CMD, producer + '; ' + consumer)
        mapping = binder.read_map()
        ir = ''.join(f'define void @{t}() !prof !7 {{\n}}\n' for t in mapping.values())
        ir += '!7 = !{!"function_entry_count", i64 1}\n'
        profile = ''.join(f'{s}:42:0\n' for s in mapping)
        remarks = ''.join(f'--- !Analysis\nPass: sample-profile-impl\nName: AppliedSamples\nFunction: {t}\n'
                          "Args:\n  - NumSamples: '12'\n...\n" for t in mapping.values())
        directory = self.root / 'binder-remarks'
        (directory / 'rust_binder.codegen.opt.yaml').touch()
        with mock.patch.object(audit.subprocess, 'check_output', side_effect=[ir, ir, profile]) as run:
            with self.assertRaisesRegex(SystemExit, 'missing positive AppliedSamples'):
                self.run_audit('--binder-remap')
            (directory / 'rust_binder.opt.opt.yaml').write_text(remarks)
            self.run_audit('--binder-remap')
            for record, unit in self.mlgo_units.items():
                self.save(record, self.producer(unit, '-mllvm -regalloc-enable-advisor=release'))
            run.side_effect = [ir, profile]
            self.save(self.syscall_cmd, self.producer(self.syscall, self.syscall_flags))
            self.run_audit('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--f2fs-namei-mlgo',
                           '--syscall-ir-profile')
        self.assertEqual(run.call_args_list[1].args[0][1], self.root / (audit.BINDER_UNIT + '.bc'))
        output = (self.root / 'binder-autofdo.current.tsv').read_text()
        self.assertEqual(len(binder.tsv_rows(mapping, output, [remarks])), 9)
