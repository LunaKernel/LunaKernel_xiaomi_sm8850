#!/usr/bin/env python3
"""执行最终 ELF 符号门禁；不运行 Kbuild，不使用已有 vmlinux 或历史审计。"""
from pathlib import Path
import subprocess
import tempfile
import unittest


SOURCE = (Path(__file__).resolve().parents[2] / 'patches/build.sh').read_text()
DEFINITIONS = SOURCE[:SOURCE.index('\nSCRIPT_SOURCE=')]
FINAL_GATES = SOURCE[SOURCE.index('\nverify_final_vmlinux_symbols\n'):SOURCE.index('\nEMBEDDED_CONFIG_FILE=')]
OBJECTS = ('drivers/kernelsu/policy/app_profile.o', 'drivers/kernelsu/selinux/selinux.o')
KSU = ('0001 T kernelsu_init\n0002 t disable_seccomp\n0003 T ksu_seccomp_allow_cache\n'
       '0004 t ksu_seccomp_clear_cache\n0005 T seccomp_filter_release\n')
BBG = '0006 t bbg_init\n0007 T bbg_mark_untrusted_cred\n'
BBR = '0008 t bbr_register\n'
USB = '000a t dwc3_msm_host_quirk_init\n'
LOAD = 'Program Headers:\n  LOAD 0x000000 0x0000400000 0x0000400000\n'


class FinalSymbolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(PATH='/usr/bin:/bin', BUILD_DIR='.', CI_TOOLCHAIN_DIR='.', HOST_WORKSPACE_DIR='.',
                        AUDIT_DIR='audit', KSU_DIR='.', KSU_VERSION_CODE='42', BBG_COMMIT='abcdef1234',
                        ENABLE_KERNELSU='1', ENABLE_BBG='1', ENABLE_STAGE5_NETWORK='1')
        self.write('vmlinux', KSU + BBG + BBR + USB + '0009 t .Llocal$4\n')
        for obj in OBJECTS:
            self.write(obj, '         U bbg_mark_untrusted_cred\n')
        for name in ('drivers/kernelsu/built-in.a', 'drivers/kernelsu/preinit/runner.elf', 'kernel/seccomp.o',
                     'drivers/kernelsu/infra/seccomp_cache.o', 'security/baseband-guard/built-in.a'):
            self.write(name, 'fixture')
        self.write('drivers/kernelsu/core/.init.o.cmd', 'cc -DKSU_VERSION=42\n')
        self.write('System.map', '00 T ksu_preinit_runner_start\n01 T ksu_preinit_runner_end\n')
        self.write('Module.symvers', '0x12345678\tpublic\tvmlinux\tEXPORT_SYMBOL_GPL\t\n')
        self.write('arch/arm64/boot/Image', 'fixture abcdef12\n')
        self.write('tools/ksu_manager.py', 'print("fixture.apk")\n')
        self.write('bin/llvm-nm', '#!/bin/sh\nprintf "%s\\n" "$1" >> calls\ncat "$1" || exit 1\n'
                   '[ "$1" != "${FAIL_NM:-}" ]\n').chmod(0o755)
        self.write('bin/llvm-readelf', '#!/bin/sh\ncat "header$1" || exit 1\n'
                   '[ "$1" != "${FAIL_READELF:-}" ]\n').chmod(0o755)
        self.write('header-h', '  Type: EXEC\n  Machine: AArch64\n')
        self.write('header-l', LOAD)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def check(self, message=None, **env):
        result = subprocess.run(['bash'], input=DEFINITIONS + FINAL_GATES, env={**self.env, **env},
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        if message is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(message, result.stderr)
        return result

    def test_combined_gates_read_vmlinux_once_and_both_objects_separately(self):
        before = set(self.root.rglob('*'))
        self.check()
        calls = self.root / 'calls'
        self.assertEqual(calls.read_text().splitlines(), ['./vmlinux', *('./' + obj for obj in OBJECTS)])
        self.assertEqual(set(self.root.rglob('*')) - before, {calls})

    def test_config_selects_required_and_forbidden_symbols(self):
        self.write('vmlinux', USB + BBR + '         U SUSFS_Open_Redirect\n')
        self.check(ENABLE_KERNELSU='0', ENABLE_BBG='0')
        self.write('vmlinux', USB + KSU)
        self.check(ENABLE_BBG='0', ENABLE_STAGE5_NETWORK='0')
        self.check('bbr_register', ENABLE_BBG='0')

    def test_usb_host_quirk_is_built_in_without_optional_components(self):
        disabled = dict(ENABLE_KERNELSU='0', ENABLE_BBG='0', ENABLE_STAGE5_NETWORK='0')
        self.write('vmlinux', '0001 T unrelated\n')
        self.check('dwc3_msm_host_quirk_init (t)', **disabled)
        self.write('vmlinux', USB)
        self.check(**disabled)

    def test_fail_closed_on_bad_or_partial_nm(self):
        for text in ('', 'not a symbol table\n'):
            self.write('vmlinux', text)
            self.check('没有有效的 llvm-nm 符号记录')
        self.write('vmlinux', KSU + BBG + BBR + USB + '         U SusFS_Open_Redirect\n')
        result = self.check('无法从 vmlinux 完整提取', FAIL_NM='./vmlinux')
        self.assertNotIn('不得链接', result.stderr)
        self.check('不得链接已关闭的 SUSFS OPEN_REDIRECT')

    def test_preserves_symbol_types_and_provenance(self):
        self.write('vmlinux', KSU.replace(' T kernelsu_init', ' t kernelsu_init') + BBG + BBR + USB)
        self.check('kernelsu_init (T)')
        self.write('vmlinux', KSU + BBG + BBR + USB + '         U bbg_mark_untrusted_cred\n')
        for obj in OBJECTS:
            self.write(obj, '0007 T bbg_mark_untrusted_cred\n')
            self.check('调用缺失: ' + obj)
            self.write(obj, '         U bbg_mark_untrusted_cred\n')
            self.check(obj, FAIL_NM='./' + obj)

    def test_require_successful_readelf_before_classifying_segments(self):
        self.check('无法读取 runner ELF 文件头', FAIL_READELF='-h')
        for text in ('', 'no program headers\n'):
            self.write('header-l', text)
            self.check('缺少有效的 LOAD 程序头')
        for kind in ('INTERP', 'DYNAMIC'):
            self.write('header-l', LOAD + f'  {kind} 0x1234\n')
            result = self.check('无法读取 runner 程序头', FAIL_READELF='-l')
            self.assertNotIn('不得依赖动态加载器', result.stderr)
            self.check('不得依赖动态加载器')

    def test_missing_invalid_and_forbidden_bbg_export(self):
        path = self.root / 'Module.symvers'
        path.unlink()
        self.check('无法读取 Module.symvers')
        for text in ('', 'not a table\n'):
            self.write('Module.symvers', text)
            self.check('缺少有效导出记录')
        self.write('Module.symvers', '0x12345678\tbbg_mark_untrusted_cred\tmodule\tEXPORT_SYMBOL_GPL\t\n')
        self.check('不得成为 KMI 导出')


if __name__ == '__main__':
    unittest.main()
