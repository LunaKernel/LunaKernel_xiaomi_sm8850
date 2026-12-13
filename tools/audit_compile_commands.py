#!/usr/bin/env python3
"""Audit Kbuild's saved compiler commands without executing them."""
import collections
import csv
import pathlib
import shlex
import re
import subprocess
import sys

from mi17_binder import TARGET as BINDER_TARGET


def stages(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|')
    lexer.whitespace_split = True
    lexer.commenters = ''
    stage = []
    for token in lexer:
        if token in (';', '&&', '||', '|'):
            if stage:
                yield stage
            stage = []
        else:
            stage.append(token)
    if stage:
        yield stage


def arguments(tokens):
    result = []
    iterator = iter(tokens)
    for token in iterator:
        if token in ('-C', '-Z'):
            token += next(iterator)
        elif token == '--codegen':
            token = '-C' + next(iterator)
        elif token.startswith('--codegen='):
            token = '-C' + token.removeprefix('--codegen=')
        elif token == '--target':
            token += '=' + next(iterator)
        result.append(token)
    return result


def last(args, prefix):
    return next((arg for arg in reversed(args) if arg.startswith(prefix)), '')


def llvm_arguments(args, tool):
    result = []
    iterator = iter(args)
    for token in iterator:
        if tool == 'rustc' and token.startswith('-Cllvm-args='):
            result.extend(shlex.split(token.removeprefix('-Cllvm-args=')))
        elif tool == 'clang' and token == '-mllvm':
            result.append(next(iterator))
        elif tool == 'clang' and token.startswith('-mllvm='):
            result.append(token.removeprefix('-mllvm='))
    return result


FAIR_CMD = 'kernel/sched/.fair.o.cmd'
F2FS_NAMEI_CMD = 'fs/f2fs/.namei.o.cmd'
PAGE_ALLOC_CMD = 'mm/.page_alloc.o.cmd'
DCACHE_CMD = 'fs/.dcache.o.cmd'
MLGO_UNITS = {'mm/.slub.o.cmd': 'mm/slub', DCACHE_CMD: 'fs/dcache',
              FAIR_CMD: 'kernel/sched/fair', F2FS_NAMEI_CMD: 'fs/f2fs/namei', PAGE_ALLOC_CMD: 'mm/page_alloc'}
MLGO_ADVISOR = '-regalloc-enable-advisor=release'
SYSCALL_CMD = 'arch/arm64/kernel/.syscall.o.cmd'
RCU_CMD = 'kernel/rcu/.tree.o.cmd'
SCHED_CMD = 'kernel/sched/.core.o.cmd'
FS_LOADERS = ('disable-ra-fsprofile-loader', 'disable-layout-fsprofile-loader')
IR_OPTIONS = ('salvage-stale-profile', *FS_LOADERS)
LSE_LAYOUT = {'mutex': {'mutex_lock': 'casa', 'mutex_unlock': 'casl'},
              'rwsem': {'down_read_trylock': 'casa', 'down_write': 'casa', 'up_read': 'ldaddl', 'up_write': 'ldaddl'},
              'lockref': {'lockref_get': 'cas', 'lockref_get_not_dead': 'cas', 'lockref_get_not_zero': 'cas',
                          'lockref_put_return': 'cas'},
              'spinlock': {'_raw_spin_trylock': 'casa', '_raw_spin_lock': 'casa', '_raw_spin_lock_irqsave': 'casa',
                           '_raw_read_lock_irqsave': 'ldadda', '_raw_read_unlock_irqrestore': 'ldaddal'}}
LSE_DIRS = {name: 'lib' if name == 'lockref' else 'kernel/locking' for name in LSE_LAYOUT}
LSE_CMDS = {name: f'{directory}/.{name}.o.cmd' for name, directory in LSE_DIRS.items()}
NOINLINE = {'rcu_read_unlock_special': (RCU_CMD, '__rcu_read_unlock'),
            'free_pcppages_bulk': (PAGE_ALLOC_CMD, 'free_unref_folios')}
OBJECT_UNITS = {**MLGO_UNITS, SYSCALL_CMD: 'arch/arm64/kernel/syscall', RCU_CMD: 'kernel/rcu/tree',
                SCHED_CMD: 'kernel/sched/core', **{cmd: f'{LSE_DIRS[name]}/{name}' for name, cmd in LSE_CMDS.items()}}
OBJECT_OUTPUTS = {unit + '.o' for unit in OBJECT_UNITS.values()}
BINDER_CMD = 'drivers/android/binder/.rust_binder_main.o.cmd'
BINDER_UNIT = 'drivers/android/binder/rust_binder_main'
THREAD_NEW = f'_RNvMs2_Nt{BINDER_TARGET}6threadNtB5_6Thread3new'
THREAD_LOOKUP = f'_RNvMs4_Nt{BINDER_TARGET}7processNtB5_7Process18get_current_thread'


def check_object_flags(mlgo, ir_options, attributes, relative, wrappers, tool, args, llvm, profile, common_llvm):
    unit = OBJECT_UNITS.get(relative)
    overrides = [flag for flag in llvm if flag.lstrip('-').partition('=')[0] in
                 ('force-attribute', 'force-remove-attribute', 'forceattrs-csv-path')]
    expected = ['-force-attribute=' + attr for attr in attributes.get((relative, tool), ())]
    if overrides != expected:
        return 'missing, duplicate or misplaced function attribute'
    merge = [arg for arg in args if arg in ('-mglobal-merge', '-mno-global-merge')]
    if (merge != (['-mno-global-merge'] if relative == DCACHE_CMD and expected else [])
            or any('global-merge' in flag.partition('=')[0] for flag in llvm)):
        return 'missing, duplicate or misplaced global merge policy'
    advisors = [flag for flag in llvm if flag.lstrip('-').partition('=')[0] in
                ('regalloc-enable-advisor', 'regalloc-enable-priority-advisor', 'enable-ml-inliner')]
    if advisors != ([MLGO_ADVISOR] if mlgo and relative in MLGO_UNITS else []):
        return 'missing, duplicate or misplaced MLGO advisor'
    if relative in ir_options or (unit and overrides):
        # Kbuild 先加 split，仅允许指定对象在其后抵消。核对完整 LLVM 参数，拒绝后加覆盖。
        split = ['-fsplit-machine-functions']
        expected = [*common_llvm, '-enable-fs-discriminator=true', '-improved-fs-discriminator=true',
                    *advisors, *overrides]
        options = ir_options.get(relative, ())
        if options and relative in (SYSCALL_CMD, LSE_CMDS['lockref']):
            split.append('-fno-split-machine-functions')
        expected.extend('-' + opt + '=true' for opt in options)
        actual = [a for a in args if a in ('-fsplit-machine-functions', '-fno-split-machine-functions')]
        if (llvm != expected or actual != split
                or '-fdebug-info-for-profiling' not in args or '-fno-debug-info-for-profiling' in args):
            if relative in LSE_CMDS.values():
                return 'invalid LSE layout flags'
            return 'invalid syscall IR profile flags' if relative == SYSCALL_CMD else 'invalid slow path flags'
    elif ('-fno-split-machine-functions' in args
          or any(flag.lstrip('-').partition('=')[0] in IR_OPTIONS for flag in llvm)):
        return 'misplaced IR profile or machine layout flags'
    if (any('align' in flag.partition('=')[0] for flag in llvm)
            or any(a.startswith(('-falign-', '-fno-align-')) and a != '-falign-functions=4' for a in args)):
        return 'unexpected alignment flags'
    if not unit:
        if any(a == '-o' and b in OBJECT_OUTPUTS for a, b in zip(args, args[1:])):
            return 'misplaced object output'
        return
    # 由固定 common 的 Profile 反推源文件，不能仅接受相同路径后缀。
    common = profile.removesuffix('/gki/aarch64/afdo/kernel.afdo')
    source = f'{common}/{unit}.c'
    if (common == profile or tool != 'clang'
            or [pathlib.PurePosixPath(w).name for w in wrappers] not in ([], ['ccache'])
            or args[-4:] != ['-c', '-o', unit + '.o', source]
            or args.count('-c') != 1 or args.count('-o') != 1
            or [a for a in args if a.endswith(('.c', '.S', '.bc', '.o'))] != [unit + '.o', source]
            or [a for a in args if a.startswith('--target=')] != ['--target=aarch64-linux-gnu']
            or [a for a in args if a.startswith('-O')] != ['-O2']
            or [a for a in args if a.startswith('-fprofile-sample-use=')] != ['-fprofile-sample-use=' + profile]
            or '-mgeneral-regs-only' not in args or '-mno-general-regs-only' in args
            or any(a.startswith(('@', '-Xclang', '-flto', '-emit-llvm', '-DMODULE', '-fno-profile-sample-use',
                                 '-fno-inline'))
                   for a in args)):
        return 'invalid C producer'


def audit_noinline(root, toolchain, name):
    # LLVM 遇到未匹配的函数名不报错。核对指定调用者的直接调用，不能仅凭同名符号放行。
    cmd, caller = NOINLINE[name]
    unit = OBJECT_UNITS[cmd]
    text = subprocess.check_output([pathlib.Path(toolchain) / 'bin/llvm-objdump', '-dr',
                                    '--disassemble-symbols=' + caller, root / (unit + '.o')],
                                   text=True, timeout=30)
    targets = re.findall(r'^\s*[0-9a-f]+:\s+R_AARCH64_CALL26[ \t]+(\S+)[ \t]*$', text, re.M)
    symbols = {prefix + name for prefix in ('', '.text.', '.text.hot.', '.text.unlikely.')}
    if (re.findall(r'^[0-9a-f]+ <([^>]+)>:$', text, re.M) != [caller]
            or sum(target in symbols for target in targets) != 1):
        raise SystemExit(f'{unit}.o: expected one direct call from {caller} to {name}')


def audit_lse_layout(root, toolchain, name):
    # alternatives 会把跳往 LL/SC 的 b 替换为 nop。常规路径不能再跳到独立的 LSE 块。
    obj = OBJECT_UNITS[LSE_CMDS[name]] + '.o'
    targets = LSE_LAYOUT[name]
    text = subprocess.check_output([pathlib.Path(toolchain) / 'bin/llvm-objdump', '-d',
                                    '--disassemble-symbols=' + ','.join(targets), root / obj], text=True, timeout=30)
    parts = re.split(r'^[0-9a-f]+ <([^>]+)>:$', text, flags=re.M)
    if sorted(parts[1::2]) != sorted(targets):
        raise SystemExit(f'{obj}: unexpected LSE layout symbols')
    for symbol, body in zip(parts[1::2], parts[2::2]):
        insns = re.findall(r'^\s*([0-9a-f]+):\s+[0-9a-f]{8}\s+([\w.]+)(?:[ \t]+0x([0-9a-f]+))?', body, re.M)
        ops = [op for _, op, _ in insns]
        atom = targets[symbol]
        load = 'ldaxr' if atom in ('casa', 'ldadda') else 'ldxr'
        store = 'stxr' if atom in ('cas', 'casa', 'ldadda') else 'stlxr'
        ret = 'ret' if symbol == 'lockref_put_return' else 'retaa'
        end = ops.index(ret) if ret in ops else 0
        fast = ops[:end]
        # 只认这条 b 的实际目标到下一次无条件跳转，不能借用其他慢路的原子指令。
        target = insns[fast.index('b')][2] if 'b' in fast else ''
        start = next((i for i, (pc, _, _) in enumerate(insns) if i > end and pc == target), len(ops))
        fallback = ops[start:]
        if 'b' in fallback:
            fallback = fallback[:fallback.index('b')]
        if (fast.count('b') != 1 or fast.count(atom) != 1 or fast.index('b') > fast.index(atom)
                or load not in fallback or store not in fallback or fallback.index(load) > fallback.index(store)):
            raise SystemExit(f'{obj}: expected LSE fall-through and LL/SC fallback in {symbol}')


def audit_compact(root, toolchain, cmd, name, frame, required_calls):
    # 只核对本策略依赖的帧和调用边，不固定指令地址或整个函数的字节。
    obj = OBJECT_UNITS[cmd] + '.o'
    text = subprocess.check_output([pathlib.Path(toolchain) / 'bin/llvm-objdump', '-tdr', '--no-print-imm-hex',
                                    '--disassemble-symbols=' + name, root / obj], text=True, timeout=30)
    frames = re.findall(r'\bstp\s+x29, x30, \[sp, #-(\d+)\]!', text)
    frames += re.findall(r'\bsub\s+sp, sp, #(\d+)\b', text)
    calls = re.findall(r'^\s*[0-9a-f]+:\s+R_AARCH64_CALL26[ \t]+(\S+)[ \t]*$', text, re.M)
    if (re.findall(r'^[0-9a-f]+ <([^>]+)>:$', text, re.M) != [name] or frames != [str(frame)]
            or any(calls.count(target) != 1 for target in required_calls)
            or (cmd == DCACHE_CMD and '__preempt_count_dec_and_test' in text)):
        raise SystemExit(f'{obj}: expected compact {name} with {frame}-byte frame and calls to {required_calls}')


def audit_thread_creation(root, toolchain):
    # rustc 的函数属性须经过 llvm-link 和 Clang 后仍生效。多个函数共用一个冷段，
    # 所以 CALL26 的目标可能是节名加偏移；不能仅凭跳入冷段判定命中。
    text = subprocess.check_output([pathlib.Path(toolchain) / 'bin/llvm-objdump', '-tdr',
                                    '--disassemble-symbols=' + THREAD_LOOKUP, root / (BINDER_UNIT + '.o')],
                                   text=True, timeout=30)
    offsets = re.findall(r'^([0-9a-f]+)\s+l\s+F\s+\.text\.unlikely\.\s+[0-9a-f]+ ' + THREAD_NEW + '$', text, re.M)
    if len(offsets) != 1:
        raise ValueError('missing or ambiguous cold Binder Thread::new')
    offset = int(offsets[0], 16)
    target = '.text.unlikely.' + (f'+{offset:#x}' if offset else '')
    calls = re.findall(r'^\s*[0-9a-f]+:\s+R_AARCH64_CALL26[ \t]+(\S+)[ \t]*$', text, re.M)
    if (re.findall(r'^[0-9a-f]+ <([^>]+)>:$', text, re.M) != [THREAD_LOOKUP]
            or sum(name in (THREAD_NEW, target) for name in calls) != 1):
        raise ValueError('expected one direct Binder thread creation call')


def check_binder_stage(enabled, relative, kind, wrappers, args, llvm, audit_dir):
    options = [a.lstrip('-').partition('=')[0] for a in llvm]
    remaps = [a for a, key in zip(llvm, options) if key == 'sample-profile-remapping-file']
    remarks = [a for a in args if a.startswith(('-Cremark=', '-Zremark-dir='))]
    if not enabled:
        if remaps or (relative == BINDER_CMD and remarks):
            return 'unexpected Binder remap or remarks while disabled'
        return
    if 'sample-profile-file' in options or any(a.startswith(('-fprofile-remapping-file', '-fno-profile-sample-use'))
                                               for a in args):
        return 'unexpected profile override'
    samples = [a for a in args if a.startswith(('-Zprofile-sample-use=', '-fprofile-sample-use='))]
    if kind == 'clang-bitcode' and samples:
        return 'duplicate AutoFDO on linked bitcode'
    if relative == BINDER_CMD and kind == 'rustc':
        from mi17_binder import MAP
        if (remaps != ['-sample-profile-remapping-file=' + MAP.as_posix()]
                or remarks != ['-Cremark=sample-profile-impl', '-Zremark-dir=' + (audit_dir / 'binder-remarks').as_posix()]):
            return 'missing or ambiguous Binder remap or remarks'
        if (any(not re.fullmatch(r'\w+=.*', w) for w in wrappers) or len(samples) != 1
                or [a for a in args if a.startswith('--emit=llvm-bc')] != ['--emit=llvm-bc=' + BINDER_UNIT + '.bc']
                or [a for a in args if a.endswith('.rs')] != [args[-1]]
                or not pathlib.PurePosixPath(args[-1]).match(BINDER_UNIT + '.rs')):
            return 'invalid Binder rustc producer'
    elif remaps or remarks:
        return 'misplaced Binder remap or remarks'
    elif relative == BINDER_CMD and kind == 'clang-bitcode':
        if ([pathlib.PurePosixPath(w).name for w in wrappers] not in ([], ['ccache'])
                or args[-4:] != ['-c', BINDER_UNIT + '.m.bc', '-o', BINDER_UNIT + '.o']
                or '-mgeneral-regs-only' not in args or '-mno-general-regs-only' in args):
            return 'invalid Binder bitcode consumer'


def audit_binder(root, toolchain, profile, audit_dir):
    import mi17_binder as binder
    mapping = binder.read_map()
    tools = pathlib.Path(toolchain) / 'bin'
    ir = subprocess.check_output([tools / 'llvm-dis', root / (BINDER_UNIT + '.bc'), '-o', '-'],
                                 timeout=60, text=True)
    directory = audit_dir / 'binder-remarks'
    files = sorted(directory.glob('*.opt.yaml'))
    if directory.is_symlink() or any(p.is_symlink() or not p.is_file() for p in files):
        raise ValueError('invalid Binder remark path')
    rows = binder.ir_rows(mapping, ir, (p.read_text(encoding='utf-8') for p in files))
    binder.verify_profile(mapping, rows, pathlib.Path(profile), tools / 'llvm-profdata')
    with (audit_dir / 'binder-autofdo.current.tsv').open('w') as stream:
        writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
        writer.writerow(binder.HEADER)
        writer.writerows(rows)


def audit_bitcode(root, toolchain, tune, report):
    rows = []
    for relative in ('rust/helpers/helpers.bc', 'rust/kernel.bc', 'rust/kernel.m.bc'):
        ir = subprocess.check_output([str(pathlib.Path(toolchain) / 'bin/llvm-dis'),
                                      str(root / relative), '-o', '-'], text=True)
        attrs = dict(re.findall(r'^attributes #(\d+) = \{(.*)\}$', ir, re.M))
        definitions = re.findall(r'^define .*?#(\d+)\b', ir, re.M)
        if not definitions:
            raise SystemExit(relative + ': no attributed function definitions')
        for index in sorted(set(definitions), key=int):
            attribute = attrs[index]
            models = re.findall(r'"tune-cpu"="([^"]+)"', attribute)
            if models != [tune]:
                raise SystemExit(relative + ': missing effective LLVM tune-cpu')
            features = re.search(r'"target-features"="([^"]+)"', attribute)
            if not features:
                raise SystemExit(relative + ': missing LLVM target-features')
            effective = {flag[1:]: flag[0] for flag in features[1].split(',')}
            if any(effective.get(feature) != '-' for feature in ('neon', 'fp-armv8', 'sve')):
                raise SystemExit(relative + ': FP/NEON/SVE enabled in ordinary kernel bitcode')
            if effective.get('strict-align') == '+':
                raise SystemExit(relative + ': strict-align retained in ordinary kernel bitcode')
            if relative == 'rust/kernel.bc' and effective.get('strict-align') != '-':
                raise SystemExit(relative + ': missing effective Rust -strict-align')
            # Clang and Rust handle SME dependencies differently. Record its
            # effective state; do not rewrite the compiler's attributes.
            rows.append([relative, index, models[0], effective.get('sme', 'unset'), features[1]])
    with pathlib.Path(report).open('w') as stream:
        writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
        writer.writerow(['bitcode', 'attributes', 'tune', 'sme', 'target_features'])
        writer.writerows(rows)


def main():
    (root, profile, c_arch, tune, rust_features, report,
     toolchain, layout_flags, core_threads, autofdo_flags) = sys.argv[1:11]
    scope = sys.argv[11:]
    noinline = []
    while scope and scope[-1].startswith('--noinline='):
        name = scope.pop().partition('=')[2]
        if name not in NOINLINE or name in noinline:
            raise SystemExit('unknown or duplicate noinline function')
        noinline.append(name)
    lse = set()
    while scope and scope[-1].startswith('--lse-layout='):
        name = scope.pop().partition('=')[2]
        if name not in LSE_LAYOUT or name in lse:
            raise SystemExit('unknown or duplicate LSE layout object')
        lse.add(name)
    migrate = scope[-1:] == ['--migrate-compact']
    if migrate:
        scope.pop()
    dput = scope[-1:] == ['--dput-compact']
    if dput:
        scope.pop()
    syscall = scope[-1:] == ['--syscall-ir-profile']
    if syscall:
        scope.pop()
    page_alloc = scope[-1:] == ['--page-alloc-mlgo']
    if page_alloc:
        if 'free_pcppages_bulk' not in noinline:
            raise SystemExit('page allocator MLGO requires separate PCP drain')
        scope.pop()
    f2fs_namei = scope[-1:] == ['--f2fs-namei-mlgo']
    if f2fs_namei:
        scope.pop()
    fair = scope[-1:] == ['--fair-mlgo']
    if noinline and not fair:
        raise SystemExit('noinline requires fair MLGO')
    if syscall and not fair:
        raise SystemExit('syscall IR profile requires fair MLGO')
    if dput and not fair:
        raise SystemExit('compact dput requires fair MLGO')
    if migrate and not fair:
        raise SystemExit('compact migrate_enable requires fair MLGO')
    if lse and not fair:
        raise SystemExit('LSE layout requires fair MLGO')
    if f2fs_namei and not fair:
        raise SystemExit('F2FS namei MLGO requires fair MLGO')
    if fair:
        scope.pop()
    mlgo = scope[-1:] == ['--slub-dcache-mlgo']
    if fair and not mlgo:
        raise SystemExit('fair MLGO requires SLUB/dcache MLGO')
    if mlgo:
        scope.pop()
    thread_cold = scope[-1:] == ['--binder-thread-cold']
    if thread_cold:
        scope.pop()
    binder = scope[-1:] == ['--binder-remap']
    if thread_cold and not binder:
        raise SystemExit('cold thread creation requires Binder remap')
    if mlgo and not binder:
        raise SystemExit('SLUB/dcache MLGO requires Binder remap')
    if binder:
        scope.pop()
    if scope not in ([], ['--preflight']):
        raise SystemExit('unexpected compiler audit scope')
    root = pathlib.Path(root)
    audit_dir = pathlib.Path(report).parent
    expected_layout = shlex.split(layout_flags)
    expected_autofdo = shlex.split(autofdo_flags)
    common_llvm = expected_layout + expected_autofdo
    ir_options = {SYSCALL_CMD: IR_OPTIONS if syscall else ()}
    ir_options.update({cmd: FS_LOADERS if name in lse else () for name, cmd in LSE_CMDS.items()})
    attributes = collections.defaultdict(list)
    for name in reversed(noinline):
        cmd, _ = NOINLINE[name]
        attributes[cmd, 'clang'].append(name + ':noinline')
    if thread_cold:
        attributes[BINDER_CMD, 'rustc'] = [THREAD_NEW + ':cold']
    if dput:
        attributes[DCACHE_CMD, 'clang'] = ['dput:minsize', '__preempt_count_dec_and_test:alwaysinline']
    if migrate:
        attributes[SCHED_CMD, 'clang'] = ['migrate_enable:optsize']
    rows, issues = [], []
    counts = collections.Counter()
    required = {
        ('mm/.filemap.o.cmd', 'clang-c'),
        ('fs/f2fs/.node.o.cmd', 'clang-c'),
        ('rust/helpers/.helpers.bc.cmd', 'clang-c'),
        ('rust/.core.o.cmd', 'rustc'),
        ('rust/.kernel.o.cmd', 'rustc'),
        ('rust/.kernel.o.cmd', 'clang-bitcode'),
    }
    required.update((path, 'clang-c') for path in OBJECT_UNITS)
    # Fixed Kbuild paths deliberately compiled without AutoFDO. Bitcode has
    # already received the profile in its Rust/C producer, before llvm-link.
    no_profile_dirs = ('arch/arm64/kernel/pi/', 'arch/arm64/kernel/vdso/',
                       'arch/arm64/kvm/hyp/', 'drivers/firmware/efi/libstub/')
    no_profile_files = {'..vmlinux.export.o.cmd', 'init/.version-timestamp.o.cmd',
                        'scripts/mod/.empty.o.cmd'}
    # Preflight has rebuilt only these producers. Other saved commands still
    # describe the previous build and are audited after Image/modules finish.
    early_c = 'arch/arm64/kernel/pi/.map_range.o.cmd'
    if scope:
        paths = {root / path for path, _ in required}
    else:
        required.add((early_c, 'clang-c'))
        if binder:
            required.update({(BINDER_CMD, 'rustc'), (BINDER_CMD, 'clang-bitcode')})
        paths = root.rglob('.*.cmd')
    for path in sorted(paths):
        relative = path.relative_to(root).as_posix()
        for line in path.read_text(errors='replace').splitlines():
            if not line.startswith(('savedcmd_', 'cmd_')) or ' := ' not in line:
                continue
            key, command = line.split(' := ', 1)
            unit = BINDER_UNIT if relative == BINDER_CMD else OBJECT_UNITS.get(relative)
            if unit and key.split('_', 1)[1] != unit + '.o':
                issues.append(relative + ': mismatched saved target')
            for tokens in stages(command):
                compiler = next((i for i, token in enumerate(tokens)
                                 if pathlib.Path(token).name in ('clang', 'rustc')), None)
                if compiler is None:
                    continue
                tool = pathlib.Path(tokens[compiler]).name
                args = arguments(tokens[compiler + 1:])
                target = last(args, '--target=').removeprefix('--target=') or 'host'
                source = next((arg for arg in args if arg.endswith(('.c', '.S', '.bc', '.rs'))), '')
                llvm = llvm_arguments(args, tool)
                enabled = {FAIR_CMD: fair, F2FS_NAMEI_CMD: f2fs_namei, PAGE_ALLOC_CMD: page_alloc}.get(relative, mlgo)
                issue = check_object_flags(enabled, ir_options, attributes, relative, tokens[:compiler],
                                           tool, args, llvm, profile, common_llvm)
                if issue:
                    issues.append(relative + ': ' + issue)
                if relative in OBJECT_UNITS and (relative, 'clang-c') not in required:
                    issues.append(relative + ': duplicate C compiler stage')
                if tool == 'clang' and '-c' not in args and '-emit-llvm' not in args:
                    continue
                kind = 'rustc' if tool == 'rustc' else ('clang-asm' if source.endswith('.S')
                        else 'clang-bitcode' if source.endswith('.bc') else 'clang-c')
                arm64 = target.startswith('aarch64')
                if relative == 'drivers/kernelsu/preinit/.runner.elf.cmd':
                    if (tool != 'clang' or not arm64
                            or not source.endswith('/drivers/kernelsu/preinit/runner/runner.c')
                            or '-ffreestanding' not in args):
                        issues.append(relative + ': invalid userspace preinit runner producer')
                    kind = 'clang-userspace'
                counts[(kind, 'arm64' if arm64 else target)] += 1
                isa = last(args, '-Ctarget-feature=' if tool == 'rustc' else '-march=')
                model = last(args, '-Ztune-cpu=' if tool == 'rustc' else '-mtune=')
                sample = last(args, '-Zprofile-sample-use=' if tool == 'rustc' else '-fprofile-sample-use=')
                issue = check_binder_stage(binder, relative, kind, tokens[:compiler], args, llvm, audit_dir)
                if issue:
                    issues.append(relative + ': ' + issue)
                if binder and relative == BINDER_CMD and (relative, kind) not in required:
                    issues.append(relative + ': unexpected or duplicate Binder compiler stage: ' + kind)
                layout = [last(llvm, prefix) for prefix in
                          ('-enable-ext-tsp-block-placement=', '-ext-tsp-apply-without-profile=')]
                autofdo = next((arg for arg in reversed(llvm) if arg.lstrip('-').partition('=')[0]
                                == 'sample-profile-even-flow-distribution'), '')
                threads = last(args, '-Zthreads=') if tool == 'rustc' else ''
                if arm64 and kind not in ('clang-asm', 'clang-userspace'):
                    expected = [('-Ctarget-cpu=', 'generic'), ('-Ztune-cpu=', tune),
                                ('-Ctarget-feature=', rust_features)] if tool == 'rustc' else [
                                ('-march=', c_arch), ('-mtune=', tune)]
                    for prefix, value in expected:
                        if last(args, prefix) != prefix + value:
                            issues.append(relative + ': missing or overridden ' + prefix + value)
                    if tool == 'rustc' and rust_features.split(',')[-1] != '-neon':
                        issues.append(relative + ': missing final -neon')
                    if tool == 'rustc' and target != 'aarch64-unknown-none-softfloat':
                        issues.append(relative + ': missing softfloat ABI')
                    if tool == 'clang' and last(args, '-mcpu='):
                        issues.append(relative + ': unexpected -mcpu')
                    if layout != expected_layout:
                        issues.append(relative + ': missing or overridden profile-only ExtTSP flags')
                    if [autofdo] != expected_autofdo:
                        issues.append(relative + ': missing or overridden AutoFDO inference flags')
                    if tool == 'rustc':
                        expected_threads = ('-Zthreads=' + core_threads
                                            if relative == 'rust/.core.o.cmd' else '')
                        if threads != expected_threads:
                            issues.append(relative + ': incorrect core-only frontend parallelism')
                        if last(args, '-Ccodegen-units=') != '-Ccodegen-units=1':
                            issues.append(relative + ': codegen-units must remain 1')
                    if relative == early_c and kind == 'clang-c':
                        output = next((args[i + 1] for i in reversed(range(len(args) - 1))
                                       if args[i] == '-o'), '')
                        wrappers = [pathlib.PurePosixPath(token).name for token in tokens[:compiler]]
                        if (wrappers not in ([], ['ccache']) or '-c' not in args
                                or not pathlib.PurePosixPath(source).match('arch/arm64/kernel/pi/map_range.c')
                                or not pathlib.PurePosixPath(output).match('arch/arm64/kernel/pi/map_range.o')):
                            issues.append(relative + ': missing actual early boot C producer')
                        alignment = next((arg for arg in reversed(args) if arg in
                                          ('-mstrict-align', '-mno-strict-align',
                                           '-munaligned-access', '-mno-unaligned-access')), '')
                        if alignment not in ('-mstrict-align', '-mno-unaligned-access'):
                            issues.append(relative + ': early boot strict alignment lost')
                    skip_profile = (kind == 'clang-bitcode' or relative in no_profile_files
                                    or relative.startswith(no_profile_dirs))
                    prefix = '-Zprofile-sample-use=' if tool == 'rustc' else '-fprofile-sample-use='
                    if (sample or not skip_profile) and sample != prefix + profile:
                        issues.append(relative + ': missing or overridden AutoFDO profile')
                    required.discard((relative, kind))
                    if (relative, kind) in {('mm/.filemap.o.cmd', 'clang-c'),
                                           ('fs/f2fs/.node.o.cmd', 'clang-c'),
                                           ('rust/helpers/.helpers.bc.cmd', 'clang-c'),
                                           ('rust/.kernel.o.cmd', 'clang-bitcode')}:
                        if '-mgeneral-regs-only' not in args or '-mno-general-regs-only' in args:
                            issues.append(relative + ': missing GPR restriction')
                elif (model or isa in ('-march=' + c_arch, '-Ctarget-feature=' + rust_features)
                      or any(layout) or autofdo or threads):
                    issues.append(relative + ': SM8850 flags leaked into ' + target + '/' + kind)
                rows.append([relative, kind, target, source, isa, model, sample,
                             str('-mgeneral-regs-only' in args), *layout, autofdo,
                             threads, shlex.join(tokens)])
    issues += ['missing required compiler stage: ' + path + '/' + kind
               for path, kind in sorted(required)]
    with pathlib.Path(report).open('w') as stream:
        writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
        writer.writerow(['object', 'stage', 'target', 'source', 'effective_isa',
                         'effective_tune', 'profile', 'gpr_only', 'exttsp',
                         'exttsp_without_profile', 'autofdo_even_flow_distribution',
                         'frontend_threads', 'command'])
        writer.writerows(rows)
    for (kind, target), count in sorted(counts.items()):
        print(kind, target, count)
    if issues:
        raise SystemExit('\n'.join(issues))
    for name in noinline:
        audit_noinline(root, toolchain, name)
    if dput:
        audit_compact(root, toolchain, DCACHE_CMD, 'dput', 48, ('lockref_put_return', 'lockref_mark_dead'))
    if migrate:
        audit_compact(root, toolchain, SCHED_CMD, 'migrate_enable', 64, ('__set_cpus_allowed_ptr', 'preempt_schedule'))
    for name in sorted(lse):
        audit_lse_layout(root, toolchain, name)
    if binder and not scope:
        try:
            audit_binder(root, toolchain, profile, audit_dir)
            if thread_cold:
                audit_thread_creation(root, toolchain)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            raise SystemExit('Binder AutoFDO audit failed: ' + str(exc)) from exc
    audit_bitcode(root, toolchain, tune,
                  pathlib.Path(report).with_name('llvm-target-attributes.current.tsv'))


if __name__ == '__main__':
    main()
