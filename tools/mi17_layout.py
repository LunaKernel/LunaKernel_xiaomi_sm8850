#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""只读比较两份 *-delivery.zip（各配同名前缀的 *-audit.zip）。

仅支持本项目 6.12 arm64 Image 的相对偏移 kallsyms。跨度到下一不同地址，
不是 ELF st_size；统计统一单列末字（可能是下一入口的 KCFI 或本函数的有效指令）。
decoded 含 NOP；entry_SP 只计前 12 条内首次控制转移前的标准栈下调字节，
SP/X29 是以该寄存器为基址的 LD/ST 指令数，非 spill 次数。段名和指令数不代表耗时。
"""
import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import zipfile

from mi17_binder import TARGET, read_map


def member(archive, name, limit):
    if archive.namelist().count(name) != 1 or not 0 < archive.getinfo(name).file_size <= limit:
        raise ValueError(f'missing, duplicate or invalid size: {name}')
    return archive.read(name)


def delivery(path, audit):
    # 只验证本次分析的输入；清单内的摘要不能代替外部来源认证。
    with zipfile.ZipFile(path) as outer:
        meta = json.loads(member(outer, 'delivery.json', 4096))
        commit = meta['project_commit']
        if not re.fullmatch(r'[a-f0-9]{40}', commit) or not re.fullmatch(
                f'luna-xiaomi17-g{commit[:8]}-[0-9]{{8}}-[0-9]{{4}}', meta['build_id']):
            raise ValueError('invalid build identity')
        name = meta['build_id'].rsplit('-', 1)[0] + '.zip'
        ak3 = member(outer, name, 128 << 20)
        if hashlib.sha256(ak3).hexdigest() != meta['sha256'][name]:
            raise ValueError('AK3 SHA-256 mismatch')
    with zipfile.ZipFile(io.BytesIO(ak3)) as inner:
        raw = member(inner, 'Image', 128 << 20)
    if hashlib.sha256(raw).hexdigest() != meta['image_sha256']:
        raise ValueError('Image SHA-256 mismatch')
    digest = hashlib.sha256()
    with audit.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    if digest.hexdigest() != meta['audit_sha256']:
        raise ValueError('audit SHA-256 mismatch')
    return meta, raw


def token_table(raw):
    # 未压缩的 a..z 只是搜索锚；用第 97 项反推表头，再核对全部 256 项。
    tables = []
    for match in re.finditer(b''.join(bytes((i, 0)) for i in range(97, 123)), raw):
        pos = match.start()
        for _ in range(256 - 97):
            pos = raw.find(b'\0', pos) + 1
            if not pos:
                break
        index = (pos + 7) & ~7
        if not pos or index + 512 > len(raw):
            continue
        offsets = struct.unpack_from('<256H', raw, index)
        start = match.start() - offsets[97]
        if start < 8 or start % 8 or offsets[0]:
            continue
        tokens = raw[start:pos].split(b'\0')
        if len(tokens) == 257 and all(offsets[i] + len(tokens[i]) + 1 == end
                                     for i, end in enumerate((*offsets[1:], pos - start))):
            tables.append((start, index, tokens[:-1]))
    if len(tables) != 1:
        raise ValueError('missing or ambiguous kallsyms token table')
    return tables[0]


def kallsyms(raw):
    if raw[56:60] != b'ARMd' or raw[24] & 7 != 2:
        raise ValueError('expected little-endian 4 KiB arm64 Image')

    def u32(pos):
        return struct.unpack_from('<I', raw, pos)[0]

    table, index, tokens = token_table(raw)
    last = table - (4 if u32(table - 4) else 8)
    markers = last
    while markers >= 4 and u32(markers) > u32(markers - 4):
        markers -= 4
    if markers % 8 or u32(markers) or markers == last:
        raise ValueError('invalid kallsyms markers')
    # 每 256 项一个 marker。最后一组至多 256 个 KSYM_NAME_LEN=512 的名称。
    end = markers - u32(last)
    groups = (last - markers) // 4 + 1
    candidates = [p for p in range((end - 1) & ~7, max(7, end - 256 * 514 - 8), -8)
                  if not u32(p - 4) and (u32(p - 8) + 255) // 256 == groups]
    if len(candidates) != 1:
        raise ValueError('missing or ambiguous kallsyms names')
    pos = names = candidates[0]
    n = u32(names - 8)
    offsets = index + 512
    if offsets + 4 * n > len(raw):
        raise ValueError('truncated kallsyms offsets')
    addresses = struct.unpack_from(f'<{n}I', raw, offsets)
    anchors = {'_text': 0, 'kallsyms_num_syms': names - 8, 'kallsyms_names': names,
               'kallsyms_markers': markers, 'kallsyms_token_table': table,
               'kallsyms_token_index': index, 'kallsyms_offsets': offsets}
    seen = set()
    symbols = []
    for i, addr in enumerate(addresses):
        if i and addr < addresses[i - 1]:
            raise ValueError('unsorted kallsyms offsets')
        if not i % 256 and u32(markers + 4 * (i // 256)) != pos - names:
            raise ValueError('kallsyms marker mismatch')
        size = raw[pos]
        pos += 1
        if size & 128:
            size = (size & 127) + (raw[pos] << 7)
            pos += 1
        if not size or pos + size > markers:
            raise ValueError('invalid kallsyms name length')
        symbol = b''.join(tokens[b] for b in raw[pos:pos + size]).decode('ascii')
        pos += size
        if len(symbol) < 2 or not symbol.isprintable():
            raise ValueError('invalid kallsyms symbol')
        name = symbol[1:]
        if name in anchors:
            if name in seen or anchors[name] != addr:
                raise ValueError('kallsyms self-reference mismatch')
            seen.add(name)
        symbols.append(symbol)
    if seen != anchors.keys() or (pos + 7) & ~7 != markers:
        raise ValueError('incomplete kallsyms')
    return addresses, symbols


class Image:
    def __init__(self, meta, raw):
        self.meta, self.raw = meta, raw
        self.addresses, symbols = kallsyms(raw)
        self.text = {}
        self.labels = {}
        for addr, symbol in zip(self.addresses, symbols):
            if symbol[0] in 'tTW':
                name = symbol[1:]
                if self.text.setdefault(name, addr) != addr:
                    self.text[name] = None  # 同名多地址不擅自挑选
                self.labels.setdefault(addr, []).append(name)

    def span(self, name):
        start = self.text.get(name)
        if start is None:
            raise ValueError(f'missing or ambiguous text symbol: {name}')
        i = bisect_right(self.addresses, start)
        if i == len(self.addresses) or self.addresses[i] > len(self.raw) or (start | self.addresses[i]) & 3:
            raise ValueError(f'invalid text interval: {name}')
        return start, self.addresses[i]

    def words(self, name):
        start, stop = self.span(name)
        return struct.unpack_from(f'<{(stop - start) // 4}I', self.raw, start)

    def section(self, addr):
        for section in ('split', 'unlikely', 'hot', 'sched', 'lock', 'noinstr'):
            tag = f'__{section}_text_'
            if self.text[tag + 'start'] <= addr < self.text[tag + 'end']:
                return section
        return 'other'


def load(path, audit=None):
    path = Path(path)
    if audit is None:
        if not path.name.endswith('-delivery.zip'):
            raise ValueError('expected *-delivery.zip beside *-audit.zip')
        audit = path.with_name(path.name.removesuffix('-delivery.zip') + '-audit.zip')
    return Image(*delivery(path, Path(audit)))


def binder_symbols():
    # 除九个固定目标，还检查未映射的事务链。仅按完整名称查询，绝不匹配后缀。
    return [*read_map().values(),
            f'_RNvMs2_Nt{TARGET}6threadNtB5_6Thread21copy_transaction_data',
            f'_RNvMs3_Nt{TARGET}11range_allocINtB5_14RangeAllocatorNtNtB7_10allocation14AllocationInfoE11reserve_newB7_',
            f'_RNvXs2_Nt{TARGET}11transactionNtB5_11TransactionNtB7_13DeliverToRead7do_work',
            f'_RNvMs4_Nt{TARGET}7processNtB5_7Process18get_current_thread',
            f'_RNv{TARGET}16rust_binder_poll',
            f'_RNvMs2_Nt{TARGET}6threadNtB5_6Thread11transaction',
            f'_RNvMs1_Nt{TARGET}11transactionNtB5_11Transaction3new',
            f'_RNvMs1_Nt{TARGET}11transactionNtB5_11Transaction6submit']


def disassemble(tool, addr, data):
    # 给 objdump 一个仅含所查区间的内存 ELF，保留 Image 偏移以便检查跳转。
    names = b'\0.text\0.shstrtab\0'
    header = struct.pack('<16sHHIQQQIHHHHHH', b'\x7fELF\x02\x01\x01', 1, 183, 1, 0, 0, 64, 0, 64, 0, 0, 64, 3, 2)
    text = struct.pack('<IIQQQQIIQQ', 1, 1, 6, addr, 256, len(data), 0, 0, 4, 0)
    strings = struct.pack('<IIQQQQIIQQ', 7, 3, 0, 0, 256 + len(data), len(names), 0, 0, 1, 0)
    elf = header + bytes(64) + text + strings + data + names
    out = subprocess.check_output([str(tool), '-d', '-z', '--no-print-imm-hex', '-'], input=elf, timeout=15)
    lines = re.findall(r'^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(\S+)(.*)$', out.decode(), re.M)
    if len(lines) * 4 != len(data) or any(int(pc, 16) != addr + 4 * i or
            int(word, 16) != struct.unpack_from('<I', data, 4 * i)[0]
            for i, (pc, word, _, _) in enumerate(lines)):
        raise ValueError('incomplete or inconsistent llvm-objdump output')
    return [(op, args.strip()) for _, _, op, args in lines]


def branch_target(image, pc, word):
    # B / BL 仅在目标确实是无歧义的符号入口时按名字比较，保留内部跳转位移。
    dest = pc + 4 * (((word & 0x3ffffff) ^ 0x2000000) - 0x2000000)
    names = [s for s in image.labels.get(dest, ()) if image.text[s] == dest]
    return '|'.join(sorted(names)) or None


def inspect(image, name, tool):
    start, stop = image.span(name)
    words = image.words(name)
    body = disassemble(tool, start, image.raw[start:stop])
    tail_op, _ = body.pop()
    counts = Counter()
    calls = {}
    prologue = True
    for i, (op, args) in enumerate(body):
        if op in ('<unknown>', '.word', '.byte') or not words[i]:
            counts['unknown/zero'] += 1
            continue
        counts['decoded'] += 1
        counts['nop'] += op == 'nop'
        if op.startswith(('ld', 'st')):
            counts['SP'] += '[sp' in args
            counts['X29'] += '[x29' in args
        cond = op.startswith(('b.', 'cbz', 'cbnz', 'tbz', 'tbnz'))
        counts['cond'] += cond
        counts['B/BR'] += op in ('b', 'br')
        counts['BL'] += op == 'bl'
        counts['BLR'] += op == 'blr'
        if op in ('b', 'bl'):
            calls[i] = branch_target(image, start + 4 * i, words[i])
        # 只报标准前导块的固定 SP 下调，不推断动态栈、spill 数或最大栈深。
        if cond or op in ('b', 'br', 'bl', 'blr') or op.startswith('ret') or i >= 12:
            prologue = False
        if prologue:
            match = (re.fullmatch(r'sp, sp, #(\d+)', args) if op == 'sub' else
                     re.search(r'\[sp, #-(\d+)\]!', args) if op.startswith('st') else None)
            if match:
                counts['entry_SP'] += int(match[1])
    fields = ('decoded', 'unknown/zero', 'nop', 'entry_SP', 'SP', 'X29', 'cond', 'B/BR', 'BL', 'BLR')
    values = {'offset': hex(start), 'section': image.section(start), 'mod64': start % 64,
              'span_B': stop - start, 'last_word': f'{words[-1]:08x}/{tail_op}', **{k: counts[k] for k in fields}}
    return values, words[:-1], calls


def differences(a, b):
    """同长时逐槽核对。ADR(P) 立即数仅标疑似地址变化；不掩掉条件跳转、低位或寄存器差异。"""
    _, left, x = a
    _, right, y = b
    if len(left) != len(right):
        return 'different-length'
    branch = adr = other = 0
    for i, (u, v) in enumerate(zip(left, right)):
        if u == v and x.get(i) == y.get(i):
            continue
        if x.get(i) and x[i] == y.get(i) and u >> 26 == v >> 26:
            branch += 1
        elif u & 0x1f000000 == 0x10000000 and not (u ^ v) & 0x9f00001f:
            adr += 1
        else:
            other += 1
    return f'{branch}/{adr}/{other}'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('delivery', nargs=2, type=Path, metavar='DELIVERY')
    parser.add_argument('--llvm-objdump', default='llvm-objdump')
    parser.add_argument('--symbols', nargs='+', help='完整文字符号名；默认九项映射和八项事务链')
    parser.add_argument('--calls', action='store_true', help='向 stderr 输出直接 BL 调用点，? 表示未解析')
    args = parser.parse_args()
    try:
        images = [load(p) for p in args.delivery]
        for img in images:
            print(img.meta['build_id'], img.meta['image_sha256'], f'n={len(img.addresses)}', file=sys.stderr)
        for i, name in enumerate(args.symbols or binder_symbols()):
            a, b = [inspect(img, name, args.llvm_objdump) for img in images]
            if not i:
                print('symbol(base:new)', *a[0], 'B_BL_reloc/ADR?/other', sep='\t')
            print(name, *(f'{v}:{b[0][k]}' for k, v in a[0].items()), differences(a, b), sep='\t')
            if args.calls:
                for tag, (_, words, targets) in zip(('base', 'new'), (a, b)):
                    for j, target in targets.items():
                        if words[j] >> 26 == 37:
                            print(tag, f'{name}+{4*j:#x}', 'BL', target or '?', file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, struct.error, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
