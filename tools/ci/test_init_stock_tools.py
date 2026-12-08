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
