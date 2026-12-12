# SPDX-License-Identifier: GPL-2.0-only
import contextlib
import hashlib
import io
from pathlib import Path
import sys
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mi17_binder as binder


def remark(symbol, samples=2):
    return (f'--- !Analysis\nPass: sample-profile-impl\nName: AppliedSamples\nFunction: {symbol}\n'
            f"Args:\n  - NumSamples: '{samples}'\n...\n")


class BinderTests(unittest.TestCase):
    def setUp(self):
        self.mapping = binder.read_map()
        self.source, self.target = list(self.mapping.items())[-1]
        self.profile = ''.join(f'{s}:50:0\n 2: 16\n' for s in self.mapping)
        self.remarks = ''.join(remark(s) for s in self.mapping.values())
        self.ir = ''.join(f'define void @{s}() !prof !7 {{\n}}\n' for s in self.mapping.values())
        self.ir += '!7 = !{!"function_entry_count", i64 1}\n'
        self.tsv = '\t'.join(binder.HEADER) + '\n' + ''.join(f'{s}\t1\t1\n' for s in self.mapping.values())

    def test_map_pin_and_exact_names(self):
        self.assertEqual(len(self.mapping), 9)
        data = binder.MAP.read_text('ascii')
        first, second, *_ = data.splitlines()
        path = mock.Mock(spec=Path)
        path.is_symlink.return_value = False
        path.is_file.return_value = True
        for bad, reason in [(data.replace('62_', '63_', 1), 'length'),
                            (data.replace('62_', '062_'), 'length'),
                            (data.replace('write', 'wrong', 1), 'identity'),
                            (data.replace(second.split()[1], first.split()[1]), 'duplicate'),
                            (data.replace(second.split()[2], first.split()[2]), 'duplicate'),
                            (data.replace(first + '\n', ''), 'count'),
                            (data.replace(first + '\n' + second, second + '\n' + first), 'SHA-256')]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                path.read_bytes.return_value = bad.encode('ascii')
                binder.read_map(path)

    def test_only_exact_top_level_sources(self):
        text = self.profile + f' 3: {self.source}:700\n  {self.target}:8:1\n'
        headers = binder.profile_headers(self.mapping, text)
        self.assertEqual(headers, {s: (50, 0) for s in self.mapping})
        for bad in [text.replace(self.source, self.source + '.llvm.3'), text.replace(self.source, ' ' + self.source),
                    text.replace(':50:0', ':0:0', 1), text + f'{self.source}:10:1\n', text + f'{self.target}:10:1\n']:
            with self.assertRaises(ValueError):
                binder.profile_headers(self.mapping, bad)

    def test_ir_and_archive_agree_including_zero_weight_remarks(self):
        remarks = ['', self.remarks, remark(self.target, 0), remark('rust_binder_wait')]
        tsv = self.tsv.replace(f'{self.target}\t1', f'{self.target}\t2')
        rows = binder.ir_rows(self.mapping, self.ir, remarks)
        self.assertEqual(rows, binder.tsv_rows(self.mapping, tsv, remarks))
        self.assertEqual(rows[-1], (self.target, 2, 1))

    def test_one_invalid_remark_fails_even_with_write_present(self):
        record = remark(self.target)
        for bad in ['', remark(self.source), remark(self.target + '.llvm.1'), remark(self.target, 0),
                    record.replace('!Analysis', '!Missed'), record.replace('AppliedSamples', 'AppliedSamplesX'),
                    record.replace('sample-profile-impl', 'other'), record.replace('...', ''),
                    record.replace('Args:', 'Function: another\nArgs:'), record.replace('NumSamples:', 'Other:'),
                    record.replace('Args:', "Args:\n  - NumSamples: '1'"),
                    record.replace('Function:', '...\n--- !Missed\nFunction:')]:
            with self.subTest(record=bad), self.assertRaises(ValueError):
                binder.ir_rows(self.mapping, self.ir, [self.remarks.replace(record, bad)])

    def test_definition_and_entry_metadata_must_be_unambiguous(self):
        name = self.target
        for bad in [self.ir.replace(name, name + '.llvm.7'), self.ir.replace('!prof !7', '!prof !8', 1),
                    self.ir + f'define void @{name}() !prof !7 {{\n', self.ir.replace('!prof', '!prof !7 !prof', 1),
                    self.ir.replace('!prof !7', '; !prof !7', 1), self.ir + '!7 = !{!"function_entry_count", i64 2}\n',
                    self.ir.replace('function_entry_count', 'branch_weights'), self.ir.replace('i64 1', 'i64 0'),
                    self.ir.replace('i64 1', 'i64 -1')]:
            with self.assertRaises(ValueError):
                binder.ir_rows(self.mapping, bad, [self.remarks])

    def test_tsv_recounts_each_target(self):
        row = f'{self.target}\t1\t1\n'
        for bad in ['', row * 2, row.replace(self.target, self.source), row.replace(self.target, self.target + 'X'),
                    f'{self.target}\t2\t1\n', f'{self.target}\t1\t0\n', f'{self.target}\t1\t-\n']:
            with self.assertRaises(ValueError):
                binder.tsv_rows(self.mapping, self.tsv.replace(row, bad), [self.remarks])

    def test_wrong_positive_entry_count_is_not_evidence(self):
        rows = binder.ir_rows(self.mapping, self.ir, [self.remarks])
        with mock.patch.object(binder.subprocess, 'check_output', return_value=self.profile.replace(':50:0', ':50:8', 1)), \
                self.assertRaisesRegex(ValueError, 'entry count differs'):
            binder.verify_profile(self.mapping, rows, Path('profile'), 'llvm-profdata')

    def test_archive_binds_profile_and_invokes_only_supplied_tool(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('autofdo-profile.current.tsv', 'sha256\t' + hashlib.sha256(b'profile').hexdigest() + '\n')
            z.writestr('binder-autofdo.current.tsv', self.tsv)
            z.writestr('binder-remarks/binder.opt.yaml', self.remarks)
            z.writestr('autofdo-compile-commands.current.tsv', 'not a command')
        profile = mock.Mock(spec=Path)
        profile.read_bytes.return_value = b'profile'
        text = self.profile + 'other:3:1\n' + self.source + 'X:50:1\n'
        with mock.patch.object(binder.subprocess, 'check_output', return_value=text) as run, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            binder.audit(archive, profile, 'llvm-profdata')
            profile.read_bytes.return_value = b'wrong'
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                binder.audit(archive, profile, 'llvm-profdata')
        run.assert_called_once_with(['llvm-profdata', 'merge', '--sample', '--text', profile.resolve(), '-o', '-'],
                                    timeout=60, text=True)
        self.assertIn('9/10 symbols, top-level weight 450/500', output.getvalue())
        self.assertIn('9/11 symbols, top-level weight 450/503', output.getvalue())
        self.assertIn('# unmapped\t' + self.source + 'X\t50', output.getvalue())
