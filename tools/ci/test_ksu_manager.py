#!/usr/bin/env python3
"""Recovery accepts bytes, not assertions, from one explicitly chosen delivery."""
import contextlib
import hashlib
import io
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import warnings
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ksu_manager as manager


class DeliveryImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.official = b'pinned-fixture'
        self.name = 'KernelSU_test_100-release.apk'
        self.kernel = 'luna-xiaomi17-g1234abcd-20261030.zip'
        self.zip = self.root / 'selected.zip'
        self.env = dict(KSU_COMMIT='f' * 40, KSU_UAPI_VERSION='1', KSU_MANAGER_UAPI_VERSION='1',
                        KSU_MANAGER_COMMIT='e' * 40, KSU_MANAGER_RUN_ID='12', KSU_MANAGER_ARTIFACT_ID='34',
                        KSU_MANAGER_ARCHIVE_SHA256='1' * 64, KSU_MANAGER_CERT_SHA256='2' * 64,
                        KSU_MANAGER_CERT_SIZE='3', KSU_MANAGER_VERSION_CODE='100', KSU_MANAGER_APK_NAME=self.name,
                        KSU_MANAGER_APK_SHA256=hashlib.sha256(self.official).hexdigest())
        self.cached = self.root / 'work/cache/ksu-manager' / self.env['KSU_MANAGER_COMMIT'] / self.name
        self.members = [(self.kernel, b'ignored'), ('delivery.json', b'{"APK_SHA256":"untrusted"}'),
                        (self.name, self.official)]
        self.archive(self.members)

    def archive(self, members):
        with warnings.catch_warnings(), zipfile.ZipFile(self.zip, 'w', zipfile.ZIP_DEFLATED) as bundle:
            warnings.simplefilter('ignore', UserWarning)
            for name, data in members:
                bundle.writestr(name, data)

    def invoke(self, *, env=False):
        args = ['helper', 'prepare', '--workspace', str(self.root), '--ksu-dir', str(self.root / 'ksu')]
        if not env:
            args += ['--delivery-zip', str(self.zip)]
        environment = dict(self.env, **({'LUNA_MANAGER_DELIVERY_ZIP': str(self.zip)} if env else {}))
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(sys, 'argv', args), \
                mock.patch.object(manager, 'verify_sources', return_value=30) as sources, \
                mock.patch.object(manager, 'curl', side_effect=AssertionError('unexpected network')), \
                contextlib.redirect_stdout(io.StringIO()):
            manager.main()
            sources.assert_called_once()

    def test_cli_and_environment_use_existing_apk_checks_and_never_import_other_members(self):
        # Exercise the verifier boundary without fabricating a signed production APK.
        def check(path, pins, sdk):
            self.assertEqual(pins['APK_SHA256'], self.env['KSU_MANAGER_APK_SHA256'])
            self.assertEqual(sdk, 30)
            self.assertEqual(path.read_bytes(), self.official)
        with mock.patch.object(manager, 'verify_apk', side_effect=check) as verify:
            self.invoke()
            self.assertEqual(verify.call_count, 2)  # before publish and on the actual cache path
            self.assertEqual(verify.call_args.args[0], self.cached)
            self.invoke(env=True)
            self.assertEqual(verify.call_count, 4)
        self.assertFalse((self.cached.parent / self.kernel).exists())
        self.assertFalse((self.cached.parent / 'delivery.json').exists())

    def test_selected_bad_sha_or_bad_signature_never_falls_back_even_with_cache(self):
        self.cached.parent.mkdir(parents=True)
        self.cached.write_bytes(b'existing')
        for data, message in ((b'other', 'SHA-256 mismatch'), (self.official, 'central-directory')):
            self.archive([*self.members[:2], (self.name, data)])
            with self.assertRaisesRegex(ValueError, message):
                self.invoke()
            self.assertEqual(self.cached.read_bytes(), b'existing')
            self.assertEqual(list(self.cached.parent.iterdir()), [self.cached])

    def test_rejects_unsafe_ambiguous_oversize_or_unexpected_input(self):
        link = zipfile.ZipInfo(self.name)
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for members in (self.members + [self.members[-1]], self.members[1:],
                        [('subdir/' + self.kernel, b'x'), *self.members[1:]],
                        [*self.members[:2], (link, self.official)]):
            with self.subTest(members=[str(x[0]) for x in members]):
                self.archive(members)
                with self.assertRaisesRegex(ValueError, 'delivery ZIP member'):
                    self.invoke()
        self.archive(self.members)
        for limit in ('MAX_DELIVERY_BYTES', 'MAX_MANAGER_BYTES'):
            with mock.patch.object(manager, limit, 1), self.assertRaisesRegex(ValueError, 'size out of bounds'):
                self.invoke()
        self.assertFalse(self.cached.exists())
