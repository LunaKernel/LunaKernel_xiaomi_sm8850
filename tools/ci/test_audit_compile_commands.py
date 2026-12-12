"""Exercise the real preflight/final saved-command audit, without building bitcode."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit_compile_commands as audit


class EarlyAlignmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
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
        self.hot = ' -mllvm -regalloc-enable-advisor=release -falign-loops=16 -mllvm -max-bytes-for-alignment=8'
        self.save('kernel/sched/.fair.o.cmd', self.clang + self.hot + ' -fprofile-sample-use=prof src.c')
        for name in ('mm/.filemap.o.cmd', 'fs/f2fs/.node.o.cmd', 'rust/helpers/.helpers.bc.cmd'):
            self.save(name, self.clang + ' -fprofile-sample-use=prof src.c')
        self.save('rust/.kernel.o.cmd', rust + ' src.rs; ' + self.clang + ' src.bc')
        self.save('rust/.core.o.cmd', rust + ' -Zthreads=8 src.rs')
        self.remap = ' -Cllvm-args=-sample-profile-remapping-file=' + audit.BINDER_MAP.as_posix()
        self.binder = rust + self.remap + ' src.rs; ' + self.clang + ' src.bc'
        self.save(audit.BINDER_CMD, self.binder)
        self.argv = ['audit', str(self.root), 'prof', 'arch', 'tune', '-neon', str(self.root / 'report.tsv'),
                     'toolchain', layout, '8', autofdo, 'kernel/sched/fair.o']

    def save(self, name, cmd):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('savedcmd_obj := ' + cmd + '\n')

    def run_audit(self, *flags):
        with mock.patch.object(sys, 'argv', [*self.argv, *flags]), mock.patch.object(audit, 'audit_bitcode'), \
                mock.patch.object(audit, 'audit_binder'), contextlib.redirect_stdout(io.StringIO()):
            audit.main()

    def test_hot_c_flags_are_exact_and_object_scoped(self):
        self.run_audit('--preflight')
        for flags in ('', self.hot.replace('release', 'default'), self.hot + ' -fno-align-loops',
                      self.hot.replace('alignment=8', 'alignment=16')):
            self.save('kernel/sched/.fair.o.cmd', self.clang + flags + ' -fprofile-sample-use=prof src.c')
            with self.assertRaisesRegex(SystemExit, 'fair.o.cmd: missing or misplaced SM8850'):
                self.run_audit('--preflight')
        self.save('mm/.filemap.o.cmd', self.clang + self.hot + ' -fprofile-sample-use=prof src.c')
        with self.assertRaisesRegex(SystemExit, 'filemap.o.cmd: missing or misplaced SM8850'):
            self.run_audit('--preflight')

    def test_binder_remap_is_producer_only(self):
        self.save(self.record, self.clang + f' -mstrict-align -o {self.unit}.o {self.unit}.c')
        self.run_audit()
        for cmd in (self.binder.replace(self.remap, ''), self.binder + self.remap.replace('-Cllvm-args', '-mllvm'),
                    self.binder + ' -fprofile-sample-use=prof'):
            self.save(audit.BINDER_CMD, cmd)
            with self.assertRaisesRegex(SystemExit, 'Binder sample remapping|duplicate AutoFDO'):
                self.run_audit()

    def test_binder_requires_both_remark_and_weight(self):
        symbol = audit.BINDER_MAP.read_text().split()[2].lstrip('0123456789')
        remarks = self.root / 'binder-remarks'
        remarks.mkdir()
        record = f'--- !Analysis\nPass: sample-profile-impl\nName: AppliedSamples\nFunction: {symbol}\n'
        ir = f'define void @{symbol}() !prof !1 {{\n!1 = !{{!"function_entry_count", i64 79}}'
        for text, code in [('', ir), (record, ir.replace('i64 79', 'i64 -1')), (record, ir)]:
            (remarks / 'test.opt.yaml').write_text(text)
            with mock.patch.object(audit.subprocess, 'check_output', return_value=code):
                if text and code == ir:
                    audit.audit_binder(self.root, 'toolchain', self.root)
                else:
                    with self.assertRaisesRegex(SystemExit, 'Thread::write'):
                        audit.audit_binder(self.root, 'toolchain', self.root)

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
