#!/usr/bin/env bash
# CI 只编排已有构建入口，pin 与目标参数仍由项目脚本解释。
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "${ROOT}"
export PYTHONDONTWRITEBYTECODE=1
set -a
. "${ROOT}/.env"
set +a

fail() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }

validate_fixed_dependencies() {
    local key
    local pins=(BACKPORT_BUNDLE_MANIFEST_SHA256 BACKPORT_BUNDLE_SHA256 BACKPORT_BUNDLE_URL
        CI_TOOLCHAIN_BUNDLE_SHA256 CI_TOOLCHAIN_BUNDLE_URL)
    for key in "${pins[@]}"; do
        [[ -n "${!key:-}" ]] || fail "固定依赖 pin 不完整: ${key}"
    done
    for key in BACKPORT_BUNDLE_MANIFEST_SHA256 BACKPORT_BUNDLE_SHA256 \
        CI_TOOLCHAIN_BUNDLE_SHA256 CI_TOOLCHAIN_TREE_SHA256; do
        [[ "${!key:-}" =~ ^[0-9a-f]{64}$ ]] || fail "固定依赖摘要无效: ${key}"
    done
}

cache_paths() {
    local path
    validate_fixed_dependencies
    [[ "${COMMON_SOURCE_DIR}" =~ ^sources/aosp_common_6\.12\.92_kmi6_2026-09_r([1-9][0-9]*)$ ]] || \
        fail "common 缓存路径不在固定范围: ${COMMON_SOURCE_DIR}"
    if [[ -n "${COMMON_BRANCH:-}" ]]; then
        [[ "${COMMON_BRANCH}" == "android16-6.12-2026-09_r${BASH_REMATCH[1]}" ]] || \
            fail "common 缓存路径与固定标签不符: ${COMMON_SOURCE_DIR}"
    fi
    [[ "${COMMON_COMMIT}" =~ ^[0-9a-f]{40}$ ]] || fail 'common 缓存缺少固定提交'
    printf '%s\t%s\n' common "${COMMON_SOURCE_DIR}"
    [[ "${CI_TOOLCHAIN_NAME:-}" =~ ^ci-sm8850-[A-Za-z0-9._-]+$ ]] || fail '工具链缓存目录名无效'
    path="${BUILD_ENVIRONMENT_DIR:?缺少工具链安装根目录 pin}"
    [[ "${path}" =~ ^work/([A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$ ]] || fail '工具链缓存路径必须位于 work 内'
    case "/${path}/" in
        */./*|*/../*) fail '工具链缓存路径不允许相对跳转' ;;
    esac
    printf '%s\t%s\n' \
        backports "work/cache/dependencies/backports-${BACKPORT_BUNDLE_MANIFEST_SHA256}" \
        toolchain "${path}/toolchain/${CI_TOOLCHAIN_NAME}"
}

# Actions 只恢复两个常规打包下载，不恢复工具目录；恢复后再核对路径，内容由 init 验证。
packing_cache_paths() {
    python3 - <<'PY'
import os
import re
import sys
from pathlib import Path
sys.path.insert(0, 'tools')
from release_artifacts import checked_path

def pin(key, pattern):
    value = os.environ[key]
    if not re.fullmatch(pattern, value):
        raise SystemExit('打包缓存 pin 无效: ' + key)
    return value

tools = pin('BUILD_ENVIRONMENT_DIR', r'work/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+')
version = pin('MAGISK_VERSION', r'[0-9]+(?:\.[0-9]+)*')
commit = pin('AK3_ARM64_TOOLS_COMMIT', r'[0-9a-f]{40}')
for key in ('MAGISK_APK_SHA256', 'AK3_BUSYBOX_SHA256'):
    pin(key, r'[0-9a-f]{64}')
for relative in (f'{tools}/magisk/v{version}/Magisk-v{version}.apk',
                 f'{tools}/anykernel3/{commit}/busybox-arm64'):
    path = checked_path(Path.cwd(), relative)
    if path.exists() and not path.is_file():
        raise SystemExit('打包缓存不是普通文件: ' + relative)
    print(relative)
PY
}

check_input() {
    python3 "${ROOT}/tools/ci_dependencies.py" check-input-pins --workspace "${ROOT}"
    python3 "${ROOT}/tools/stock_module_exports.py" check-input --workspace "${ROOT}"
}

require_run() {
    [[ "${GITHUB_ACTIONS:-}" == true ]] || fail '完整构建只接受 GitHub Actions 任务'
    python3 "${ROOT}/tools/ci/build_ref.py"
    [[ "${GITHUB_EVENT_NAME:-}" == workflow_dispatch ]] || fail '完整构建必须手动触发'
    [[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]] || fail '缺少运行身份'
    [[ "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ ]] || fail '项目提交格式错误'
    [[ "$(git rev-parse HEAD)" == "${GITHUB_SHA}" ]] || fail '检出提交与触发提交不一致'
    [[ -z "$(git status --porcelain --untracked-files=normal)" ]] || fail '项目工作区不干净'
}

metadata() {
    require_run
    check_input
    local build_id checkout_gc paths packing name path toolchain_key
    paths="$(cache_paths)"
    toolchain_key="$(python3 "${ROOT}/tools/ci_dependencies.py" toolchain-cache-key --workspace "${ROOT}")"
    packing="$(packing_cache_paths)"
    # checkout 关闭自动 gc；只移除已知附加项，不扩大项目 Git 配置白名单。
    checkout_gc="$(git config --local --get-all gc.auto || true)"
    if [[ -n "${checkout_gc}" ]]; then
        [[ "${checkout_gc}" == 0 ]] || fail 'checkout gc.auto 配置不符合预期'
        git config --local --unset-all gc.auto
    fi
    build_id="luna-xiaomi17-g${GITHUB_SHA:0:8}-$(TZ=Asia/Shanghai date +%Y%m%d-%H%M)"
    {
        printf 'LUNA_PROJECT_COMMIT=%s\nLUNA_BUILD_ID=%s\n' "${GITHUB_SHA}" "${build_id}"
        printf 'CI_BUILD_DEADLINE=%s\n' "$(( $(date +%s) + 330 * 60 ))"
        printf 'CI_RUN_DIR=work/tmp/ci-%s-%s\n' "${GITHUB_RUN_ID}" "${GITHUB_RUN_ATTEMPT}"
    } >> "${GITHUB_ENV:?}"
    printf 'project_commit=%s\nbuild_id=%s\n' "${GITHUB_SHA}" "${build_id}" >> "${GITHUB_OUTPUT:?}"
    python3 - "${packing}" <<'PY' >> "${GITHUB_OUTPUT}"
import hashlib
import os
import sys

def identity(keys):
    return hashlib.sha256('\0'.join(key + '=' + os.environ[key] for key in keys).encode()).hexdigest()

compiler = identity(('CI_TOOLCHAIN_TREE_SHA256',
                     'SM8850_C_ARCH', 'SM8850_TUNE_CPU', 'AOSP_AUTOFDO_PROFILE_SHA256'))
ccache_prefix = 'luna-ccache-v1-ubuntu24-x64-' + compiler
print('ccache_prefix=' + ccache_prefix)
print('ccache_key=' + ccache_prefix + '-commit-' + os.environ['GITHUB_SHA'])

# 仅缓存日常构建会消费且由 init 验证摘要的确切文件，不缓存父目录或提取工具。
download_paths = [
    *sys.argv[1].splitlines(),
    'work/cache/downloads/ci-dependencies/' + os.environ['AK3_TEMPLATE_SHA256'] + '.tar',
    os.environ['ANDROID17_STOCK_SYSTEM_DLKM_IMAGE'],
]
download_keys = ('MAGISK_VERSION', 'MAGISK_APK_SHA256', 'AK3_ARM64_TOOLS_COMMIT', 'AK3_BUSYBOX_SHA256',
                 'BUILD_ENVIRONMENT_DIR', 'AK3_TEMPLATE_SHA256', 'ANDROID17_STOCK_SYSTEM_DLKM_SHA256',
                 'ANDROID17_STOCK_SYSTEM_DLKM_IMAGE')
print('downloads_key=luna-downloads-v3-' + identity(download_keys))
print('downloads_paths<<paths', *download_paths, 'paths', sep='\n')
print('manager_key=luna-manager-v1-' + os.environ['KSU_MANAGER_APK_SHA256'])

# common 的缓存格式与内容身份独立于 init 调度，恢复后仍由 init 验证干净树。
print('common_key=luna-common-v2-ubuntu24-x64-' + identity(('COMMON_REPO', 'COMMON_COMMIT')))
# 只使用精确 key；归档下载缓存与解包内容/安装树缓存分别按内容标识。
print('backports_key=luna-backports-v1-ubuntu24-x64-' + os.environ['BACKPORT_BUNDLE_MANIFEST_SHA256'])
PY
    printf 'toolchain_key=%s\n' "${toolchain_key}" >> "${GITHUB_OUTPUT}"
    [[ "${KSU_MANAGER_COMMIT}" =~ ^[0-9a-f]{40}$ &&
       "${KSU_MANAGER_APK_NAME}" =~ ^KernelSU_[A-Za-z0-9.+-]+_[0-9]+-release\.apk$ ]] || fail 'Manager 缓存路径 pin 无效'
    printf 'manager_path=work/cache/ksu-manager/%s/%s\n' "${KSU_MANAGER_COMMIT}" "${KSU_MANAGER_APK_NAME}" >> "${GITHUB_OUTPUT}"
    while IFS=$'\t' read -r name path; do
        printf '%s_path=%s\n' "${name}" "${path}" >> "${GITHUB_OUTPUT}"
    done <<< "${paths}"
}

publish_verified_caches() {
    # 单个进程处理标记与资格；由子进程的实际退出码判定，不依赖条件上下文中的 Bash errexit。
    python3 - "$1" "$2" <<'PY'
import os
from pathlib import Path
import subprocess
import sys
sys.path.insert(0, 'tools')
from ci_dependencies import local_path, sha256
from release_artifacts import checked_path

root = Path.cwd()
env = os.environ
ready = Path(env['LUNA_CI_CACHE_READY_DIR'])
dirs = dict(line.split('\t') for line in sys.argv[1].splitlines())
hard_failure = False
for name in (*dirs, 'manager', 'downloads'):
    marker = ready / name
    if marker.is_symlink() or not marker.is_file():
        continue
    # 保留已有的已验来源路径检查；命中只豁免后面的保存扫描，不证明来源安全。
    if name in dirs:
        try:
            if not checked_path(root, dirs[name]).is_dir():
                raise ValueError('已验证来源缓存目录缺失: ' + dirs[name])
        except (ValueError, OSError) as error:
            print('[FAIL]', error, file=sys.stderr)
            hard_failure = True
            continue
    if env.get('CI_' + name.upper() + '_HIT') == 'true':
        continue
    save = 'true'
    try:
        # 只对准备保存的组件确认全部成员仍在；不重复 init 的内容验证。
        members = []
        if name == 'toolchain':
            members = [dirs[name] + '.provenance.json']
        elif name == 'manager':
            members = ['work/cache/ksu-manager/' + env['KSU_MANAGER_COMMIT'] + '/' + env['KSU_MANAGER_APK_NAME']]
        elif name == 'downloads':
            archive = 'work/cache/downloads/ci-dependencies/' + env['AK3_TEMPLATE_SHA256'] + '.tar'
            members = [*sys.argv[2].splitlines(), env['ANDROID17_STOCK_SYSTEM_DLKM_IMAGE'], archive]
        for relative in members:
            if not local_path(root, relative).is_file():
                raise ValueError('缓存成员缺失: ' + relative)
        if name in dirs:
            path = dirs[name]
            size = int(subprocess.check_output(['du', '-sb', '--', path]).split(b'\t', 1)[0])
            if name == 'common' and subprocess.check_output(
                    ['git', '-C', path, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching']):
                save = 'false'
            print(f'[CACHE] {name} bytes={size} save={save} path={path}')
        elif name == 'downloads' and sha256(root / archive) != env['AK3_TEMPLATE_SHA256']:
            # 已验模板树不代表可保存未使用的原始归档。
            raise ValueError('AK3 模板原始归档摘要不匹配')
        with open(env['GITHUB_OUTPUT'], 'a') as output:
            print(f'{name}_save={save}', file=output)
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f'[WARN] 不保存 {name} 缓存: {error}', file=sys.stderr)
sys.exit(int(hard_failure))
PY
}

prepare_run_directory() {
    [[ "${CI_RUN_DIR:-}" == "work/tmp/ci-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}" ]] || fail 'CI 临时目录身份错误'
    python3 - "${CI_RUN_DIR}" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, 'tools')
from release_artifacts import checked_path
checked_path(Path.cwd(), sys.argv[1] + '/logs').mkdir(parents=True, exist_ok=True)
PY
}

phase() {
    local script="$1" remaining started status
    shift
    remaining="$(( ${CI_BUILD_DEADLINE:?} - $(date +%s) ))"
    (( remaining > 0 )) || fail '构建主体已达到 330 分钟软时限'
    started="$(date +%s)"
    printf '::group::%s\n' "${script}"
    if timeout --signal=TERM --kill-after=30s "${remaining}s" "$@" \
        2>&1 | tee "${CI_RUN_DIR}/logs/${script}.log"; then
        status=0
    else
        status=$?
    fi
    printf '::endgroup::\n'
    printf '%s\t%s\t%s\n' "${script}" "${status}" "$(( $(date +%s) - started ))" >> "${CI_RUN_DIR}/logs/stages.tsv"
    printf '[TIME] %s status=%s seconds=%s\n' "${script}" "${status}" "$(( $(date +%s) - started ))"
    df -h . | tee -a "${CI_RUN_DIR}/logs/space.log"
    return "${status}"
}

compile() {
    phase patch bash patches/patch.sh
    phase patch_external bash patches/patch_external.sh
    export CCACHE_DIR="${ROOT}/work/cache/ccache" CCACHE_COMPILERCHECK=content
    ccache --zero-stats
    printf 'CI_CCACHE_USED=true\n' >> "${GITHUB_ENV:?}"
    phase build bash patches/build.sh
    local map_range_cmd="${BUILD_DIR}/arch/arm64/kernel/pi/.map_range.o.cmd"

    # 宿主加速取证不属于设备启动条件。
    if [[ -x "${BUILD_DIR}/scripts/kallsyms" && -s "${BUILD_DIR}/scripts/.kallsyms.cmd" ]] &&
        grep -Fq 'scripts/kallsyms.c' "${BUILD_DIR}/scripts/.kallsyms.cmd" 2>/dev/null &&
        grep -Fq 'token_syms' "${COMMON_SOURCE_DIR}/scripts/kallsyms.c" 2>/dev/null; then
        printf '[OK] Kbuild 670 kallsyms 优化证据通过\n'
    else
        printf '[AUDIT] Kbuild 670 kallsyms 优化证据不全，不阻断交付\n'
    fi
    if compgen -G 'patches/backports/kmi6-2026-09-independent/*probe-cache.tsv' >/dev/null; then
        if grep -Fq -- '-fno-addrsig' "${map_range_cmd}" &&
            grep -Fq 'CONFIG_CC_OPT_NO_ADDRSIG=' "${BUILD_DIR}/.config" 2>/dev/null &&
            grep -Fq 'CONFIG_CC_OPT_STRICT_FLEX_ARRAYS=' "${BUILD_DIR}/.config" 2>/dev/null; then
            printf '[OK] Kbuild 680 探测缓存优化证据通过\n'
        else
            printf '[AUDIT] Kbuild 680 探测缓存优化证据不全，不阻断交付\n'
        fi
    fi
}

export_delivery() {
    local outputs
    outputs="$(python3 tools/ci/notify_telegram.py --workspace "${ROOT}" \
        --build-id "${LUNA_BUILD_ID:?}" --project-commit "${LUNA_PROJECT_COMMIT:?}" \
        --export-dir "${CI_RUN_DIR}/delivery")"
    printf '%s\n' "${outputs}" >> "${GITHUB_OUTPUT:?}"
}

audit_summary() {
    local id="${LUNA_BUILD_ID:-}" directory archive
    [[ "${id}" =~ ^luna-xiaomi17-g[0-9a-f]{8}-[0-9]{8}-[0-9]{4}$ ]] || return 0
    directory="work/audit/${id}"
    if [[ "${CI_COMPILE_RESULT:-}" == success ]]; then
        # 成功时展开目录已清理；归档文件名不含时分，父目录必须是完整 build ID。
        archive="${directory}/${id%-*}-audit.zip"
        unzip -p "${archive}" summary.tsv || return 1
    elif [[ -f "${directory}/snapshot/summary.tsv" ]]; then
        cat -- "${directory}/snapshot/summary.tsv"
    fi
}

summary() {
    [[ -n "${GITHUB_STEP_SUMMARY:-}" ]] || return 0
    local stats='未运行 ccache'
    if [[ "${CI_CCACHE_USED:-}" == true ]]; then
        if ! stats="$(CCACHE_DIR="${ROOT}/work/cache/ccache" ccache --show-stats 2>/dev/null)"; then
            stats='无法读取 ccache 统计'
        fi
        printf '[CACHE] 编译统计\n%s\n' "${stats}"
    fi
    {
        printf '### Luna CI 构建\n\n- 提交：`%s`\n- 构建：`%s`\n' "${GITHUB_SHA:-unknown}" "${LUNA_BUILD_ID:-未生成}"
        printf -- '- 构建检查：`%s`；产物上传：`%s`\n' "${CI_COMPILE_RESULT:-未运行}" "${CI_UPLOAD_RESULT:-未运行}"
        if ! audit_summary | awk -F '\t' '
            $1 == "DRIFT" { printf "- 参考差异（非阻断）：`%s`：`%s` → `%s`\n", $2, $3, $4 }
            $1 == "WARN" { printf "- 审计未完成（非阻断）：`%s`：%s\n", $2, $4 }
        '; then
            printf -- '- 未能读取本次构建的审计摘要（非阻断）。\n'
        fi
        printf -- '- ccache 恢复键：`%s`\n' "${CI_CCACHE_HIT:-未恢复}"
        printf -- '- 依赖精确命中：小型下载=%s，Manager=%s，common=%s，backports=%s，工具链=%s\n' \
            "${CI_DOWNLOADS_HIT:-false}" "${CI_MANAGER_HIT:-false}" \
            "${CI_COMMON_HIT:-false}" "${CI_BACKPORTS_HIT:-false}" "${CI_TOOLCHAIN_HIT:-false}"
        if [[ -n "${CI_ARTIFACT_URL:-}" ]]; then
            printf -- '- [AK3 与官方 Manager](%s)，保留 30 天；待实机验收。\n' "${CI_ARTIFACT_URL}"
        fi
        if [[ -n "${CI_RUN_DIR:-}" && -f "${CI_RUN_DIR}/logs/stages.tsv" ]]; then
            printf '\n| 阶段 | 退出码 | 秒 |\n|---|---:|---:|\n'
            awk -F '\t' '{ printf "| %s | %s | %s |\n", $1, $2, $3 }' "${CI_RUN_DIR}/logs/stages.tsv"
        fi
        printf '\n```text\n%s\n' "${stats}"
        df -h .
        printf '```\n'
    } >> "${GITHUB_STEP_SUMMARY}"
}

case "${1:-}" in
    check-input) check_input ;;
    metadata) metadata ;;
    init|compile|export)
        require_run
        prepare_run_directory
        case "$1" in
            init)
                paths="$(cache_paths)"
                packing="$(packing_cache_paths)"
                LUNA_CI_CACHE_READY_DIR="$(mktemp -d "${ROOT}/${CI_RUN_DIR}/verified.XXXXXXXX")"
                export LUNA_CI_CACHE_READY_DIR
                status=0
                phase init bash patches/init.sh || status=$?
                cache_status=0
                publish_verified_caches "${paths}" "${packing}" || cache_status=$?
                (( status == 0 )) || exit "${status}"
                exit "${cache_status}"
                ;;
            compile) compile ;;
            export) export_delivery ;;
        esac
        ;;
    summary) summary ;;
    *) fail '用法: run_build.sh {check-input|metadata|init|compile|export|summary}' ;;
esac
