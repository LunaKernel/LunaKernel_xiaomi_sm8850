#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""复核 Rust Binder 的九项 AutoFDO 映射；归档只读，不执行其中的命令。"""
import argparse
from collections import Counter
import hashlib
from pathlib import Path
import re
import subprocess
import zipfile

MAP = Path(__file__).resolve().parents[1] / 'patches/rust-binder-autofdo.map'
MAP_SHA256 = 'd4d50b8c2b4b9af2afe00dca0b7e234363c12f2328548e12a074492d5cd6728a'
SOURCE = 'CsepCoEf1YMFZ_11rust_binder'
TARGET = 'CsdHjEnpvSfDr_11rust_binder'
HEADER = ('symbol', 'applied_remarks', 'entry_count')


def read_map(path=MAP):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'invalid Binder map: {path}')
    data = path.read_bytes()
    mapping = {}
    for line in data.decode('ascii').splitlines():
        match = re.fullmatch(r'name ([0-9]+)(_R\w+) ([0-9]+)(_R\w+)', line)
        if not match:
            raise ValueError(f'invalid Binder mapping: {line}')
        n, source, m, target = match.groups()
        if n != str(len(source)) or m != str(len(target)):
            raise ValueError(f'wrong symbol length: {line}')
        if source in mapping or target in mapping.values():
            raise ValueError(f'duplicate Binder mapping: {line}')
        if source.count(SOURCE) != 1 or source.replace(SOURCE, TARGET) != target:
            raise ValueError(f'unexpected Binder identity: {line}')
        mapping[source] = target
    if len(mapping) != 9 or hashlib.sha256(data).hexdigest() != MAP_SHA256:
        raise ValueError('Binder map count or SHA-256 mismatch')
    return mapping


def profile_headers(mapping, text):
    """只读 llvm-profdata 的顶层 total/head，不把内联和行记录再加一次。"""
    headers = {}
    for line in text.splitlines():
        if not line or line[0].isspace():
            continue
        match = re.fullmatch(r'(\S+):([0-9]+):([0-9]+)', line)
        if not match or match[1] in headers:
            raise ValueError(f'invalid or duplicate profile header: {line}')
        headers[match[1]] = int(match[2]), int(match[3])
    for source, target in mapping.items():
        if source not in headers or not headers[source][0] or target in headers:
            raise ValueError(f'missing, empty or ambiguous profile: {source}')
    return headers


def checked_rows(mapping, entries, remarks):
    """核对固定工具链的 LLVM YAML 文档；零权重记录计入条数，但不能单独作证。"""
    applied = Counter()
    positive = set()
    for text in remarks:
        for doc in re.split(r'^--- ', text, flags=re.M)[1:]:
            if not doc.startswith('!Analysis\n'):
                continue
            fields = re.findall(r'^(Pass|Name|Function):[ \t]*(.*)$', doc, re.M)
            if ('Pass', 'sample-profile-impl') not in fields or ('Name', 'AppliedSamples') not in fields:
                continue
            symbol = dict(fields).get('Function')
            if len(fields) != 3 or not symbol or symbol in mapping:
                raise ValueError(f'ambiguous AppliedSamples: {fields}')
            if symbol not in mapping.values():
                continue
            nums = re.findall(r'^  - NumSamples:[ \t]*(.*)$', doc, re.M)
            if (len(nums) != 1 or not re.fullmatch(r"'[0-9]+'", nums[0])
                    or not doc.rstrip().endswith('\n...') or doc.count('\n...') != 1):
                raise ValueError(f'invalid AppliedSamples: {symbol}')
            applied[symbol] += 1
            if int(nums[0][1:-1]):
                positive.add(symbol)
    rows = []
    for symbol in mapping.values():
        if symbol not in positive or entries.get(symbol, 0) <= 0:
            raise ValueError(f'missing positive AppliedSamples or entry count: {symbol}')
        rows.append((symbol, applied[symbol], entries[symbol]))
    return rows


