#!/usr/bin/env python3
"""Exercise the real source-fetch control flow using only a local file:// remote."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INIT = (Path(__file__).resolve().parents[2] / 'patches/init.sh').read_text()
FUNCTIONS = INIT[INIT.index('normalize_git_url()'):INIT.index('verify_source_baseline()')]
HARNESS = '''set -euo pipefail
die() { printf '%s\\n' "$1" >&2; exit 1; }
log_info() { :; }; log_step() { :; }; log_success() { :; }
git_network() { printf '%s\\n' "$*" >> "$GIT_CALLS"; git "$@"; }
''' + FUNCTIONS + '\nensure_repo "$@"'


class SourceFetchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin = self.root / 'upstream'
        self.target = self.root / 'worktree'
        self.calls = self.root / 'calls'
        self.env = dict(PATH=os.defpath, HOME=str(self.root), GIT_CONFIG_NOSYSTEM='1',
                        GIT_CONFIG_GLOBAL='/dev/null', GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0',
                        GIT_AUTHOR_NAME='test', GIT_AUTHOR_EMAIL='test@invalid.test',
                        GIT_COMMITTER_NAME='test', GIT_COMMITTER_EMAIL='test@invalid.test', GIT_CALLS=str(self.calls))
        self.git('init', '-q', '-b', 'main', self.origin)
        self.git('-C', self.origin, 'config', 'uploadpack.allowFilter', 'true')
        for value in ('first', 'pin', 'tip'):
            (self.origin / 'file').write_text(value)
            self.git('-C', self.origin, 'add', 'file')
            self.git('-C', self.origin, 'commit', '-qm', value)
        self.pin = self.git('-C', self.origin, 'rev-parse', 'HEAD^')
        self.url = self.origin.as_uri()

    def git(self, *args):
        return subprocess.run(['git', *args], capture_output=True, env=self.env, text=True,
                              timeout=10, check=True).stdout.strip()

    def ensure(self, mode='shallow', check=True):
        return subprocess.run(['bash', '-c', HARNESS, 'test', 'test', self.target, self.url,
                               'main', self.pin, '0', mode], env=self.env, capture_output=True,
                              check=check, text=True, timeout=10)

    def test_shallow_miss_fetches_only_the_pin_then_reuses_it(self):
        self.ensure()
        self.assertEqual(self.git('-C', self.target, 'rev-parse', 'HEAD'), self.pin)
        self.assertEqual(self.git('-C', self.target, 'rev-list', '--count', 'HEAD'), '1')
        calls = self.calls.read_text().splitlines()
        self.assertEqual(calls, [f'-C {self.target} fetch --depth 1 --no-tags origin {self.pin}',
                                 f'-C {self.target} checkout --detach {self.pin}'])
        self.ensure()
        self.assertEqual(self.calls.read_text().splitlines(), calls)

    def test_existing_unborn_repo_with_expected_origin_and_full_history_control(self):
        self.git('init', '-q', self.target)
        self.git('-C', self.target, 'remote', 'add', 'origin', self.url)
        self.ensure('full')
        self.assertEqual(self.git('-C', self.target, 'rev-list', '--count', 'HEAD'), '2')
        self.assertIn(f'fetch --filter=blob:none --no-tags origin {self.pin}', self.calls.read_text())
        self.assertNotIn('--depth', self.calls.read_text())

    def test_wrong_existing_origin_is_rejected_before_fetch(self):
        self.git('init', '-q', self.target)
        self.git('-C', self.target, 'remote', 'add', 'origin', (self.root / 'other').as_uri())
        result = self.ensure(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('remote 不匹配', result.stderr)
        self.assertFalse(self.calls.exists())
