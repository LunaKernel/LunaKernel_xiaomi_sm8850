# SPDX-License-Identifier: GPL-2.0-only
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mi17_layout as layout


def archive(name, data, **more):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr(name, data)
        for key, value in more.items():
            z.writestr(key, value)
    return buf.getvalue()


def fixture():
    # 两组 marker，混入长名、别名、重名和非代码；每个字符一个 token。
    raw = bytearray(256)
    raw[24], raw[56:60] = 2, b'ARMd'
    names = ['T_text', 'Tfoo', 'talias', 'tdup', 'tdup', 'Ddata', 'T' + 'x' * 160] + ['tpad'] * 250
    offsets = [0, 64, 64, 104, 108, 112, 116] + [120] * 250
    names += ['Dkallsyms_' + s for s in ('num_syms', 'names', 'markers', 'token_table', 'token_index', 'offsets')]
    raw.extend(struct.pack('<Q', len(names)))
    start = len(raw)
    for i, name in enumerate(names):
        if i == 256:
            last = len(raw) - start
        n = len(name)
        raw.extend(bytes((n,)) if n < 128 else bytes((128 | (n & 127), n >> 7)))
        raw.extend(name.encode())
    raw.extend(bytes(-len(raw) % 8))
    markers = len(raw)
    raw.extend(struct.pack('<II', 0, last))
    raw.extend(b''.join(bytes((i or 42, 0)) for i in range(256)))
    index = len(raw)
    raw.extend(struct.pack('<256H', *range(0, 512, 2)))
    offsets += [start - 8, start, markers, markers + 8, index, len(raw)]
    raw.extend(struct.pack(f'<{len(names)}I', *offsets))
    return raw, markers, index


class LayoutTests(unittest.TestCase):
    def test_archive_binding(self):
        def sha(data):
            return hashlib.sha256(data).hexdigest()

        kernel = 'luna-xiaomi17-g12345678-20260101.zip'
        ak3 = archive('Image', b'ARM')
        meta = dict(build_id=kernel[:-4] + '-1234', project_commit='12345678' * 5,
                    sha256={kernel: sha(ak3)}, image_sha256=sha(b'ARM'), audit_sha256=sha(b'audit'))

        def read(**changes):
            outer = archive(kernel, ak3, **{'delivery.json': json.dumps(meta | changes)})
            audit = mock.Mock()
            audit.open.return_value = io.BytesIO(b'audit')
            return layout.delivery(io.BytesIO(outer), audit)

        self.assertEqual(read(), (meta, b'ARM'))
        for change, error in [({'sha256': {kernel: 'bad'}}, 'AK3'), ({'image_sha256': 'bad'}, 'Image'),
                              ({'audit_sha256': 'bad'}, 'audit'), ({'project_commit': '0' * 40}, 'identity')]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, error):
                read(**change)

    def test_exact_text_aliases_and_long_name(self):
        image = layout.Image({}, fixture()[0])
        self.assertEqual(image.span('foo'), (64, 104))
        self.assertEqual(image.span('alias'), (64, 104))
        self.assertEqual(image.span('x' * 160), (116, 120))
        for name in ('dup', 'data', 'fo', 'FOO'):
            with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
                image.span(name)
        targets = layout.binder_symbols()
        self.assertEqual(targets[:9], list(layout.read_map().values()))
        self.assertEqual(len(set(targets)), 17)

    def test_reject_bad_tables_and_header(self):
        raw, markers, index = fixture()
        for pos in (24, 56, markers + 4, index + 36, index + 512, len(raw) - 4):
            damaged = raw.copy()
            damaged[pos] ^= 1
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                layout.kallsyms(damaged)
        with self.assertRaises(ValueError):
            layout.kallsyms(raw[:-1])

    def test_objdump_checked_and_last_word_separate(self):
        raw, _, _ = fixture()
        code = [(0xa9be7bfd, 'stp x29, x30, [sp, #-32]!'), (0xd10043ff, 'sub sp, sp, #16'),
                (0xf94003e1, 'ldr x1, [sp]'), (0xf94003a2, 'ldr x2, [x29]'), (0x54000020, 'b.eq 0x54'),
                (0x97ffffeb, 'bl 0x0'), (0xd63f0000, 'blr x0'), (0xd503201f, 'nop'),
                (0, 'udf #0'), (0xf94003e1, 'ldr x1, [sp]')]
        output = ''
        for i, (word, asm) in enumerate(code):
            struct.pack_into('<I', raw, 64 + 4 * i, word)
            output += f' {64 + 4 * i:x}: {word:08x}  {asm}\n'
        img = layout.Image({}, raw)
        with mock.patch.object(layout.subprocess, 'check_output', return_value=output.encode()) as call:
            with mock.patch.object(img, 'section', return_value='hot'):
                row, words, targets = layout.inspect(img, 'foo', 'objdump')
            self.assertEqual((row['decoded'], row['nop'], row['unknown/zero'], len(words)), (8, 1, 1, 9))
            self.assertEqual(row['last_word'], 'f94003e1/ldr')
            self.assertEqual((row['entry_SP'], row['SP'], row['X29']), (48, 2, 1))
            self.assertEqual((row['cond'], row['BL'], row['BLR'], targets[5]), (1, 1, 1, '_text'))
            call.return_value = output.replace('40:', '44:').encode()
            with self.assertRaisesRegex(ValueError, 'inconsistent'):
                layout.inspect(img, 'foo', 'objdump')

    def test_relocations_require_same_callee_and_opcode(self):
        base = ({}, (0x94000001, 0x90000002, 0x54000040, 0x90000001), {0: 'f'})
        new = ({}, (0x97fffffd, 0x90000022, 0x54000020, 0x90000003), {0: 'f'})
        self.assertEqual(layout.differences(base, new), '1/1/2')
        self.assertEqual(layout.differences(base, ({}, new[1], {0: 'g'})), '0/1/3')
        self.assertEqual(layout.differences(base, ({}, base[1], {0: 'g'})), '0/0/1')
        self.assertEqual(layout.differences(base, ({}, (0x14000001, *base[1][1:]), base[2])), '0/0/1')
        self.assertEqual(layout.differences(base, ({}, (), {})), 'different-length')


if __name__ == '__main__':
    unittest.main()
