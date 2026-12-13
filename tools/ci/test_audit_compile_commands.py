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
                  'kernel/futex/.syscalls.o.cmd': 'kernel/futex/syscalls'}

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
        self.argv = ['audit', str(self.root), self.profile, 'arch', 'tune', '-neon', str(self.root / 'report.tsv'),
                     'toolchain', layout, '8', autofdo]

    def producer(self, unit, extra=''):
        return (self.clang.replace(' -c ', ' ') + ' -O2 -fprofile-sample-use=prof ' + extra
                + f' -c -o {unit}.o /common/{unit}.c')

    def save(self, name, cmd):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        target = self.mlgo_units[name] + '.o' if name in self.mlgo_units else 'obj'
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

    def configure(self, switch, digest=binder.MAP_SHA256):
        source = (binder.MAP.parent / 'build.sh').read_text()
        script = source[:source.index('\nverify_autofdo_compile_commands() {')] + '''
        HOST_WORKSPACE_DIR=$1 AUDIT_DIR=$2 RUST_BINDER_REMAP=$3 RUST_BINDER_REMAP_SHA256=$4
        MAKE_ARGS=(CLANG_AUTOFDO_PROFILE=prof)
        configure_binder_remap
        printf '%s\\n' "${MAKE_ARGS[@]}" "${BINDER_AUDIT_ARGS[@]}"
        '''
        return subprocess.run(['bash', '-c', script, 'fixture', str(binder.MAP.parents[1]), str(self.root),
                               switch, digest], capture_output=True, text=True, timeout=10)

    def binder_stages(self):
        self.save(self.record, self.clang + f' -mstrict-align -o {self.unit}.o {self.unit}.c')
        result = self.configure('1')
        self.assertEqual(result.returncode, 0, result.stderr)
        profile, flags, option = result.stdout.splitlines()
        self.assertEqual((profile, option), ('CLANG_AUTOFDO_PROFILE=prof', '--binder-remap'))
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

    def test_mlgo_make_scope_and_rollback(self):
        source = (binder.MAP.parent / 'build.sh').read_text()
        script = source[:source.index('\nverify_autofdo_compile_commands() {')] + '''
        MAKE_ARGS=() SM8850_SLUB_DCACHE_MLGO=$1 SM8850_FAIR_MLGO=$2 SM8850_FUTEX_SYSCALLS_MLGO=$3 RUST_BINDER_REMAP=$4
        configure_mlgo
        echo "audit:${MLGO_AUDIT_ARGS[*]}"
        make -s --no-print-directory "${MAKE_ARGS[@]}" recurse
        '''
        (self.root / 'Makefile').write_text('recurse:\n\t+$(MAKE) mm/slub.o fs/dcache.o kernel/sched/fair.o '
                                            'kernel/futex/syscalls.o kernel/futex/waitwake.o fs/syscalls.o '
                                            'kernel/locking/rwsem.o kernel/sched/core.o fs/fair.o fs/slub.o rust/kernel.o\n'
                                            '%.o:\n\t@echo "$@:$(CFLAGS_KERNEL)"\n')

        def probe(base, fair, futex, binder_switch='1'):
            return subprocess.run(['bash', '-c', script, 'probe', base, fair, futex, binder_switch], cwd=self.root,
                                  capture_output=True, text=True, timeout=10)

        flags = '-mllvm -regalloc-enable-advisor=release'
        accepted = '--slub-dcache-mlgo --fair-mlgo'
        for base, fair, futex, arg in [('0', '0', '0', ''), ('1', '0', '0', '--slub-dcache-mlgo'),
                                       ('1', '1', '0', accepted), ('1', '1', '1', accepted + ' --futex-syscalls-mlgo')]:
            result = probe(base, fair, futex)
            self.assertEqual(result.returncode, 0, result.stderr)
            opt = flags if base == '1' else ''
            self.assertEqual(result.stdout.splitlines(), ['audit:' + arg, 'mm/slub.o:' + opt,
                             'fs/dcache.o:' + opt, 'kernel/sched/fair.o:' + (flags if fair == '1' else ''),
                             'kernel/futex/syscalls.o:' + (flags if futex == '1' else ''),
                             'kernel/futex/waitwake.o:', 'fs/syscalls.o:', 'kernel/locking/rwsem.o:',
                             'kernel/sched/core.o:', 'fs/fair.o:', 'fs/slub.o:', 'rust/kernel.o:'])
        for switches in [('1', '0', '0', '0'), ('1', '1', '0', '0'), ('1', '1', '1', '0'),
                         ('2', '0', '0'), ('0', '1', '0'), ('1', '2', '0'), ('1', '0', '1'), ('1', '1', '2')]:
            self.assertNotEqual(probe(*switches).returncode, 0)

    def test_mlgo_requires_exact_producers_on_top_of_binder(self):
        flags = ('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo')
        opt = '-mllvm -regalloc-enable-advisor=release'
        with self.assertRaisesRegex(SystemExit, 'requires Binder'):
            self.run_audit('--preflight', flags[1])
        with self.assertRaisesRegex(SystemExit, 'requires SLUB/dcache'):
            self.run_audit('--preflight', flags[0], flags[2])
        for record, unit in self.baseline_units.items():
            self.save(record, self.producer(unit, opt))
        self.run_audit('--preflight', *flags[:2])
        with self.assertRaisesRegex(SystemExit, 'fair.o.cmd: missing'):
            self.run_audit('--preflight', *flags)
        self.save('kernel/sched/.fair.o.cmd', self.producer('kernel/sched/fair', opt))
        with self.assertRaisesRegex(SystemExit, 'fair.o.cmd: .*misplaced MLGO'):
            self.run_audit('--preflight', *flags[:2])
        self.run_audit('--preflight', *flags)
        with self.assertRaisesRegex(SystemExit, 'requires fair'):
            self.run_audit('--preflight', *flags[:2], '--futex-syscalls-mlgo')
        flags += ('--futex-syscalls-mlgo',)
        with self.assertRaisesRegex(SystemExit, 'syscalls.o.cmd: missing'):
            self.run_audit('--preflight', *flags)
        self.save('kernel/futex/.syscalls.o.cmd', self.producer('kernel/futex/syscalls', opt))
        with self.assertRaisesRegex(SystemExit, 'syscalls.o.cmd: .*misplaced MLGO'):
            self.run_audit('--preflight', *flags[:3])
        self.run_audit('--preflight', *flags)
        with self.assertRaisesRegex(SystemExit, 'misplaced MLGO'):
            self.run_audit('--preflight', flags[0])
        for record, unit in self.mlgo_units.items():
            cmd = self.producer(unit, opt)
            for bad, error in [('', 'missing required'), (cmd + '; ' + cmd, 'duplicate MLGO'),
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
            self.run_audit('--binder-remap', '--slub-dcache-mlgo', '--fair-mlgo', '--futex-syscalls-mlgo')
        self.assertEqual(run.call_args_list[1].args[0][1], self.root / (audit.BINDER_UNIT + '.bc'))
        output = (self.root / 'binder-autofdo.current.tsv').read_text()
        self.assertEqual(len(binder.tsv_rows(mapping, output, [remarks])), 9)
