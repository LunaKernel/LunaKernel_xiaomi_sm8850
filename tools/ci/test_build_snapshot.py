#!/usr/bin/env python3
"""离线执行 build.sh 从 ABI 审计到进入交付目录的实际控制流。"""

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from stock_module_exports import IMAGES, render_manifest

SOURCE = (ROOT / 'patches/build.sh').read_text()
REFERENCE_DEFAULTS = SOURCE[SOURCE.index('\nSTAGE_CONFIG_LINES='):SOURCE.index('\nANDROID17_STOCK_ABI_FILE=')]
DEFINITIONS = SOURCE[:SOURCE.index('\nSCRIPT_SOURCE=')]
BEFORE_PACKAGING = SOURCE[SOURCE.index('\nEMBEDDED_CONFIG_FILE='):
                          SOURCE.index('\nRELEASE_ARTIFACTS=()')]
REQUIRED = 'stock_required'
EXPORTS = {'blk_crypto_profile_destroy': '0x24f979df',
           'blk_crypto_profile_init': '0x8589a8a4', REQUIRED: '0x12345678'}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class BuildSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        images = {name: str(i) * 64 for i, name in enumerate(IMAGES)}
        owners = render_manifest(images, {'stock_only': {('vendor', 'owner.ko')}}).decode()
        self.write('owners.tsv', owners)
        stock = ('# Luna Kernel Xiaomi 17 Android 17 stock-common ABI evidence v5\n'
                 + ''.join(f'# {name}.img sha256: {images[name]}\n' for name in IMAGES[:-1])
                 + f'# stock module exports sha256: {sha(owners)}\n'
                 f'# system_dlkm.img: bytes=1 sha256:{images["system_dlkm"]}\n'
                 '# system_dlkm fingerprint: fixture\n# system_dlkm unique release: fixture\n'
                 '# normalized stock modules.order: entries=1 sha256:fixture; target module matrix is not frozen\n'
                 f'{EXPORTS[REQUIRED]}\t{REQUIRED}\n')
        self.write('stock.tsv', stock)
        self.symvers = ''.join(f'{crc}\t{name}\tvmlinux\tEXPORT_SYMBOL_GPL\t\n' for name, crc in EXPORTS.items())
        self.write('Module.symvers', self.symvers)
        # 旧名单仅有必要符号；r20 两项仅新列入 QCOM 名单，并非新增导出。
        self.write('gki/aarch64/symbols/xiaomi', REQUIRED + '\n')
        self.write('gki/aarch64/symbols/qcom', 'blk_crypto_profile_destroy\nblk_crypto_profile_init\n')
        stg = ''.join('elf_symbol {\n  name: "' + name + '"\n}\n' for name in EXPORTS)
        self.write('stg.fixture', stg)
        self.write('build-tools/bin/stg', '#!/bin/bash\ncp stg.fixture "${@: -1}"\n').chmod(0o755)
        self.write('scripts/extract-ikconfig', '#!/bin/sh\ncat .config\n').chmod(0o755)
        self.write('.config', 'CONFIG_FIXTURE=y\n')
        self.write('Image', 'Linux version fixture\n')
        self.env = dict(PATH='/usr/bin:/bin', LC_ALL='C', COMMON_DIR='.', BUILD_DIR='.',
                        CI_TOOLCHAIN_DIR='.', AUDIT_DIR='.', AUDIT_REPORT='summary.tsv',
                        PRODUCT_DIR='delivery', IMAGE_PATH='Image', EXPECTED_VERSION_LINE='Linux version fixture',
                        ANDROID17_STOCK_ABI_FILE='stock.tsv', ANDROID17_STOCK_ABI_SHA256=sha(stock),
                        ANDROID17_STOCK_ABI_COUNT='1', ANDROID17_STOCK_ABI_TUPLE_COUNT='1',
                        ANDROID17_STOCK_ABI_TUPLE_SHA256=sha(f'{REQUIRED}\t0x12345678\tvmlinux\tEXPORT_SYMBOL_GPL\t-\n'),
                        HOST_WORKSPACE_DIR=str(ROOT), ANDROID17_STOCK_EXPORTS_FILE='owners.tsv',
                        ANDROID17_STOCK_SYSTEM_DLKM_SIZE='1', ANDROID17_STOCK_SYSTEM_DLKM_SHA256=images['system_dlkm'],
                        ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT='fixture', ANDROID17_STOCK_SYSTEM_DLKM_RELEASE='fixture',
                        ANDROID17_STOCK_MODULE_COUNT='1', ANDROID17_STOCK_MODULES_ORDER_SHA256='fixture',
                        STAGE_ABI_EXPORT_COUNT='3', STAGE_ABI_ALL_EXPORT_COUNT='3', STAGE_ABI_STG_SHA256=sha(stg),
                        STAGE_ABI_ALL_SHA256=sha(self.symvers), STAGE_CONFIG_LINES='1',
                        STAGE_CONFIG_SHA256=sha('CONFIG_FIXTURE=y\n'), VENDOR_KMI_BASELINE_COUNT='1',
                        VENDOR_KMI_BASELINE_SHA256=sha(f'0x12345678\t{REQUIRED}\n'),
                        STAGE_ABI_SHA256=sha(''.join(f'{crc}\t{name}\n' for name, crc in EXPORTS.items())))

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_audit(self, body=BEFORE_PACKAGING):
        # 不模拟 stock 符号检查、参考比较或发布判定；仅隔离不在用例范围内的 Binder 专项验证。
        return subprocess.run(['bash'], input=DEFINITIONS + REFERENCE_DEFAULTS + '\nAUDIT_DRIFT_COUNT=0\n'
                              'verify_android17_stock_rust_binder_replacement() { :; }\n' + body,
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10)

    def test_qcom_additions_report_drift_and_enter_packaging(self):
        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'delivery').is_dir())
        report = (self.root / 'summary.tsv').read_text().splitlines()
        self.assertIn('DRIFT\tvendor-kmi.full.count\t1\t3', report)
        self.assertIn(f'DRIFT\tvendor-kmi.full.sha256\t{self.env["VENDOR_KMI_BASELINE_SHA256"]}\t'
                      + self.env['STAGE_ABI_SHA256'], report)
        self.assertIn('MATCH\thard.stock-vmlinux-tuples.count\t1\t1', report)
        self.assertIn('MATCH\tstg.full.count\t3\t3', report)
        self.assertIn('# drift_count=2', report)

    def test_bad_or_missing_references_do_not_stop_packaging(self):
        del self.env['STAGE_CONFIG_SHA256']
        self.env['VENDOR_KMI_BASELINE_COUNT'] = 'not-a-count'
        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'delivery').is_dir())
        report = (self.root / 'summary.tsv').read_text()
        self.assertIn('WARN\timage.config.sha256\t-\t', report)
        self.assertIn('WARN\tvendor-kmi.full.count\t-\t', report)
        self.assertTrue((self.root / 'vendor-kmi.full.tsv').is_file())

    def test_stg_matching_old_snapshot_cannot_hide_missing_current_export(self):
        self.write('Module.symvers', self.symvers + '0xaabbccdd\tfresh\tvmlinux\tEXPORT_SYMBOL\t\n')
        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'delivery').is_dir())
        report = (self.root / 'summary.tsv').read_text()
        self.assertIn('WARN\tstg.full\t-\t', report)
        self.assertNotIn('MATCH\tstg.full.', report)

    def test_stg_failure_does_not_stop_packaging(self):
        self.write('build-tools/bin/stg', '#!/bin/sh\necho extraction-failed >&2\nexit 1\n')
        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'delivery').is_dir())
        self.assertIn('WARN\tstg.full\t-\t', (self.root / 'summary.tsv').read_text())
        self.assertIn('extraction-failed', (self.root / 'stg.stderr').read_text())

    def set_remaining_seconds(self, seconds):
        now = 1700000000
        self.write('bin/date', f'#!/bin/sh\necho {now}\n').chmod(0o755)
        self.env.update(PATH=str(self.root / 'bin') + ':' + self.env['PATH'], CI_BUILD_DEADLINE=str(now + seconds))

    def test_stg_timeout_is_a_warning_and_leaves_packaging_time(self):
        # 剩余 186s = 打包 180s + 强制终止宽限 5s + 真正允许的提取时间 1s。
        self.set_remaining_seconds(186)
        self.write('build-tools/bin/stg', '#!/bin/sh\ntouch stg.started\nexec sleep 30\n')
        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'stg.started').is_file())
        self.assertTrue((self.root / 'delivery').is_dir())
        report = (self.root / 'summary.tsv').read_text()
        self.assertIn('WARN\tstg.full\t-\tSTG 提取超时或被终止（预算 1 秒）', report)
        self.assertNotIn('MATCH\tstg.full.', report)

    def test_stg_never_starts_in_packaging_reserve(self):
        self.set_remaining_seconds(185)
        self.write('build-tools/bin/stg', '#!/bin/sh\ntouch stg.started\n')
        result = self.run_audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'stg.started').exists())
        self.assertTrue((self.root / 'delivery').is_dir())
        self.assertIn('WARN\tstg.full\t-\tCI 剩余时间', (self.root / 'summary.tsv').read_text())

    def test_bad_image_stops_before_stg(self):
        self.write('Image', 'wrong version\n')
        self.write('build-tools/bin/stg', '#!/bin/sh\ntouch stg.started\n')
        result = self.run_audit()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Image 缺少完整目标版本行', result.stderr)
        self.assertFalse((self.root / 'stg.started').exists())
        self.assertFalse((self.root / 'delivery').exists())

    def test_vmlinux_export_shadowing_stock_module_stops_before_packaging(self):
        self.write('Module.symvers', self.symvers + '0xaabbccdd\tstock_only\tvmlinux\tEXPORT_SYMBOL\t\n')
        result = self.run_audit()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('stock_only (vendor:owner.ko)', result.stderr)
        self.assertFalse((self.root / 'delivery').exists())

    def test_symbol_table_rejects_duplicate_providers_or_malformed_rows(self):
        required = self.symvers.splitlines(keepends=True)[-1]
        for row, reason in ((required.replace('vmlinux', 'other/provider'), '重复符号提供者'),
                            (required.rstrip() + '\n', '五列格式非法')):
            with self.subTest(reason=reason):
                self.write('Module.symvers', self.symvers + row)
                result = self.run_audit()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertFalse((self.root / 'delivery').exists())

    def test_missing_stock_image_path_pin_stops_before_resolve(self):
        image_settings = SOURCE[SOURCE.index('\nANDROID17_STOCK_SYSTEM_DLKM_FILE='):
                                SOURCE.index('\nKERNEL_LOCALVERSION=')]
        result = self.run_audit('resolve_workspace_path() { die "unexpected resolve"; }\n' + image_settings)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ANDROID17_STOCK_SYSTEM_DLKM_IMAGE', result.stderr)
        self.assertNotIn('unexpected resolve', result.stderr)

    def test_stock_image_identity_rejects_same_size_different_bytes(self):
        self.env.update(ANDROID17_STOCK_SYSTEM_DLKM_FILE='stock.img',
                        ANDROID17_STOCK_SYSTEM_DLKM_SHA256=sha('a'))
        self.write('stock.img', 'a')
        self.assertEqual(self.run_audit('verify_android17_stock_system_dlkm_identity\n').returncode, 0)
        self.write('stock.img', 'b')
        result = self.run_audit('verify_android17_stock_system_dlkm_identity\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SHA-256 与固定 OTA 不符', result.stderr)

    def test_stock_missing_symbol_and_wrong_crc_stop_before_packaging(self):
        for symvers, reason in ((self.symvers.rsplit('0x12345678', 1)[0], 'vmlinux 符号缺失'),
                                (self.symvers.replace('0x12345678', '0x12345679'), 'vmlinux CRC 不兼容')):
            with self.subTest(reason=reason):
                self.write('Module.symvers', symvers)
                result = self.run_audit()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertIn(REQUIRED, result.stderr)
                self.assertFalse((self.root / 'delivery').exists())

    def test_stock_namespace_change_rejected_even_with_same_crc(self):
        self.write('Module.symvers', self.symvers.replace(f'{REQUIRED}\tvmlinux\tEXPORT_SYMBOL_GPL\t\n',
                                                         f'{REQUIRED}\tvmlinux\tEXPORT_SYMBOL_GPL\tOTHER_NS\n'))
        result = self.run_audit()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('hard.stock-vmlinux-tuples.sha256', result.stderr)
        self.assertFalse((self.root / 'delivery').exists())

    def test_hard_comparison_cannot_become_advisory(self):
        result = self.run_audit('audit_compare hard.module-vermagic.suffix expected wrong\nmkdir delivery\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'delivery').exists())
        self.assertIn('FAIL\thard.module-vermagic.suffix\texpected\twrong',
                      (self.root / 'summary.tsv').read_text().splitlines())
