#!/usr/bin/env python3
"""用合成 common 和两项独立回移核验定向整理补丁，不使用实际源码或产物。"""
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

if __package__:
    from . import test_backport_batch as batch
else:
    import test_backport_batch as batch


PATCHES = Path(__file__).resolve().parents[2] / 'patches'
BUILD = (PATCHES / 'build.sh').read_text()
PATCH = (PATCHES / 'patch.sh').read_text()
HEADER = 'mm/mthp_compact.h'


class CompactionPatchTests(unittest.TestCase):
    def setUp(self):
        fx = self.fx = batch.BackportBatchTests()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        (fx.target / 'mm').mkdir()
        (fx.target / 'include/trace/events').mkdir(parents=True)
        sources = ('include/trace/events/compaction.h', 'mm/Kconfig', 'mm/page_alloc.c', 'mm/compaction.c')
        tail = 'one\ntwo\nthree\nfour\n'
        for name in sources:
            (fx.target / name).write_text('before\n' + tail)
        fx.git(fx.target, 'add', 'mm', 'include/trace/events')
        fx.git(fx.target, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
               'commit', '--quiet', '--no-gpg-sign', '-m', 'mm base')
        for name in sources:
            (fx.target / name).write_text('after\n' + tail)
        (fx.target / HEADER).write_text('after\n')
        fx.git(fx.target, 'add', '-N', HEADER)
        patch = fx.target_diff() + '\n'
        self.patch = fx.root / 'patches/mm-compaction.patch'
        self.patch.write_text(patch)
        self.library = fx.root / 'patches/mm_compaction.sh'
        pins = (PATCHES / 'mm_compaction.sh').read_text()
        for key, value in [('SHA256', hashlib.sha256(patch.encode()).hexdigest()),
                           ('ID', fx.git(fx.target, 'patch-id', '--stable', input=patch).split()[0])]:
            pins = re.sub(rf"(readonly MM_COMPACTION_PATCH_{key}=).*", rf"\g<1>'{value}'", pins)
        self.library.write_text(pins)
        fx.git(fx.target, 'restore', '--staged', '--worktree', '--', 'mm', 'include/trace/events')
        fx.assert_success(fx.run_tool('apply', fx.target))

    def apply(self):
        source = '''set -euo pipefail
HOST_WORKSPACE_DIR=$1 COMMON_DIR=$2
die() { echo "$1" >&2; exit 1; }
log_info() { :; }; log_step() { :; }
''' + PATCH[PATCH.index('apply_project_patch_once()'):PATCH.index('\napply_project_patch_once "')] + \
            PATCH[PATCH.index('\n. "${HOST_WORKSPACE_DIR}/patches/mm_compaction.sh"'):PATCH.rindex('\nlog_success')]
        return subprocess.run([batch.BASH, '-c', source, 'test', self.fx.root, self.fx.target],
                              env=self.fx.env, capture_output=True, text=True, timeout=10)

    def verify(self):
        return self.fx.run_tool('verify-base-diff', self.fx.target, hashlib.sha256(b'').hexdigest(),
                                '--mm-compaction')

    def test_replay_keeps_original_index_and_rejects_extra_content(self):
        self.assertIn('"${COMMON_BASE_TRACKED_DIFF_SHA256}" --mm-compaction', BUILD)
        self.fx.assert_success(self.apply())
        self.fx.assert_success(self.apply())
        before = self.fx.target_diff()
        self.fx.assert_success(self.verify())
        self.assertEqual(before, self.fx.target_diff())
        self.assertEqual(self.fx.git(self.fx.target, 'diff', '--cached'), '')
        header = self.fx.target / HEADER
        self.assertEqual(header.read_text(), 'after\n')
        header.write_text('after\nextra\n')
        self.assertNotEqual(self.verify().returncode, 0)
        header.write_text('after\n')
        with (self.fx.target / 'mm/page_alloc.c').open('a') as stream:
            stream.write('extra\n')
        self.assertIn('基础差异不匹配', self.verify().stderr)

    def test_invalid_identity_or_paths_rejected_before_application(self):
        original = self.patch.read_text()
        for invalid, reason in [(original.replace('mm/page_alloc.c', 'mm/other.c'), '路径'),
                                (original + '\n', 'SHA-256')]:
            self.patch.write_text(invalid)
            self.assertIn(reason, self.apply().stderr)
        self.patch.write_text(original)
        self.library.write_text(self.library.read_text().replace("PATCH_ID='", "PATCH_ID='0"))
        self.assertIn('patch-id', self.apply().stderr)
        self.assertFalse((self.fx.target / HEADER).exists())


class CompactionBuildTests(unittest.TestCase):
    def test_both_objects_and_final_symbols_required(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'mm').mkdir()
            for obj in ('page_alloc', 'compaction'):
                (root / f'mm/{obj}.o').write_text('fixture')
                (root / f'mm/.{obj}.o.cmd').write_text('  /src/mm/mthp_compact.h \\\n')
            script = BUILD[:BUILD.index('\nSCRIPT_SOURCE=')] + '\nBUILD_DIR=.\nverify_mm_compaction_build\n'

            def check(symbols):
                (root / 'System.map').write_text(symbols)
                return subprocess.run([batch.BASH], input=script, cwd=root, capture_output=True,
                                      text=True, timeout=10).returncode

            data = '123 d mthp_compact_attrs\n'
            store = '234 t mthp_compact_enabled_store\n'
            self.assertEqual(check(data + store), 0)
            for invalid in (data, store, data + store.replace(' t ', ' U ')):
                self.assertNotEqual(check(invalid), 0)
            (root / 'mm/.page_alloc.o.cmd').write_text('  /src/mm/other.h\n')
            self.assertNotEqual(check(data + store), 0)


if __name__ == '__main__':
    unittest.main()
