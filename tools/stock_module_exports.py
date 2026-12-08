#!/usr/bin/env python3
"""固定 OTA 模块的导出名/提供者；仅将与本次 vmlinux 的实际同名导出视为冲突。"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import sys

from release_artifacts import checked_path


IMAGES = ('boot', 'vendor_boot', 'vendor_dlkm', 'system_dlkm')
TITLE = '# Luna Kernel Xiaomi 17 stock module exports v1'
COLUMNS = '# symbol\tprovider (domain:filename; excludes built-in replacement system:rust_binder.ko)'
DIGEST = r'[0-9a-f]{64}'
SYMBOL = r'[A-Za-z_][A-Za-z0-9_]*'
PROVIDER = r'(?:vendor|system):[A-Za-z0-9_.-]+\.ko'


def render_manifest(image_hashes, export_owners):
    """提取器传入已验证的四分区摘要及已去重的符号 -> (域, 模块文件名) 集合。"""
    if set(image_hashes) != set(IMAGES) or not all(re.fullmatch(DIGEST, h) for h in image_hashes.values()):
        raise ValueError('目标 OTA 四分区摘要缺失或无效')
    lines = [TITLE, *(f'# {name}.img sha256: {image_hashes[name]}' for name in IMAGES), COLUMNS]
    if not export_owners:
        raise ValueError('目标模块导出清单为空')
    for symbol, owners in sorted(export_owners.items()):
        if not re.fullmatch(SYMBOL, symbol) or not owners:
            raise ValueError(f'无效的目标模块导出: {symbol}')
        for domain, name in sorted(owners):
            provider = f'{domain}:{name}'
            if not re.fullmatch(PROVIDER, provider) or provider == 'system:rust_binder.ko':
                raise ValueError(f'无效的目标模块提供者: {provider}')
            lines.append(f'{symbol}\t{provider}')
    return ('\n'.join(lines) + '\n').encode('ascii')


def unique_header(text, pattern, label):
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError(f'stock ABI 清单未唯一绑定 {label}')
    return matches[0]


def checked_owners(data, abi):
    # abi 的身份由调用方先行校验；其固定摘要传递给独立清单，无需两处独立维护 pin。
    digest = unique_header(abi, rf'^# stock module exports sha256: ({DIGEST})$', '目标模块导出清单')
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('目标模块导出清单 SHA-256 不匹配')
    hashes = {}
    for name in IMAGES:
        descriptor = r': bytes=[1-9][0-9]* sha256:' if name == 'system_dlkm' else ' sha256: '
        hashes[name] = unique_header(abi, rf'^# {name}\.img{descriptor}({DIGEST})$', name)
    owners = {}
    for line in data.decode('ascii').splitlines():
        if line.startswith('#'):
            continue
        symbol, provider = line.split('\t')
        domain, name = provider.split(':')
        owners.setdefault(symbol, set()).add((domain, name))
    # 重新编码确保源分区、版本、排序、列数和唯一性；不能用另一个 OTA 的清单代替。
    if render_manifest(hashes, owners) != data:
        raise ValueError('目标模块导出清单来源或规范格式不匹配')
    return owners


def check_input(root, pins):
    """只读取 checkout 中的两份清单，不依赖下载、解包或内核编译。"""
    abi = checked_path(root, pins['ANDROID17_STOCK_ABI_MANIFEST'])
    manifest = abi.with_name('xiaomi17-android17-stock-module-exports.tsv')
    if not abi.is_file() or not manifest.is_file() or manifest.is_symlink():
        raise ValueError('缺少固定 OTA 模块清单或其导出清单')
    data = abi.read_bytes()
    if hashlib.sha256(data).hexdigest() != pins['ANDROID17_STOCK_ABI_SHA256']:
        raise ValueError('Android 17 stock ABI 清单 SHA-256 不匹配')
    text = data.decode('ascii')
    lines = text.splitlines()
    headers = [
        '# Luna Kernel Xiaomi 17 Android 17 stock-common ABI evidence v5',
        '# system_dlkm.img: bytes={ANDROID17_STOCK_SYSTEM_DLKM_SIZE} sha256:{ANDROID17_STOCK_SYSTEM_DLKM_SHA256}',
        '# system_dlkm fingerprint: {ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT}',
        '# system_dlkm unique release: {ANDROID17_STOCK_SYSTEM_DLKM_RELEASE}',
        '# normalized stock modules.order: entries={ANDROID17_STOCK_MODULE_COUNT} sha256:{ANDROID17_STOCK_MODULES_ORDER_SHA256}; target module matrix is not frozen',
    ]
    for header in headers:
        expected = header.format_map(pins)
        if lines.count(expected) != 1:
            raise ValueError('stock ABI 清单未唯一绑定: ' + expected)
    row = re.compile(rf'0x[0-9a-f]{{8}}\t({SYMBOL})')
    symbols = []
    for line in lines:
        if not line or line.startswith('#'):
            continue
        match = row.fullmatch(line)
        if not match:
            raise ValueError('stock ABI 清单行格式非法')
        symbols.append(match[1])
    if (not symbols or symbols != sorted(set(symbols)) or
            str(len(symbols)) != pins['ANDROID17_STOCK_ABI_COUNT'] or
            str(len(symbols)) != pins['ANDROID17_STOCK_ABI_TUPLE_COUNT']):
        raise ValueError('stock ABI 清单数量或排序不匹配')
    checked_owners(manifest.read_bytes(), text)


def check_collisions(owners, symvers):
    # 调用方已验证五列表的格式和唯一性；模块对象不会随 Image 交付，不参与比较。
    collisions = []
    has_vmlinux = False
    for line in symvers:
        _, symbol, provider, _, _ = line.rstrip('\n').split('\t')
        if provider != 'vmlinux':
            continue
        has_vmlinux = True
        if symbol in owners:
            sources = ', '.join(f'{d}:{n}' for d, n in sorted(owners[symbol]))
            collisions.append(f'{symbol} ({sources})')
    if not has_vmlinux:
        raise ValueError('无有效 vmlinux 导出记录')
    if collisions:
        raise ValueError('vmlinux 与目标 OTA 模块导出同名: ' + '; '.join(collisions[:20]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    if sys.argv[1:2] == ['check-input']:
        parser.add_argument('--workspace', required=True, type=Path)
        root = parser.parse_args(sys.argv[2:]).workspace
        try:
            check_input(root, os.environ)
        except (OSError, ValueError, KeyError) as error:
            parser.exit(1, f'[FAIL] 固定 OTA 清单预检失败: {error}\n')
        print('[OK] 固定 OTA ABI、四分区绑定和模块导出清单预检通过')
        return
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--abi', required=True, type=Path, help='已通过固定 SHA-256 校验的 stock ABI 清单')
    parser.add_argument('--symvers', required=True, type=Path, help='本次构建规范化的完整五列表')
    args = parser.parse_args()
    try:
        for path in (args.manifest, args.abi, args.symvers):
            if not path.is_file() or path.is_symlink():
                raise ValueError(f'缺少安全的普通文件: {path}')
        owners = checked_owners(args.manifest.read_bytes(), args.abi.read_text(encoding='utf-8'))
        with args.symvers.open(encoding='ascii') as stream:
            check_collisions(owners, stream)
    except (OSError, ValueError) as error:
        parser.exit(1, f'[FAIL] {error}\n')
    print(f'[OK] 本次 vmlinux 与目标 OTA 模块的 {len(owners)} 个导出名无冲突')


if __name__ == '__main__':
    main()
