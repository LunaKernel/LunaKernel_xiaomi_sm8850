#!/usr/bin/env python3
"""Admission checks must verify the executable before trusting its exit status."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import extract_xiaomi17_android17_stock_common_kmi as stock


class StockIkconfigTests(unittest.TestCase):
    def test_cli_checks_pinned_checkout_or_explicit_tool(self):
        check = stock.checked_file
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / '.env'
            config.write_text('COMMON_SOURCE_DIR=sources/next-release\n')
            default = root / 'sources/next-release/scripts/extract-ikconfig'
            override = root / 'custom-tool'
            for tool, extra in ((default, []), (override, ['--extract-ikconfig', str(override)])):
                with self.subTest(tool=tool):
                    if extra:
                        config.unlink()  # An explicit tool does not depend on a default checkout.
                    tool.parent.mkdir(parents=True, exist_ok=True)
                    tool.write_bytes(b'untrusted tool')
                    def check_tool(path, digest, label):
                        if label == 'extract-ikconfig':
                            self.assertEqual((path, digest), (tool, stock.EXTRACT_IKCONFIG_SHA256))
                            check(path, digest, label)
                    args = ['extract', str(root / 'out'), '--module-symvers', 'unused', *extra]
                    with patch.object(stock, '__file__', str(root / 'tools/extract.py')), \
                            patch.object(sys, 'argv', args), patch.object(stock, 'checked_file', check_tool), \
                            self.assertRaisesRegex(SystemExit, 'extract-ikconfig SHA-256 mismatch'):
                        stock.main()


class StockAvbTests(unittest.TestCase):
    def test_an_unpinned_successful_executable_is_never_run(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(stock, 'run') as run:
            path = Path(temp) / 'avbtool'
            path.write_bytes(b'#!/bin/sh\nexit 0\n')
            path.chmod(0o755)
            with self.assertRaisesRegex(SystemExit, 'avbtool SHA-256 mismatch'):
                stock.verify_dlkm_hashtrees(path, Path('vendor.img'), Path('system.img'))
            run.assert_not_called()

    def test_both_images_use_the_exact_checked_tool_and_reject_avb_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'avbtool'
            log = Path(temp) / 'calls'
            path.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n[ "$3" != system.img ]\n')
            path.chmod(0o755)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            (path.parent / 'lib64').mkdir()
            loader = path.parent / 'lib64/libc_musl.so'
            loader.write_bytes(b'fixture-runtime')
            with patch.object(stock, 'AVBTOOL_SHA256', digest), patch.object(
                    stock, 'AVB_MUSL_SHA256', hashlib.sha256(loader.read_bytes()).hexdigest()):
                shadow = path.parent / 'libc_musl.so'
                shadow.write_bytes(b'wrong')
                with self.assertRaisesRegex(SystemExit, 'libc_musl.so SHA-256 mismatch'):
                    stock.verify_dlkm_hashtrees(path, Path('vendor.img'), Path('system.img'))
                self.assertFalse(log.exists())
                shadow.unlink()
                with self.assertRaisesRegex(SystemExit, 'command failed'):
                    stock.verify_dlkm_hashtrees(path, Path('vendor.img'), Path('system.img'))
            self.assertEqual(log.read_text().splitlines(), ['verify_image --image vendor.img',
                                                           'verify_image --image system.img'])


if __name__ == '__main__':
    unittest.main()
