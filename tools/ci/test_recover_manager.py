#!/usr/bin/env python3
"""离线驱动实际的历史交付下载门禁，只替换 gh 传输。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class RecoveryDownloadTests(unittest.TestCase):
    def test_only_exact_main_delivery_and_workflow_can_supply_archive(self):
        script = Path(__file__).with_name('recover_manager.sh')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            gh = root / 'gh'
            gh.write_text('''#!/bin/sh
case "$2" in
  repos/org/luna/actions/artifacts/10) cat artifact.json;;
  repos/org/luna/actions/runs/20) cat run.json;;
  repos/org/luna/actions/artifacts/10/zip) printf zip-fixture;;
  *) exit 77;;
esac
''')
            gh.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", RUNNER_TEMP=temp,
                       GITHUB_REPOSITORY='org/luna', GITHUB_REPOSITORY_ID='30',
                       MANAGER_DELIVERY_ARTIFACT_ID='10', GITHUB_ENV=str(root / 'out'))
            sha = 'a' * 40
            artifact = dict(id=10, expired=False, size_in_bytes=100, name='luna-delivery-20-1',
                            workflow_run=dict(id=20, head_sha=sha, repository_id=30,
                                              head_repository_id=30, head_branch='main'))
            run = dict(path='.github/workflows/build.yml', event='workflow_dispatch', head_sha=sha, head_branch='main')
            def execute(asset, build):
                (root / 'artifact.json').write_text(json.dumps(asset))
                (root / 'run.json').write_text(json.dumps(build))
                return subprocess.run(['bash', str(script)], cwd=root, env=env, capture_output=True, timeout=10)
            for changes, run_changes in (({'name': 'luna-audit-20-1'}, {}), ({'expired': True}, {}),
                                         ({'size_in_bytes': 268435457}, {}), ({'id': 11}, {}),
                                         ({}, {'path': '.github/workflows/check.yml'})):
                with self.subTest(changes=changes, run_changes=run_changes):
                    self.assertNotEqual(execute({**artifact, **changes}, {**run, **run_changes}).returncode, 0)
                    self.assertFalse((root / 'out').exists())
            result = execute(artifact, run)
            self.assertEqual(result.returncode, 0, result.stderr)
            var, value = (root / 'out').read_text().strip().split('=', 1)
            self.assertEqual(var, 'LUNA_MANAGER_DELIVERY_ZIP')
            self.assertEqual(Path(value).read_bytes(), b'zip-fixture')