def ir_rows(mapping, ir, remarks):
    """从本次 rustc 产物的 llvm-dis 文本及各份 remark 文本生成无表头审计行。"""
    refs = {}
    for symbol, tail in re.findall(r'^define [^@\n]*@(_R\w+)\((.*)$', ir, re.M):
        if symbol in mapping:
            raise ValueError(f'original profile symbol also defined: {symbol}')
        if symbol not in mapping.values():
            continue
        ids = re.findall(r' !prof !([0-9]+)(?= |$)', tail.partition(';')[0])
        if symbol in refs or len(ids) != 1:
            raise ValueError(f'missing or ambiguous !prof: {symbol}')
        refs[symbol] = ids[0]
    # 不同函数可共享同一个入口计数元数据节点，但每个节点只能定义一次。
    counts = {}
    for metadata in re.finditer(r'^!([0-9]+) = (.*)$', ir, re.M):
        index = metadata[1]
        if index not in refs.values():
            continue
        match = re.fullmatch(r'!\{!"function_entry_count", i64 ([0-9]+)(?:, i64 -?[0-9]+)*\}', metadata[2])
        if index in counts or not match:
            raise ValueError(f'invalid or duplicate entry metadata: !{index}')
        counts[index] = int(match[1])
    return checked_rows(mapping, {s: counts.get(i, 0) for s, i in refs.items()}, remarks)


def tsv_rows(mapping, tsv, remarks):
    """历史归档没有 IR：入口计数取自 TSV，AppliedSamples 须从原始记录逐项复算。"""
    lines = tsv.splitlines()
    if not lines or lines[0] != '\t'.join(HEADER):
        raise ValueError('invalid binder-autofdo header')
    entries, claimed = {}, {}
    for line in lines[1:]:
        match = re.fullmatch(r'(\S+)\t([0-9]+)\t([0-9]+)', line)
        if not match or match[1] not in mapping.values() or match[1] in entries:
            raise ValueError(f'invalid or duplicate binder-autofdo row: {line}')
        symbol, count, entry = match.groups()
        entries[symbol], claimed[symbol] = int(entry), int(count)
    rows = checked_rows(mapping, entries, remarks)
    for symbol, count, _ in rows:
        if claimed[symbol] != count:
            raise ValueError(f'AppliedSamples count mismatch: {symbol}')
    return rows


def verify_profile(mapping, rows, profile, llvm_profdata):
    text = subprocess.check_output([llvm_profdata, 'merge', '--sample', '--text', profile.resolve(), '-o', '-'],
                                   timeout=60, text=True)
    headers = profile_headers(mapping, text)
    # r596125 对这九项均以原始 head + 1 写入入口；改变时先复核，不能只检查非零。
    entries = {symbol: count for symbol, _, count in rows}
    for source, target in mapping.items():
        if entries.get(target) != headers[source][1] + 1:
            raise ValueError(f'Binder entry count differs from profile head + 1: {target}')
    return headers


def audit(archive, profile, llvm_profdata):
    mapping = read_map()
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()

        def read(name):
            if names.count(name) != 1:
                raise ValueError(f'missing or ambiguous archive member: {name}')
            return z.read(name).decode('utf-8')

        meta = read('autofdo-profile.current.tsv')
        if re.findall(r'^sha256\t(.*)$', meta, re.M) != [digest]:
            raise ValueError('archived profile SHA-256 mismatch')
        remarks = (read(n) for n in names if re.fullmatch(r'binder-remarks/[^/]+\.opt\.yaml', n))
        rows = tsv_rows(mapping, read('binder-autofdo.current.tsv'), remarks)
    headers = verify_profile(mapping, rows, profile, llvm_profdata)
    crate = {s: weight for s, (weight, _) in headers.items() if s.startswith('_R') and SOURCE in s}
    covered = sum(crate[s] for s in mapping)
    print(f'# map_sha256={MAP_SHA256} profile_sha256={digest}')
    print('source', 'total', 'head', 'mapped_share', *HEADER, sep='\t')
    for source, row in zip(mapping, rows):
        total, head = headers[source]
        print(source, total, head, f'{total / covered:.4%}', *row, sep='\t')
    for scope, n, weight in [('crate', len(crate), sum(crate.values())),
                             ('profile', len(headers), sum(total for total, _ in headers.values()))]:
        print(f'# {scope}: {len(mapping)}/{n} symbols, top-level weight {covered}/{weight} ({covered / weight:.5%})')
    for source in sorted(crate.keys() - mapping.keys(), key=lambda s: (-crate[s], s))[:5]:
        print(f'# unmapped\t{source}\t{crate[source]}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audit_zip', type=Path)
    parser.add_argument('profile', type=Path)
    parser.add_argument('--llvm-profdata', required=True, type=Path)
    args = parser.parse_args()
    try:
        audit(args.audit_zip, args.profile, args.llvm_profdata)
    except (ValueError, OSError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from error
