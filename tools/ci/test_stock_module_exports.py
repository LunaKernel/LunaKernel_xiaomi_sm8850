#!/usr/bin/env python3
"""目标模块导出清单来源绑定与同名冲突边界。"""
from pathlib import Path
import hashlib
import subprocess
import sys
import tempfile
import unittest


TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import stock_module_exports as exports


class ActiveManifestTests(unittest.TestCase):
    def test_checked_in_manifests_match_the_active_pin_and_each_other(self):
        root = TOOLS.parent
        pins = dict(line.split('=', 1) for line in (root / '.env').read_text().splitlines()
                    if line.startswith('ANDROID17_STOCK_'))
        exports.check_input(root, pins)

    def test_preflight_rejects_stale_binding_bad_rows_and_count_without_downloads(self):
        root = TOOLS.parent
        pins = dict(line.split('=', 1) for line in (root / '.env').read_text().splitlines()
                    if line.startswith('ANDROID17_STOCK_'))
        rel = Path(pins['ANDROID17_STOCK_ABI_MANIFEST'])
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            abi = work / rel
            abi.parent.mkdir(parents=True)
            sidecar = rel.with_name('xiaomi17-android17-stock-module-exports.tsv')
            (work / sidecar).write_bytes((root / sidecar).read_bytes())
            data = (root / rel).read_bytes()
            abi.write_bytes(data)
            for key in ('ANDROID17_STOCK_ABI_SHA256', 'ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT',
                        'ANDROID17_STOCK_SYSTEM_DLKM_SHA256', 'ANDROID17_STOCK_ABI_TUPLE_COUNT'):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    exports.check_input(work, {**pins, key: 'wrong'})
            for line in (b'malformed row', data.splitlines()[-1]):
                changed = data + line + b'\n'
                abi.write_bytes(changed)
                with self.subTest(row=line), self.assertRaises(ValueError):
                    exports.check_input(work, {**pins, 'ANDROID17_STOCK_ABI_SHA256': hashlib.sha256(changed).hexdigest(),
                                               'ANDROID17_STOCK_ABI_COUNT': str(int(pins['ANDROID17_STOCK_ABI_COUNT']) + 1),
                                               'ANDROID17_STOCK_ABI_TUPLE_COUNT': str(int(pins['ANDROID17_STOCK_ABI_COUNT']) + 1)})


class StockExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.hashes = {n: str(i) * 64 for i, n in enumerate(exports.IMAGES)}
        owners = {'shared': {('system', 'same.ko'), ('vendor', 'same.ko')}}
        self.data = exports.render_manifest(self.hashes, owners)
        self.write_evidence(self.data)

    def write_evidence(self, data):
        (self.root / 'manifest').write_bytes(data)
        headers = [f'# {name}.img sha256: {self.hashes[name]}' for name in exports.IMAGES[:-1]]
        headers.append('# system_dlkm.img: bytes=1 sha256:' + self.hashes['system_dlkm'])
        headers.append('# stock module exports sha256: ' + hashlib.sha256(data).hexdigest())
        (self.root / 'abi').write_text('\n'.join(headers) + '\n')

    def run_check(self, symbol='new_unrelated'):
        (self.root / 'symvers').write_text(f'0x12345678\t{symbol}\tvmlinux\tEXPORT_SYMBOL_GPL\t\n'
                                           '0x11111111\tshared\tdrivers/unused\tEXPORT_SYMBOL\t\n')
        return subprocess.run([sys.executable, '-B', str(TOOLS / 'stock_module_exports.py'),
                               '--manifest', 'manifest', '--abi', 'abi', '--symvers', 'symvers'],
                              cwd=self.root, capture_output=True, text=True, timeout=5)

    def test_only_actual_vmlinux_name_collision_fails(self):
        self.assertEqual(self.run_check().returncode, 0)
        result = self.run_check('shared')
        self.assertNotEqual(result.returncode, 0)
        for expected in ['shared', 'system:same.ko', 'vendor:same.ko']:
            self.assertIn(expected, result.stderr)

    def test_missing_or_stale_manifest_rejected(self):
        (self.root / 'manifest').unlink()
        self.assertNotEqual(self.run_check().returncode, 0)
        (self.root / 'manifest').write_bytes(self.data.replace(b'shared', b'other'))
        self.assertIn('SHA-256', self.run_check().stderr)

    def test_wrong_source_duplicate_rows_or_replacement_rejected_even_if_digest_matches(self):
        for changed in (self.data.replace(self.hashes['vendor_dlkm'].encode(), b'f' * 64),
                        self.data + b'shared\tvendor:same.ko\n',
                        self.data.replace(b'system:same.ko', b'system:rust_binder.ko')):
            with self.subTest():
                self.write_evidence(changed)
                self.assertNotEqual(self.run_check().returncode, 0)

    def test_unbound_manifest_rejected(self):
        (self.root / 'abi').write_text('# unbound\n')
        self.assertNotEqual(self.run_check().returncode, 0)


if __name__ == '__main__':
    unittest.main()
