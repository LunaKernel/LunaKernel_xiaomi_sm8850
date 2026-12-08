"""用本地 file:// 浅检出执行真实的轻检查入口，不依赖 Actions 或公网。"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).with_name('check.sh')


class CheckRangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'origin'
        self.clone = self.root / 'checkout'
        self.env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0',
                        GIT_AUTHOR_NAME='fixture', GIT_COMMITTER_NAME='fixture',
                        GIT_AUTHOR_EMAIL='fixture@invalid', GIT_COMMITTER_EMAIL='fixture@invalid')
        self.git('init', '-q', '-b', 'main', str(self.source), cwd=self.root)
        self.base = self.commit('existing', 'old whitespace \n')

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(['git', *args], cwd=cwd or self.source, env=self.env, check=check,
                              text=True, capture_output=True, timeout=10)

    def commit(self, name, text):
        (self.source / name).write_text(text)
        self.git('add', '--', name)
        self.git('commit', '-qm', name)
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def checkout(self):
        self.git('clone', '-q', '--no-tags', '--depth=2', self.source.as_uri(), str(self.clone))
        entry = self.clone / 'tools/ci/check.sh'
        entry.parent.mkdir(parents=True)
        entry.write_text(SCRIPT.read_text())

    def check_range(self, event, base, *, head=None):
        env = dict(self.env, CI_CHECK_BASE=base, GITHUB_ACTIONS='true', GITHUB_EVENT_NAME=event,
                   GITHUB_SHA=head or self.git('rev-parse', 'HEAD', cwd=self.clone).stdout.strip())
        return subprocess.run(['bash', 'tools/ci/check.sh', '--range-only'], cwd=self.clone,
                              env=env, text=True, capture_output=True, timeout=10)

    def test_pull_request_checks_first_parent_diff_not_combined_merge(self):
        self.git('switch', '-qc', 'topic')
        self.commit('topic-file', 'new trailing space \n')
        self.git('switch', '-q', 'main')
        base = self.commit('base-file', 'base movement\n')
        self.git('merge', '-q', '--no-ff', '-m', 'test merge', 'topic')
        self.checkout()
        self.assertEqual(self.git('show', '--format=', '--check', 'HEAD', cwd=self.clone).returncode, 0)
        result = self.check_range('pull_request', base)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('topic-file:1:', result.stdout)
        self.assertNotIn('existing:1:', result.stdout)
        self.assertIn('第一父提交', self.check_range('pull_request', self.base).stderr)

    def test_multiple_commits_fetch_only_old_endpoint_and_check_net_change(self):
        base = self.commit('before', 'already there\n')
        self.commit('first', 'new trailing space \n')
        self.commit('last', 'clean tip\n')
        self.checkout()
        self.assertNotEqual(self.git('cat-file', '-e', base, cwd=self.clone, check=False).returncode, 0)
        result = self.check_range('push', base)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('first:1:', result.stdout)
        self.assertNotIn('existing:1:', result.stdout)
        self.assertNotEqual(self.git('cat-file', '-e', self.base, cwd=self.clone, check=False).returncode, 0)

    def test_force_push_compares_two_tips_without_requiring_ancestry(self):
        self.git('switch', '-qc', 'previous')
        old = self.commit('old', 'old line\n')
        self.git('switch', '-q', 'main')
        self.commit('replacement', 'clean\n')
        self.checkout()
        result = self.check_range('push', old)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('rev-parse', '--is-shallow-repository', cwd=self.clone).stdout.strip(), 'true')

    def test_new_branch_checks_whole_tree_and_missing_endpoint_fails_closed(self):
        self.commit('last', 'clean\n')
        self.checkout()
        result = self.check_range('push', '0' * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('existing:1:', result.stdout)
        missing = self.check_range('push', 'f' * 40)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('无法取得 push 旧端点', missing.stderr)
        self.assertNotEqual(self.check_range('push', self.base, head='e' * 40).returncode, 0)
