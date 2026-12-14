#!/usr/bin/env bash
#
# build.sh - Luna Kernel build, verification and release packaging
#
set -euo pipefail
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null
export GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1 GIT_PAGER=cat

die() {
    printf '[FAIL] %s\n' "$1" >&2
    exit 1
}

log_step() { printf '[STEP] %s\n' "$1"; }
log_success() { printf '[OK] %s\n' "$1"; }

audit_warn() {
    printf 'WARN\t%s\t-\t%s\n' "$1" "$2" >> "${AUDIT_REPORT}"
    printf '[AUDIT] %s: WARN (%s)\n' "$1" "$2"
}

audit_compare() {
    local metric="$1" reference="$2" actual="$3" status format
    if [[ "${metric}" != hard.* ]]; then
        case "${metric}" in
            *.count|*.lines) format='^[1-9][0-9]*$' ;;
            *.sha256) format='^[0-9a-f]{64}$' ;;
            *) format='^.+$' ;;
        esac
        if ! [[ "${reference}" =~ ${format} ]]; then
            audit_warn "${metric}" '参考值缺失或格式无效，已跳过比对'
            return 0
        fi
    fi
    if [ "${actual}" = "${reference}" ]; then
        status="MATCH"
    elif [[ "${metric}" == hard.* ]]; then
        status="FAIL"
    else
        status="DRIFT"
        AUDIT_DRIFT_COUNT="$((AUDIT_DRIFT_COUNT + 1))"
    fi
    printf '%s\t%s\t%s\t%s\n' "${status}" "${metric}" "${reference}" "${actual}" >> "${AUDIT_REPORT}"
    printf '[AUDIT] %s: %s (reference=%s actual=%s)\n' \
        "${metric}" "${status}" "${reference}" "${actual}"
    [ "${status}" != FAIL ] || die "固定 OTA 不兼容：${metric}（期望 ${reference}，实际 ${actual}）"
}

sha256_file() {
    local output
    if command -v sha256sum >/dev/null 2>&1; then
        output="$(sha256sum "$1")"
    elif command -v shasum >/dev/null 2>&1; then
        output="$(shasum -a 256 "$1")"
    else
        die "缺少 SHA-256 校验工具"
    fi
    printf '%s\n' "${output%% *}"
}

verify_autofdo_profile() {
    local relative_path="${AOSP_AUTOFDO_PROFILE_RELATIVE_PATH:?缺少官方 AutoFDO 路径 pin}" source_sha
    [[ "${AOSP_AUTOFDO_PROFILE_SHA256:-}" =~ ^[0-9a-f]{64}$ ]] || die "官方 AutoFDO SHA-256 pin 无效"
    case "${relative_path}" in
        gki/aarch64/afdo/kernel.afdo) ;;
        *) die "AutoFDO 必须使用固定 common 自带的 arm64 profile" ;;
    esac
    AUTOFDO_PROFILE="${COMMON_DIR}/${relative_path}"
    [ -f "${AUTOFDO_PROFILE}" ] && [ ! -L "${AUTOFDO_PROFILE}" ] || die "官方 AutoFDO profile 缺失或为符号链接"
    [ "$(sha256_file "${AUTOFDO_PROFILE}")" = "${AOSP_AUTOFDO_PROFILE_SHA256}" ] || die "官方 AutoFDO profile SHA-256 不匹配"
    source_sha="$(git -C "${COMMON_DIR}" show "${COMMON_COMMIT}:${relative_path}" | sha256sum | awk '{ print $1 }')"
    [ "${source_sha}" = "${AOSP_AUTOFDO_PROFILE_SHA256}" ] || die "AutoFDO profile 与固定 common 提交不匹配"
    "${CI_TOOLCHAIN_DIR}/bin/llvm-profdata" show --sample --show-sec-info-only "${AUTOFDO_PROFILE}" \
        > "${AUDIT_DIR}/autofdo-profile-sections.current" || die "固定 LLVM 无法读取官方 AutoFDO profile"
    printf 'common_commit\t%s\nprofile\t%s\nsha256\t%s\n' \
        "${COMMON_COMMIT}" "${relative_path}" "${AOSP_AUTOFDO_PROFILE_SHA256}" \
        > "${AUDIT_DIR}/autofdo-profile.current.tsv"
    log_success "固定 AOSP AutoFDO profile 身份与 LLVM 格式检查通过"
}

configure_binder_remap() {
    local map="${HOST_WORKSPACE_DIR}/patches/rust-binder-autofdo.map"
    local flags
    BINDER_AUDIT_ARGS=()
    case "${RUST_BINDER_REMAP:?缺少 Binder 映射开关}:${RUST_BINDER_THREAD_COLD:?缺少 Binder 线程创建开关}" in
        0:0) return 0 ;;
        1:0|1:1) ;;
        *) die "Binder 线程创建策略只能叠加在映射基线上（开关均为 0 或 1）" ;;
    esac
    [ -f "${map}" ] && [ ! -L "${map}" ] && \
        [ "$(sha256_file "${map}")" = "${RUST_BINDER_REMAP_SHA256:?缺少 Binder 映射 pin}" ] || \
        die "Binder AutoFDO 映射校验失败"
    # 不接受已有目录；路径随构建变化，使 Kbuild 不复用上次 rustc 的优化记录。
    mkdir "${AUDIT_DIR}/binder-remarks" || die "无法建立本次 Binder 优化记录目录"
    flags="-Cllvm-args=-sample-profile-remapping-file=${map} -Cremark=sample-profile-impl -Zremark-dir=${AUDIT_DIR}/binder-remarks"
    BINDER_AUDIT_ARGS=(--binder-remap)
    if [ "${RUST_BINDER_THREAD_COLD}" = 1 ]; then
        flags+=' -Cllvm-args=-force-attribute=_RNvMs2_NtCsdHjEnpvSfDr_11rust_binder6threadNtB5_6Thread3new:cold'
        BINDER_AUDIT_ARGS+=(--binder-thread-cold)
    fi
    MAKE_ARGS+=(RUSTFLAGS_rust_binder_main.o="${flags}")
}

configure_object_flags() {
    local units='mm/slub.o fs/dcache.o' flags name target
    local base=${SM8850_SLUB_DCACHE_MLGO:?缺少 SLUB/dcache MLGO 开关}
    local fair=${SM8850_FAIR_MLGO:?缺少 fair MLGO 开关}
    local namei=${SM8850_F2FS_NAMEI_MLGO:?缺少 F2FS namei MLGO 开关}
    local page=${SM8850_PAGE_ALLOC_MLGO:?缺少页分配 MLGO 开关}
    local dput=${SM8850_DPUT_COMPACT:?缺少 dput 紧凑编译开关}
    local migrate=${SM8850_MIGRATE_COMPACT:?缺少 migrate_enable 紧凑编译开关}
    local syscall=${SM8850_SYSCALL_IR_PROFILE:?缺少 arm64 syscall 样本开关}
    local -a noinline=() lse=()
    OBJECT_AUDIT_ARGS=()
    if [ "${SM8850_LSE_LAYOUT:?缺少 LSE 布局清单}" != 0 ]; then
        [ "${fair}" = 1 ] || die "LSE 布局须叠加在 fair 基线上"
        read -r -a lse <<< "${SM8850_LSE_LAYOUT}"
        [ "${lse[*]}" = "${SM8850_LSE_LAYOUT}" ] || die "LSE 对象名须以单空格分隔"
    fi
    if [ "${SM8850_NOINLINE:?缺少独立慢路径清单}" != 0 ]; then
        [ "${fair}" = 1 ] || die "独立慢路径须叠加在 fair 基线上"
        read -r -a noinline <<< "${SM8850_NOINLINE}"
        [ "${noinline[*]}" = "${SM8850_NOINLINE}" ] || die "独立慢路径名称须以单空格分隔"
    fi
    case "${page}" in
        0) ;;
        1) [[ " ${noinline[*]} " == *' free_pcppages_bulk '* ]] || die "页分配 MLGO 须先分离 PCP 回吐" ;;
        *) die "页分配 MLGO 开关只能为 0 或 1" ;;
    esac
    case "${syscall}:${fair}" in
        0:*|1:1) ;;
        *) die "arm64 syscall 样本开关只能为 0 或 1，启用须叠加在 fair 基线上" ;;
    esac
    case "${dput}:${fair}" in
        0:*|1:1) ;;
        *) die "dput 紧凑编译开关只能为 0 或 1，启用须叠加在 fair 基线上" ;;
    esac
    case "${migrate}:${fair}" in
        0:*|1:1) ;;
        *) die "migrate_enable 紧凑编译开关只能为 0 或 1，启用须叠加在 fair 基线上" ;;
    esac
    case "${base}:${fair}:${namei}" in
        0:0:0) return 0 ;;
        1:0:0|1:1:0|1:1:1) OBJECT_AUDIT_ARGS=(--slub-dcache-mlgo) ;;
        *) die "MLGO 只允许按 SLUB/dcache、fair、F2FS namei 顺序逐层启用（0 或 1）" ;;
    esac
    if [ "${fair}" = 1 ]; then
        units+=' kernel/sched/fair.o'
        OBJECT_AUDIT_ARGS+=(--fair-mlgo)
    fi
    if [ "${namei}" = 1 ]; then
        units+=' fs/f2fs/namei.o'
        OBJECT_AUDIT_ARGS+=(--f2fs-namei-mlgo)
    fi
    if [ "${page}" = 1 ]; then
        units+=' mm/page_alloc.o'
        OBJECT_AUDIT_ARGS+=(--page-alloc-mlgo)
    fi
    [ "${RUST_BINDER_REMAP}" = 1 ] || die "MLGO 须叠加在 Binder 映射基线上"
    # 递归 make 在编译规则内展开完整目标名，不向其他同名对象或 Rust 后端传参。
    flags='$(if $(filter '"${units}"',$@),-mllvm -regalloc-enable-advisor=release)'
    if [ "${syscall}" = 1 ]; then
        # LLVM 22 的分配、布局和拆分前各会重载一次机器样本，覆盖纠正后的 IR 权重。
        flags+='$(if $(filter arch/arm64/kernel/syscall.o,$@),-fno-split-machine-functions'
        flags+=' -mllvm -salvage-stale-profile=true -mllvm -disable-ra-fsprofile-loader=true'
        flags+=' -mllvm -disable-layout-fsprofile-loader=true)'
        OBJECT_AUDIT_ARGS+=(--syscall-ir-profile)
    fi
    if [ "${dput}" = 1 ]; then
        # minsize 单用会使其他 LRU 路径换用合并计数器地址，并拆出抢占检查。
        flags+=' $(if $(filter fs/dcache.o,$@),-mllvm -force-attribute=dput:minsize -mno-global-merge'
        flags+=' -mllvm -force-attribute=__preempt_count_dec_and_test:alwaysinline)'
        OBJECT_AUDIT_ARGS+=(--dput-compact)
    fi
    if [ "${migrate}" = 1 ]; then
        # 只调整调用者，不强制其他修改亲和性的路径也放弃内联。
        flags+=' $(if $(filter kernel/sched/core.o,$@),-mllvm -force-attribute=migrate_enable:optsize)'
        OBJECT_AUDIT_ARGS+=(--migrate-compact)
    fi
    # 保留 IR 样本和 LL/SC 回退。仅 lockref 的成功路径还会被拆到冷段。
    for name in "${lse[@]}"; do
        case "${name}" in
            mutex|rwsem|spinlock) target=kernel/locking/${name}.o ;;
            lockref) target=lib/lockref.o ;;
            *) die "不支持的 LSE 布局对象: ${name}" ;;
        esac
        [[ " ${OBJECT_AUDIT_ARGS[*]} " != *" --lse-layout=${name} "* ]] || die "重复的 LSE 布局对象: ${name}"
        flags+=' $(if $(filter '"${target}"',$@),'
        if [ "${name}" = lockref ]; then
            flags+='-fno-split-machine-functions '
        fi
        flags+='-mllvm -disable-ra-fsprofile-loader=true'
        flags+=' -mllvm -disable-layout-fsprofile-loader=true)'
        OBJECT_AUDIT_ARGS+=("--lse-layout=${name}")
    done
    for name in "${noinline[@]}"; do
        case "${name}" in
            rcu_read_unlock_special) target=kernel/rcu/tree.o ;;
            free_pcppages_bulk) target=mm/page_alloc.o ;;
            *) die "不支持的独立慢路径: ${name}" ;;
        esac
        [[ " ${OBJECT_AUDIT_ARGS[*]} " != *" --noinline=${name} "* ]] || die "重复的独立慢路径: ${name}"
        flags+=' $(if $(filter '"${target}"',$@),-mllvm -force-attribute='"${name}"':noinline)'
        OBJECT_AUDIT_ARGS+=("--noinline=${name}")
    done
    MAKE_ARGS+=('CFLAGS_KERNEL=$(strip '"${flags}"')')
}

verify_autofdo_compile_commands() {
    python3 "${HOST_WORKSPACE_DIR}/tools/audit_compile_commands.py" \
        "${BUILD_DIR}" "${AUTOFDO_PROFILE}" "${SM8850_C_ARCH}" \
        "${SM8850_TUNE_CPU}" "${SM8850_RUST_FEATURES}" \
        "${AUDIT_DIR}/autofdo-compile-commands.current.tsv" "${CI_TOOLCHAIN_DIR}" \
        "${KERNEL_EXTTSP_LLVM_FLAGS}" "${RUST_CORE_THREADS}" \
        "${KERNEL_AUTOFDO_LLVM_FLAGS}" "$@" "${BINDER_AUDIT_ARGS[@]}" "${OBJECT_AUDIT_ARGS[@]}"
    if [ "${1:-}" = --preflight ]; then
        log_success "本次预编译的 C、Rust core、helper 与 bitcode 实际参数检查通过"
    else
        log_success "全部内核 C/Rust/helper/bitcode 参数与独立用户态命令分类检查通过"
    fi
}

reject_git_environment_overrides() {
    local name
    while IFS= read -r name; do
        case "${name}" in
            GIT_CONFIG_GLOBAL)
                [ "${!name}" = "/dev/null" ] || die "Git 全局配置隔离值异常"
                ;;
            GIT_CONFIG_COUNT)
                [ "${!name}" = "1" ] || die "Git 命令配置数量异常"
                ;;
            GIT_CONFIG_KEY_0)
                [ "${!name}" = "core.hooksPath" ] || die "Git 命令配置键异常"
                ;;
            GIT_CONFIG_VALUE_0)
                [ "${!name}" = "/dev/null" ] || die "Git hooks 隔离值异常"
                ;;
            GIT_CONFIG_NOSYSTEM|GIT_NO_LAZY_FETCH|GIT_NO_REPLACE_OBJECTS)
                [ "${!name}" = "1" ] || die "Git 隔离值异常: ${name}"
                ;;
            GIT_PAGER)
                [ "${!name}" = "cat" ] || die "Git pager 隔离值异常"
                ;;
            GIT_*) die "拒绝 Git 环境覆盖: ${name}" ;;
        esac
    done < <(compgen -e)
}
reject_git_environment_overrides

prepare_workspace_directory() {
    local relative_dir="$1" path component
    case "${relative_dir}" in
        ''|/*|.|..|../*|*/../*|*/..) die "工作目录必须是项目内的普通相对路径: ${relative_dir}" ;;
    esac
    path="${HOST_WORKSPACE_DIR}"
    while IFS= read -r component; do
        case "${component}" in
            ''|.|..) die "工作目录含非法路径分量: ${relative_dir}" ;;
        esac
        path="${path}/${component}"
        [ ! -L "${path}" ] || die "工作目录不得经过符号链接: ${path}"
    done < <(printf '%s\n' "${relative_dir}" | tr '/' '\n')
    mkdir -p "${path}"
    PREPARED_DIRECTORY="${path}"
}

resolve_build_id() {
    LUNA_PROJECT_SHORT="${LUNA_PROJECT_COMMIT:0:8}"
    LUNA_BUILD_ID="${LUNA_BUILD_ID:-luna-xiaomi17-g${LUNA_PROJECT_SHORT}-$(TZ=Asia/Shanghai date +%Y%m%d-%H%M)}"
    [[ "${LUNA_BUILD_ID}" =~ ^luna-xiaomi17-g${LUNA_PROJECT_SHORT}-[0-9]{8}-[0-9]{4}$ ]] || \
        die "构建目录名与项目提交不匹配"
    [ "${BUILD_OUTPUT_DIR}" = "kernel_out" ] && [ "${BUILD_WORK_DIR:-work}" = "work" ] || \
        die "发布目录必须为 kernel_out，工作目录必须为 work"
    WORK_DIR="${HOST_WORKSPACE_DIR}/work"
    BUILD_TEMP_DIR="${WORK_DIR}/tmp"
    PRODUCT_RELATIVE_DIR="kernel_out/${LUNA_BUILD_ID}"
    RELEASE_AUDIT_RELATIVE_DIR="work/audit/${LUNA_BUILD_ID}"
    PRODUCT_DIR="${HOST_WORKSPACE_DIR}/${PRODUCT_RELATIVE_DIR}"
    RELEASE_AUDIT_DIR="${HOST_WORKSPACE_DIR}/${RELEASE_AUDIT_RELATIVE_DIR}"
    ARTIFACT_MANIFEST="${RELEASE_AUDIT_DIR}/${ARTIFACT_MANIFEST_NAME}"
    RELEASE_DATE="${LUNA_BUILD_ID#luna-xiaomi17-g${LUNA_PROJECT_SHORT}-}"
    python3 -c 'import datetime, sys; datetime.datetime.strptime(sys.argv[1], "%Y%m%d-%H%M")' \
        "${RELEASE_DATE}" >/dev/null 2>&1 || die "构建目录中的日期或分钟无效"
    RELEASE_DATE="${RELEASE_DATE%-*}"
    export LUNA_BUILD_ID
}

prepare_release_directories() {
    local relative path
    # Kernel packages remain until acceptance; work records rotate separately.
    for relative in "${PRODUCT_RELATIVE_DIR}" "${RELEASE_AUDIT_RELATIVE_DIR}"; do
        path="${HOST_WORKSPACE_DIR}/${relative}"
        [ ! -e "${path}" ] && [ ! -L "${path}" ] || die "拒绝覆盖已有构建目录: ${relative}"
    done
    for relative in "${PRODUCT_RELATIVE_DIR}" "${RELEASE_AUDIT_RELATIVE_DIR}" work/tmp; do
        prepare_workspace_directory "${relative}"
    done
}

prune_work_history() {
    python3 "${HOST_WORKSPACE_DIR}/tools/release_artifacts.py" prune-work \
        "${HOST_WORKSPACE_DIR}" --keep "${WORK_HISTORY_KEEP:?缺少工作记录保留份数}"
}

finish_work_history() {
    local status="$1"
    trap - EXIT
    if ! prune_work_history; then
        [ "${status}" -ne 0 ] || status=1
    fi
    exit "${status}"
}

load_env_file() {
    local env_file="$1"
    local had_allexport=0
    [ -f "${env_file}" ] || return

    case "$-" in
        *a*) had_allexport=1 ;;
    esac

    set -a
    . "${env_file}"
    if [ "${had_allexport}" = "0" ]; then
        set +a
    fi
    reject_git_environment_overrides
}

resolve_workspace_path() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s/%s\n' "${HOST_WORKSPACE_DIR}" "$1" ;;
    esac
}

normalize_git_url() {
    printf '%s' "$1" | sed -e 's#/$##' -e 's#\.git$##'
}

reject_git_object_overrides() {
    local label="$1" repo_dir="$2" git_dir replace_refs unexpected_config
    local hooks_path is_bare top_level
    git_dir="$(git -C "${repo_dir}" rev-parse --absolute-git-dir 2>/dev/null)" || \
        die "${label} 不是 Git 仓库"
    replace_refs="$(git -C "${repo_dir}" for-each-ref --format='%(refname)' refs/replace/)"
    [ -z "${replace_refs}" ] || die "${label} 存在 refs/replace 对象替换:\n${replace_refs}"
    [ ! -s "${git_dir}/info/grafts" ] || die "${label} 存在 info/grafts 对象替换"
    [ ! -s "${git_dir}/info/attributes" ] || die "${label} 存在 info/attributes 工作树过滤覆盖"
    unexpected_config="$(git -C "${repo_dir}" config --name-only --list | LC_ALL=C sort -u | awk '
        /^core\.(repositoryformatversion|filemode|bare|logallrefupdates|hookspath|sparsecheckout|sparsecheckoutcone|ignorecase|precomposeunicode)$/ { next }
        /^extensions\.worktreeconfig$/ { next }
        /^remote\.origin\.(url|fetch|promisor|partialclonefilter|tagopt)$/ { next }
        /^branch\..+\.(remote|merge)$/ { next }
        /^(fetch|transfer)\.fsckobjects$/ { next }
        /^backport\.[a-z0-9.]+$/ { next }
        { print }
    ')"
    [ -z "${unexpected_config}" ] || \
        die "${label} 存在非白名单 Git 配置:\n${unexpected_config}"
    hooks_path="$(git -C "${repo_dir}" config --path --get core.hooksPath 2>/dev/null || true)"
    [ -z "${hooks_path}" ] || [ "${hooks_path}" = "/dev/null" ] || \
        die "${label} 存在非隔离 Git hooks 路径: ${hooks_path}"
    is_bare="$(git -C "${repo_dir}" rev-parse --is-bare-repository)"
    if [ "${is_bare}" = "false" ]; then
        top_level="$(git -C "${repo_dir}" rev-parse --show-toplevel)"
        [ "$(realpath -e "${repo_dir}")" = "$(realpath -e "${top_level}")" ] || \
            die "${label} Git worktree 与预期目录不一致: ${top_level}"
    fi
}

normalize_archive_timestamps() {
    local root="$1"
    [ -d "${root}" ] || die "归档暂存目录不存在: ${root}"
    find "${root}" -depth -exec touch -h -d "${KERNEL_BUILD_TIMESTAMP}" -- {} +
}

resolve_project_identity() {
    local actual_commit

    reject_git_object_overrides "项目仓库" "${HOST_WORKSPACE_DIR}"
    verify_no_hidden_index_flags "项目仓库" "${HOST_WORKSPACE_DIR}"
    actual_commit="$(git -C "${HOST_WORKSPACE_DIR}" rev-parse HEAD)"
    [[ "${actual_commit}" =~ ^[0-9a-f]{40}$ ]] || die "项目提交格式异常: ${actual_commit}"
    [ -z "$(git -C "${HOST_WORKSPACE_DIR}" status --porcelain --untracked-files=normal)" ] || \
        die "项目存在未提交或未跟踪文件，拒绝生成发布产物"
    if [ -n "${LUNA_PROJECT_COMMIT:-}" ]; then
        [ "${LUNA_PROJECT_COMMIT}" = "${actual_commit}" ] || \
            die "CI 与构建环境的项目提交不一致"
    else
        LUNA_PROJECT_COMMIT="${actual_commit}"
    fi
    export LUNA_PROJECT_COMMIT
}

detect_cpu_count() {
    local cpu_count=""
    if command -v nproc >/dev/null 2>&1; then cpu_count="$(nproc 2>/dev/null || true)"; fi
    if [[ "${cpu_count}" =~ ^[0-9]+$ ]] && [ "${cpu_count}" -gt 0 ]; then
        printf '%s\n' "${cpu_count}"
    else
        printf '8\n'
    fi
}

verify_repo_identity() {
    local label="$1"
    local repo_dir="$2"
    local expected_url="$3"
    local expected_commit="$4"
    local require_clean="${5:-1}"
    local actual_url
    local actual_commit

    git -C "${repo_dir}" rev-parse --git-dir >/dev/null 2>&1 || die "${label} 不是 Git 仓库: ${repo_dir}"
    reject_git_object_overrides "${label}" "${repo_dir}"
    verify_no_hidden_index_flags "${label}" "${repo_dir}"
    actual_url="$(git -C "${repo_dir}" remote get-url origin 2>/dev/null || true)"
    actual_commit="$(git -C "${repo_dir}" rev-parse HEAD)"
    [ "$(normalize_git_url "${actual_url}")" = "$(normalize_git_url "${expected_url}")" ] || die "${label} remote 不匹配: ${actual_url}"
    [ "${actual_commit}" = "${expected_commit}" ] || die "${label} commit 不匹配: ${actual_commit}"
    if [ "${require_clean}" = "1" ]; then
        [ -z "$(git -C "${repo_dir}" status --porcelain)" ] || die "${label} 工作树不干净"
    fi
}

verify_kernelsu_source_state() {
    local kconfig_line='source "drivers/kernelsu/Kconfig"'
    local makefile_line='obj-$(CONFIG_KSU) += kernelsu/'
    [ "${KSU_INTEGRATION_MODE}" = "builtin" ] || die "KernelSU 集成模式不是 builtin"
    verify_repo_identity "KernelSU ${KSU_REF}" "${KSU_DIR}" "${KSU_REPO}" "${KSU_COMMIT}" "0"
    [ "$(git -C "${KSU_DIR}" rev-list --count HEAD)" = "${KSU_GIT_VERSION_COUNT}" ] || die "KernelSU Git 历史计数不匹配"
    grep -Fxq "static const __u32 KERNEL_SU_UAPI_VERSION = ${KSU_UAPI_VERSION};" \
        "${KSU_DIR}/uapi/supercall.h" || die "KernelSU UAPI 版本与固定内核接口不匹配"
    [ "$(grep -Fxc "${kconfig_line}" "${COMMON_DIR}/drivers/Kconfig")" = "1" ] || die "KernelSU Kconfig 接入状态异常"
    [ "$(tail -n 2 "${COMMON_DIR}/drivers/Kconfig")" = "${kconfig_line}"$'\nendmenu' ] || die "KernelSU Kconfig 接入位置异常"
    [ "$(grep -Fxc "${makefile_line}" "${COMMON_DIR}/drivers/Makefile")" = "1" ] || die "KernelSU Kbuild 接入状态异常"
    [ -L "${COMMON_DIR}/drivers/kernelsu" ] || die "KernelSU drivers 链接缺失"
    [ "$(readlink -f "${COMMON_DIR}/drivers/kernelsu")" = "${KSU_DIR}/kernel" ] || die "KernelSU drivers 链接目标错误"
    git -C "${KSU_DIR}" merge-base --is-ancestor "${KSU_ENHANCED_SECURITY_REMOVAL_COMMIT}" "${KSU_COMMIT}" || \
        die "固定 KernelSU 版本未包含官方不可靠增强安全功能移除提交"
    ! git -C "${KSU_DIR}" grep -q 'KSU_FEATURE_ENHANCED_SECURITY' "${KSU_COMMIT}" -- kernel manager userspace || \
        die "固定 KernelSU 版本意外恢复了不可靠的增强安全开关"
    ! grep -Rqs --exclude='lsm_hook.h' 'security_add_hooks[[:space:]]*(' "${KSU_DIR}/kernel" || \
        die "KernelSU 意外注册了额外 LSM，必须重新审计 MAX_LSM_COUNT"
    log_success "KernelSU ${KSU_REF} 源码与 built-in 接入状态检查通过"
}

verify_allowed_paths() {
    local label="$1" repo_dir="$2" allowed_file="$3"
    local status_line path
    while IFS= read -r status_line; do
        [ -n "${status_line}" ] || continue
        path="${status_line:3}"
        case "${path}" in *' -> '*) path="${path##* -> }" ;; esac
        grep -Fx -- "${path}" "${allowed_file}" >/dev/null || \
            die "${label} 存在未授权差异: ${status_line}"
    done < <(git -C "${repo_dir}" status --porcelain --untracked-files=all)
}

patch_paths_excluding() {
    local patch_file="$1" excluded path skip
    shift
    while IFS= read -r path; do
        skip=0
        for excluded in "$@"; do
            if [ "${path}" = "${excluded}" ]; then
                skip=1
                break
            fi
        done
        [ "${skip}" = "1" ] || printf '%s\n' "${path}"
    done < <(awk '$1 == "diff" && $2 == "--git" { sub(/^a\//, "", $3); print $3 }' "${patch_file}")
}

verify_rejected_susfs_fdinfo_hunk() {
    local official_patch="$1" repo_dir="$2" patch_file status
    local patch_header='diff --git a/fs/notify/fdinfo.c b/fs/notify/fdinfo.c'
    shift 2

    # The official hunk receives the inotify anon_inode file, not the watched
    # path.  Its d_path() lookup cannot identify the watched mount and its
    # three-argument callback also breaks a FANOTIFY-enabled configuration.
    [ "$(grep -Fxc "${patch_header}" "${official_patch}")" = "1" ] || \
        die "SUSFS 官方 fdinfo hunk 结构已变化，必须重新审计"
    for patch_file in "$@"; do
        ! grep -Fqx "${patch_header}" "${patch_file}" || \
            die "经审计拒绝的 SUSFS fdinfo hunk 被项目补丁重新引入"
    done
    status="$(git -C "${repo_dir}" status --porcelain --untracked-files=all -- fs/notify/fdinfo.c)"
    [ -z "${status}" ] || die "fs/notify/fdinfo.c 必须保持 AOSP 基线实现"
}

verify_no_hidden_index_flags() {
    local label="$1" repo_dir="$2" hidden
    hidden="$(git -C "${repo_dir}" ls-files -v | LC_ALL=C awk '
        substr($0, 1, 1) == "S" || substr($0, 1, 1) ~ /[a-z]/ { print }
    ')"
    [ -z "${hidden}" ] || \
        die "${label} 存在 skip-worktree/assume-unchanged 标记，无法证明源码差异:\n${hidden}"
}

tracked_diff_sha256() {
    local repo_dir="$1"
    env GIT_NO_LAZY_FETCH=1 LC_ALL=C git -c color.ui=false -C "${repo_dir}" diff \
        --binary --full-index --no-ext-diff --no-textconv --no-renames --no-color \
        --diff-algorithm=myers --src-prefix=a/ --dst-prefix=b/ \
        HEAD -- . | sha256sum | awk '{ print $1 }'
}

verify_final_source_deltas() {
    local ksu_sha256
    verify_no_hidden_index_flags "GKI common" "${COMMON_DIR}"
    verify_no_hidden_index_flags "KernelSU" "${KSU_DIR}"
    ksu_sha256="$(tracked_diff_sha256 "${KSU_DIR}")"
    bash "${HOST_WORKSPACE_DIR}/patches/independent_backports.sh" \
        verify-base-diff "${COMMON_DIR}" "${COMMON_BASE_TRACKED_DIFF_SHA256}"
    [ "${ksu_sha256}" = "${KSU_TRACKED_DIFF_SHA256}" ] || \
        die "KernelSU 精确差异指纹不匹配: ${ksu_sha256}"
    log_success "GKI common 基础差异、独立回移层与 KernelSU 精确差异指纹匹配"
}

verify_project_patch() {
    local label="$1" patch_file="$2" expected_sha256="$3" expected_patch_id="$4"
    local actual_sha256 actual_patch_id
    [ -s "${patch_file}" ] || die "${label}缺失"
    actual_sha256="$(sha256sum "${patch_file}" | awk '{ print $1 }')"
    [ "${actual_sha256}" = "${expected_sha256}" ] || die "${label} SHA-256 不匹配"
    actual_patch_id="$(git patch-id --stable < "${patch_file}" | awk '{ print $1 }')"
    [ "${actual_patch_id}" = "${expected_patch_id}" ] || die "${label} patch-id 不匹配"
}

verify_susfs_official_layer() {
    local label="$1" repo_dir="$2" official_patch="$3" fixup="$4" excluded="$5"
    local index_file overlay actual_blob upstream_blob
    shift 5
    index_file="$(mktemp)"
    (
        export GIT_INDEX_FILE="${index_file}"
        git -C "${repo_dir}" read-tree HEAD || exit 1
        git -C "${repo_dir}" add -A -- . || exit 1
        for overlay in "$@"; do
            if git -C "${repo_dir}" apply --cached --reverse --check "${overlay}" >/dev/null 2>&1; then
                git -C "${repo_dir}" apply --cached --reverse "${overlay}" || exit 1
            else
                git -C "${repo_dir}" apply --cached --check "${overlay}" || exit 1
            fi
        done
        if [ -n "${fixup}" ]; then
            git -C "${repo_dir}" apply --cached --reverse "${fixup}" || exit 1
            actual_blob="$(git -C "${repo_dir}" rev-parse --verify :fs/susfs.c)" || exit 1
            upstream_blob="$(git -C "${SUSFS_DIR}" rev-parse --verify HEAD:kernel_patches/fs/susfs.c)" || exit 1
            [ "${actual_blob}" = "${upstream_blob}" ] || \
                die "撤销 SUSFS 日志策略后 fs/susfs.c 与固定上游 blob 不匹配"
        fi
        if [ -n "${excluded}" ]; then
            git -C "${repo_dir}" apply --cached --reverse --check \
                --exclude="${excluded}" "${official_patch}"
        else
            git -C "${repo_dir}" apply --cached --reverse --check "${official_patch}"
        fi
    ) || { rm -f "${index_file}"; die "${label}完整官方层反向校验失败"; }
    rm -f "${index_file}"
}

verify_susfs_source_state() {
    local ksu_patch common_patch allowed_ksu allowed_common
    local source_file
    verify_repo_identity "SUSFS ${SUSFS_REF}" "${SUSFS_DIR}" "${SUSFS_REPO}" "${SUSFS_COMMIT}"
    [ "$(env GIT_NO_LAZY_FETCH=1 git -C "${SUSFS_DIR}" rev-parse \
        refs/backport-audit/susfs-kernelsu-patch 2>/dev/null || true)" = \
        "${SUSFS_COMMIT}" ] || \
        die "SUSFS KernelSU 兼容补丁固定引用缺失，请先运行 ./patches/init.sh"
    verify_project_patch "SUSFS common 日志策略补丁" \
        "${SUSFS_LOG_POLICY_PATCH_FILE}" "${SUSFS_LOG_POLICY_PATCH_SHA256}" \
        "${SUSFS_LOG_POLICY_PATCH_ID}"
    ksu_patch="$(mktemp)"
    common_patch="$(mktemp)"
    allowed_ksu="$(mktemp)"
    allowed_common="$(mktemp)"
    git -C "${SUSFS_DIR}" show "${SUSFS_COMMIT}:kernel_patches/KernelSU/10_enable_susfs_for_ksu.patch" > "${ksu_patch}"
    git -C "${SUSFS_DIR}" show "${SUSFS_COMMIT}:kernel_patches/50_add_susfs_in_gki-android16-6.12.patch" > "${common_patch}"
    verify_rejected_susfs_fdinfo_hunk \
        "${common_patch}" "${COMMON_DIR}" \
        "${SUSFS_LOG_POLICY_PATCH_FILE}"
    local -a ksu_overlays=() common_overlays=()
    if [ "${ENABLE_BBG}" = "1" ]; then
        ksu_overlays+=("${BBG_KSU_CREDENTIAL_PATCH}")
        common_overlays+=("${BBG_COMMON_CREDENTIAL_PATCH}")
    fi
    verify_susfs_official_layer "KernelSU SUSFS" "${KSU_DIR}" \
        "${ksu_patch}" "" "" "${ksu_overlays[@]}"
    verify_susfs_official_layer "common SUSFS" "${COMMON_DIR}" \
        "${common_patch}" "${SUSFS_LOG_POLICY_PATCH_FILE}" \
        fs/notify/fdinfo.c "${common_overlays[@]}"
    grep -Fqx 'DEFINE_STATIC_KEY_FALSE(susfs_is_log_enabled);' "${COMMON_DIR}/fs/susfs.c" || \
        die "SUSFS 日志必须默认关闭"
    for source_file in include/linux/susfs.h include/linux/susfs_def.h; do
        cmp -s "${SUSFS_DIR}/kernel_patches/${source_file}" "${COMMON_DIR}/${source_file}" || \
            die "SUSFS 源文件不是固定上游内容: ${source_file}"
    done
    {
        patch_paths_excluding "${ksu_patch}"
        if [ "${ENABLE_BBG}" = "1" ]; then
            patch_paths_excluding "${BBG_KSU_CREDENTIAL_PATCH}"
        fi
    } | sort -u > "${allowed_ksu}"
    {
        printf '%s\n' drivers/Kconfig drivers/Makefile drivers/kernelsu
        patch_paths_excluding "${TEGRA_MC_KMI_PATCH_FILE}"
        patch_paths_excluding "${HOST_WORKSPACE_DIR}/${MI17_MEMLAT_PATCH}"
        patch_paths_excluding "${HOST_WORKSPACE_DIR}/${SM8850_USB_HOST_PATCH}"
        patch_paths_excluding "${common_patch}" \
            fs/notify/fdinfo.c
        printf '%s\n' fs/susfs.c include/linux/susfs.h include/linux/susfs_def.h
        if [ "${ENABLE_BBG}" = "1" ]; then
            printf '%s\n' security/Kconfig security/Makefile security/baseband-guard include/linux/lsm_count.h
            patch_paths_excluding "${BBG_COMMON_CREDENTIAL_PATCH}"
        fi
        if [ "${ENABLE_MEMCG_RSTAT_FAST_PATH}" = "1" ]; then
            printf '%s\n' mm/memcontrol.c
        fi
        if [ "${ENABLE_TCP_RECV_MSTAMP_FAST_PATH}" = "1" ]; then
            printf '%s\n' net/ipv4/tcp.c net/ipv4/tcp_input.c
        fi
        if [ "${ENABLE_IPV6_MLD_UAF_FIX}" = "1" ]; then
            printf '%s\n' net/ipv6/mcast.c
        fi
        if [ "${ENABLE_IPV6_MLD_DELAYED_WORK_UAF_FIX:-0}" = "1" ]; then
            printf '%s\n' include/net/addrconf.h net/ipv6/mcast.c
        fi
        if [ "${ENABLE_F2FS_ACL_ENTRY_BOUNDS_FIX:-0}" = "1" ]; then
            printf '%s\n' fs/f2fs/acl.c
        fi
        if [ "${ENABLE_F2FS_LISTXATTR_BOUNDS_FIX:-0}" = "1" ]; then
            printf '%s\n' fs/f2fs/xattr.c
        fi
        if [ "${ENABLE_BLKCG_RSTAT_RELEASE_FIX:-0}" = "1" ]; then
            printf '%s\n' block/blk-cgroup.c
        fi
        if [ "${ENABLE_F2FS_FOREGROUND_GC_DEADLOCK_FIX:-0}" = "1" ]; then
            printf '%s\n' fs/f2fs/data.c fs/f2fs/f2fs.h fs/f2fs/segment.c
        fi
        if [ "${ENABLE_TIMER_BASE_FAST_PATH:-0}" = "1" ]; then
            printf '%s\n' kernel/time/timer.c
        fi
        if [ "${ENABLE_F2FS_DIO_OVERWRITE_FAST_PATH:-0}" = "1" ]; then
            printf '%s\n' fs/f2fs/data.c
        fi
        if [ "${ENABLE_BLK_WBT_DONE_FAST_PATH:-0}" = "1" ]; then
            printf '%s\n' block/blk-wbt.c
        fi
        if [ "${ENABLE_SELECTED_BACKPORTS:-0}" = "1" ]; then
            bash "${HOST_WORKSPACE_DIR}/patches/backport_manifest.sh" list-paths
        fi
        bash "${HOST_WORKSPACE_DIR}/patches/independent_backports.sh" list-paths
    } | sort -u > "${allowed_common}"
    verify_allowed_paths "KernelSU" "${KSU_DIR}" "${allowed_ksu}"
    verify_allowed_paths "GKI common" "${COMMON_DIR}" "${allowed_common}"
    rm -f "${ksu_patch}" "${common_patch}" "${allowed_ksu}" "${allowed_common}"
    log_success "SUSFS ${SUSFS_COMMIT:0:12} 固定源码、经审计拒绝项与 common 日志策略检查通过"
}

verify_bbg_source_state() {
    local kconfig_line='source "security/baseband-guard/Kconfig"'
    local makefile_line='obj-$(CONFIG_BBG) += baseband-guard/'
    local allowed actual_sha256 marker_count token
    verify_repo_identity "Baseband Guard ${BBG_REF}" "${BBG_DIR}" "${BBG_REPO}" "${BBG_COMMIT}" "0"
    [ ! -f "$(git -C "${BBG_DIR}" rev-parse --absolute-git-dir)/shallow" ] || \
        die "Baseband Guard 历史未在 init 阶段补齐，拒绝构建期联网"
    verify_project_patch "Baseband Guard 保护边界修复" \
        "${BBG_LUNA_FIX_PATCH}" "${BBG_LUNA_FIX_PATCH_SHA256}" \
        "${BBG_LUNA_FIX_PATCH_ID}"
    git -C "${BBG_DIR}" apply --reverse --check "${BBG_LUNA_FIX_PATCH}" || \
        die "Baseband Guard 保护边界修复状态异常"
    allowed="$(mktemp)"
    printf '%s\n' \
        baseband_guard.c \
        blkdev_helper.c \
        blkdev_helper.h \
        tracing/tracing.c > "${allowed}"
    verify_allowed_paths "Baseband Guard" "${BBG_DIR}" "${allowed}"
    rm -f "${allowed}"
    actual_sha256="$(tracked_diff_sha256 "${BBG_DIR}")"
    [ "${actual_sha256}" = "${BBG_TRACKED_DIFF_SHA256}" ] || \
        die "Baseband Guard 出现非预期源码差异: ${actual_sha256}"
    ! grep -Eq 'allowed_devs|allow_add|allow_has|security_secctx_to_secid|get_cmdline|argv=|path=%s' \
        "${BBG_DIR}/baseband_guard.c" \
        "${BBG_DIR}/blkdev_helper.c" \
        "${BBG_DIR}/tracing/tracing.c" || \
        die "Baseband Guard 仍含失效缓存、SID 推断或敏感拒绝日志"
    grep -Fq 'IS_ERR_OR_NULL(bdev)' "${BBG_DIR}/blkdev_helper.c" || \
        die "Baseband Guard block_device 获取未同时处理 NULL 与 ERR_PTR"
    for token in 'static const char *slot_suffix_from_cmdline(void)' \
        'const char *slot_suffix = slot_suffix_from_cmdline();' \
        'allowed, slot_suffix)'; do
        grep -Fq "${token}" "${BBG_DIR}/blkdev_helper.c" || \
            die "Baseband Guard 官方活动槽分区匹配缺失: ${token}"
    done
    grep -Fq 'int bbg_ufs_bsg_permission(struct file *file)' \
        "${BBG_DIR}/baseband_guard.c" || die "Baseband Guard UFS BSG 凭据检查缺失"
    for token in 'static bool bsg_is_ufs_endpoint(const struct bsg_device *bd)' \
        'name = dev_name(bd->device.parent);' 'str_has_prefix(name, "ufs-bsg")' \
        'strspn(name, "0123456789") == strlen(name)' \
        'if (bsg_is_ufs_endpoint(bd)) {' 'val = bbg_ufs_bsg_permission(file);'; do
        grep -Fq "${token}" "${COMMON_DIR}/block/bsg.c" || \
            die "Baseband Guard UFS BSG 精确端点保护缺失: ${token}"
    done
    grep -Fq 'bool bbg_rawio_trusted(void)' "${BBG_DIR}/baseband_guard.c" || \
        die "Baseband Guard 原始存储凭据检查缺失"
    for token in 'if (capable(CAP_SYS_RAWIO) && bbg_rawio_trusted())' \
        'return open_for_write && bbg_rawio_trusted();'; do
        grep -Fq "${token}" "${COMMON_DIR}/drivers/scsi/scsi_ioctl.c" || \
            die "Baseband Guard 受限凭据未遵守原生 SCSI 命令分类: ${token}"
    done
    ! grep -Eq 'EXPORT_SYMBOL.*bbg_(rawio_trusted|ufs_bsg_permission)' \
        "${BBG_DIR}/baseband_guard.c" || die "Baseband Guard 原始存储内部接口不得导出"
    for hook in file_ioctl_compat uring_cmd mmap_file file_mprotect; do
        grep -Fq "LSM_HOOK_INIT(${hook}," "${BBG_DIR}/baseband_guard.c" || \
            die "Baseband Guard 缺少 ${hook} 写入口保护"
    done
    grep -Fq 'static inline bool is_destructive_ioctl(unsigned int cmd)' \
        "${BBG_DIR}/baseband_guard.c" || die "Baseband Guard 缺少明确破坏性 ioctl 判定"
    grep -Fq 'if (!is_destructive_ioctl(cmd))' \
        "${BBG_DIR}/baseband_guard.c" || \
        die "Baseband Guard 未默认放行非破坏性 block ioctl"
    grep -Fq 'return deny("destructive ioctl on protected partition", inode, cmd);' \
        "${BBG_DIR}/baseband_guard.c" || \
        die "Baseband Guard 缺少受保护分区破坏性 ioctl 拒绝路径"
    grep -Fq 'return bb_file_ioctl(file, cmd, arg);' \
        "${BBG_DIR}/baseband_guard.c" || die "Baseband Guard compat ioctl 未复用同一策略"
    ! grep -Eq 'is_read_only_block_ioctl|is_partition_scoped_block_ioctl|normalize_compat_block_ioctl|case (LOOP_SET_FD|BLKFLSBUF|BLKROSET):' \
        "${BBG_DIR}/baseband_guard.c" || \
        die "Baseband Guard 仍含默认拒绝或非破坏性 ioctl 特判"
    for token in 'case BLKDISCARD:' 'case BLKSECDISCARD:' 'case BLKZEROOUT:' \
        'case BLKRRPART:'; do
        grep -Fq "${token}" "${BBG_DIR}/baseband_guard.c" || \
            die "Baseband Guard ioctl 或原始存储入口保护缺失: ${token}"
    done
    grep -Fq 'if (!inode || ioucmd->cmd_op != BLOCK_URING_CMD_DISCARD)' \
        "${BBG_DIR}/baseband_guard.c" || \
        die "Baseband Guard 未将 io_uring 拒绝边界收敛到 discard"
    marker_count="$(grep -RhcF 'bbg_mark_untrusted_cred(cred);' \
        "${KSU_DIR}/kernel/policy/app_profile.c" \
        "${KSU_DIR}/kernel/selinux/selinux.c" | awk '{ total += $1 } END { print total + 0 }')"
    [ "${marker_count}" = "3" ] || die "KernelSU root 凭据标记数量异常: ${marker_count}"
    verify_project_patch "KernelSU Baseband Guard 凭据标记补丁" \
        "${BBG_KSU_CREDENTIAL_PATCH}" "${BBG_KSU_CREDENTIAL_PATCH_SHA256}" \
        "${BBG_KSU_CREDENTIAL_PATCH_ID}"
    git -C "${KSU_DIR}" apply --reverse --check "${BBG_KSU_CREDENTIAL_PATCH}" || \
        die "KernelSU Baseband Guard 凭据标记状态异常"
    verify_project_patch "Baseband Guard AOSP 6.12.69 内部凭据接口补丁" \
        "${BBG_COMMON_CREDENTIAL_PATCH}" "${BBG_COMMON_CREDENTIAL_PATCH_SHA256}" \
        "${BBG_COMMON_CREDENTIAL_PATCH_ID}"
    git -C "${COMMON_DIR}" apply --reverse --check "${BBG_COMMON_CREDENTIAL_PATCH}" || \
        die "Baseband Guard 内部凭据接口状态异常"
    grep -Fq 'void bbg_mark_untrusted_cred(struct cred *cred)' \
        "${COMMON_DIR}/include/linux/baseband_guard.h" || \
        die "Baseband Guard 内部凭据接口缺失"
    grep -Fq '#include <linux/baseband_guard.h>' \
        "${BBG_DIR}/tracing/tracing.c" || \
        die "Baseband Guard 未通过公共内部头文件声明凭据接口"
    [ "$(grep -Fxc 'void bbg_mark_untrusted_cred(struct cred *cred);' \
        "${BBG_DIR}/tracing/tracing.c")" = "0" ] || \
        die "Baseband Guard 仍含重复的本地凭据接口声明"
    ! grep -Rq 'EXPORT_SYMBOL.*bbg_mark_untrusted_cred' "${COMMON_DIR}/include/linux/baseband_guard.h" "${BBG_DIR}/tracing" || \
        die "Baseband Guard 内部凭据接口不得导出"
    [ "$(grep -Fxc "${kconfig_line}" "${COMMON_DIR}/security/Kconfig")" = "1" ] || die "Baseband Guard Kconfig 接入状态异常"
    [ "$(grep -Fxc "${makefile_line}" "${COMMON_DIR}/security/Makefile")" = "1" ] || die "Baseband Guard Kbuild 接入状态异常"
    [ -L "${COMMON_DIR}/security/baseband-guard" ] || die "Baseband Guard security 链接缺失"
    [ "$(readlink -f "${COMMON_DIR}/security/baseband-guard")" = "${BBG_DIR}" ] || die "Baseband Guard security 链接目标错误"
    verify_project_patch "Baseband Guard AOSP 6.12.69 LSM 计数适配补丁" \
        "${BBG_LSM_COUNT_PATCH}" "${BBG_LSM_COUNT_PATCH_SHA256}" \
        "${BBG_LSM_COUNT_PATCH_ID}"
    git -C "${COMMON_DIR}" apply --reverse --check "${BBG_LSM_COUNT_PATCH}" || die "Baseband Guard LSM 计数适配状态异常"
    [ "$(grep -Ec '^#define BASEBAND_GUARD_ENABLED( |$)' "${COMMON_DIR}/include/linux/lsm_count.h")" = "2" ] || die "Baseband Guard LSM 计数宏异常"
    [ "$(grep -Ec '^[[:space:]]*BASEBAND_GUARD_ENABLED\)?[[:space:]]*\\?$' "${COMMON_DIR}/include/linux/lsm_count.h")" = "1" ] || die "Baseband Guard LSM 计数入口异常"
    log_success "Baseband Guard ${BBG_COMMIT:0:12} 保护边界、凭据标记与 overlay 状态检查通过"
}

verify_official_backport_applied() {
    local label="$1" commit="$2" expected_patch_id="$3" expected_paths="$4"
    local patch_file
    verify_backport_bundle_patch "${HOST_WORKSPACE_DIR}" "${commit}" "${expected_patch_id}" "${expected_paths}"
    patch_file="$(mktemp)"
    copy_backport_bundle_patch "${HOST_WORKSPACE_DIR}" "${commit}" "${patch_file}"
    git -C "${COMMON_DIR}" apply --reverse --check "${patch_file}" || die "${label}未完整应用"
    rm -f "${patch_file}"
}

verify_first_batch_linux_backports() {
    if [ "${ENABLE_F2FS_ACL_ENTRY_BOUNDS_FIX}" = "1" ]; then
        verify_official_backport_applied "F2FS ACL 条目边界修复" \
            "${F2FS_ACL_ENTRY_BOUNDS_STABLE_COMMIT}" \
            "${F2FS_ACL_ENTRY_BOUNDS_PATCH_ID}" \
            "fs/f2fs/acl.c"
    fi
    if [ "${ENABLE_F2FS_LISTXATTR_BOUNDS_FIX}" = "1" ]; then
        verify_official_backport_applied "F2FS listxattr 条目边界修复" \
            "${F2FS_LISTXATTR_BOUNDS_STABLE_COMMIT}" \
            "${F2FS_LISTXATTR_BOUNDS_PATCH_ID}" \
            "fs/f2fs/xattr.c"
    fi
    if [ "${ENABLE_BLKCG_RSTAT_RELEASE_FIX}" = "1" ]; then
        verify_official_backport_applied "blk-cgroup rstat 释放竞态修复" \
            "${BLKCG_RSTAT_RELEASE_STABLE_COMMIT}" \
            "${BLKCG_RSTAT_RELEASE_PATCH_ID}" \
            "block/blk-cgroup.c"
    fi
    if [ "${ENABLE_F2FS_FOREGROUND_GC_DEADLOCK_FIX}" = "1" ]; then
        verify_backport_bundle_patch "${HOST_WORKSPACE_DIR}" "${F2FS_FOREGROUND_GC_DEADLOCK_STABLE_COMMIT}" \
            "${F2FS_FOREGROUND_GC_DEADLOCK_PATCH_ID}" \
            "fs/f2fs/data.c fs/f2fs/f2fs.h fs/f2fs/segment.c"
        verify_backport_bundle_patch "${HOST_WORKSPACE_DIR}" "${F2FS_GC_MERGE_DEADLOCK_STABLE_COMMIT}" \
            "${F2FS_GC_MERGE_DEADLOCK_PATCH_ID}" \
            "fs/f2fs/segment.c"
        verify_project_patch "F2FS GC 死锁 AOSP r21 适配补丁" \
            "${F2FS_FOREGROUND_GC_PATCH_FILE}" \
            "${F2FS_FOREGROUND_GC_PATCH_SHA256}" \
            "${F2FS_FOREGROUND_GC_PATCH_ID}"
        git -C "${COMMON_DIR}" apply --reverse --check \
            "${F2FS_FOREGROUND_GC_PATCH_FILE}" || \
            die "F2FS GC 死锁 AOSP r21 适配补丁未完整应用"
    fi
    log_success "第一批 Linux 稳定修复来源、路径与应用状态检查通过"
}

verify_second_batch_backports() {
    if [ "${ENABLE_TIMER_BASE_FAST_PATH}" = "1" ]; then
        verify_official_backport_applied "timer base 指针获取快路径优化" \
            "${TIMER_BASE_FAST_PATH_COMMIT}" \
            "${TIMER_BASE_FAST_PATH_PATCH_ID}" \
            "kernel/time/timer.c"
    fi
    if [ "${ENABLE_F2FS_DIO_OVERWRITE_FAST_PATH}" = "1" ]; then
        verify_official_backport_applied "F2FS DIO overwrite 映射检查优化" \
            "${F2FS_DIO_OVERWRITE_FAST_PATH_COMMIT}" \
            "${F2FS_DIO_OVERWRITE_FAST_PATH_PATCH_ID}" \
            "fs/f2fs/data.c"
    fi
    if [ "${ENABLE_BLK_WBT_DONE_FAST_PATH}" = "1" ]; then
        verify_official_backport_applied "blk-wbt 非节流写完成快路径优化" \
            "${BLK_WBT_DONE_FAST_PATH_COMMIT}" \
            "${BLK_WBT_DONE_FAST_PATH_PATCH_ID}" \
            "block/blk-wbt.c"
    fi
    log_success "第二批修复/优化来源、路径与应用状态检查通过"
}

verify_memcg_rstat_fast_path() {
    [ "${ENABLE_MEMCG_RSTAT_FAST_PATH}" = "1" ] || return
    verify_official_backport_applied "memcg rstat 快路径优化" \
        "${MEMCG_RSTAT_FAST_PATH_COMMIT}" \
        "${MEMCG_RSTAT_FAST_PATH_PATCH_ID}" \
        "mm/memcontrol.c"
    grep -Fq 'if (memcg_vmstats_needs_flush(statc->vmstats))' \
        "${COMMON_DIR}/mm/memcontrol.c" || \
        die "memcg rstat 快路径语义检查失败"
    log_success "memcg rstat 快路径优化检查通过"
}

verify_tcp_recv_mstamp_fast_path() {
    [ "${ENABLE_TCP_RECV_MSTAMP_FAST_PATH}" = "1" ] || return
    verify_official_backport_applied "TCP recv 时间戳快路径优化" \
        "${TCP_RECV_MSTAMP_FAST_PATH_COMMIT}" \
        "${TCP_RECV_MSTAMP_FAST_PATH_PATCH_ID}" \
        "net/ipv4/tcp.c net/ipv4/tcp_input.c"
    grep -Fq 'if (unlikely(!tp->rcv_rtt_est.rtt_us))' \
        "${COMMON_DIR}/net/ipv4/tcp_input.c" || \
        die "TCP recv 时间戳快路径语义检查失败"
    log_success "TCP recv 时间戳快路径优化检查通过"
}

verify_ipv6_mld_uaf_fix() {
    [ "${ENABLE_IPV6_MLD_UAF_FIX}" = "1" ] || return
    verify_official_backport_applied "IPv6 MLD 查询释放后访问修复" \
        "${IPV6_MLD_UAF_FIX_COMMIT}" \
        "${IPV6_MLD_UAF_FIX_PATCH_ID}" \
        "net/ipv6/mcast.c"
    grep -Fq 'group = mld->mld_mca;' "${COMMON_DIR}/net/ipv6/mcast.c" || \
        die "IPv6 MLD 查询释放后访问修复语义检查失败"
    log_success "IPv6 MLD 查询释放后访问修复检查通过"
}

verify_ipv6_mld_delayed_work_uaf_fix() {
    [ "${ENABLE_IPV6_MLD_DELAYED_WORK_UAF_FIX}" = "1" ] || return
    verify_backport_bundle_patch "${HOST_WORKSPACE_DIR}" "${IPV6_MLD_DELAYED_WORK_STABLE_COMMIT}" \
        "${IPV6_MLD_DELAYED_WORK_OFFICIAL_PATCH_ID}" \
        "include/net/addrconf.h net/ipv6/mcast.c"
    verify_project_patch "IPv6 MLD delayed-work AOSP r21 适配补丁" \
        "${IPV6_MLD_DELAYED_WORK_PATCH_FILE}" \
        "${IPV6_MLD_DELAYED_WORK_PATCH_SHA256}" \
        "${IPV6_MLD_DELAYED_WORK_PATCH_ID}"
    git -C "${COMMON_DIR}" apply --reverse --check \
        "${IPV6_MLD_DELAYED_WORK_PATCH_FILE}" || \
        die "IPv6 MLD delayed-work AOSP r21 适配补丁未完整应用"
    [ "$(grep -Fc 'in6_dev_hold_safe(idev)' "${COMMON_DIR}/net/ipv6/mcast.c")" = "5" ] || \
        die "IPv6 MLD delayed-work 安全引用覆盖点异常"
    grep -Fq 'return refcount_inc_not_zero(&idev->refcnt);' \
        "${COMMON_DIR}/include/net/addrconf.h" || \
        die "IPv6 MLD delayed-work 仍可能复活零引用 inet6_dev"
    log_success "IPv6 MLD delayed-work 生命周期修复检查通过"
}

verify_android17_selected_fixes() {
    grep -Fq 'unlikely(sc->proactive && signal_pending(current))' \
        "${COMMON_DIR}/mm/vmscan.c" || \
        die "九月基线缺少主动回收内层扫描 freezer 检查"
    grep -A1 -F 'if (signal_pending(current))' \
        "${COMMON_DIR}/mm/memcontrol.c" | grep -Fq 'return -ERESTARTSYS;' || \
        die "九月基线主动回收 freezer 返回值语义异常"
    log_success "Android 17 九月基线与所选后续修复检查通过"
}

verify_lsm_slot_capacity() {
    local expected=0 expanded preprocess_file symbol
    # CAPABILITIES is represented by CONFIG_SECURITY; each remaining macro in
    # lsm_count.h must correspond to one enabled configuration exactly once.
    expected=1
    for symbol in SECURITY_SELINUX SECURITY_SMACK SECURITY_APPARMOR SECURITY_TOMOYO \
                  SECURITY_YAMA SECURITY_LOADPIN SECURITY_LOCKDOWN_LSM SECURITY_SAFESETID \
                  BPF_LSM SECURITY_LANDLOCK IMA EVM SECURITY_IPE BBG; do
        grep -qx "CONFIG_${symbol}=y" "${BUILD_DIR}/.config" && expected=$((expected + 1))
    done
    [ "$(grep -Ec '^#define BASEBAND_GUARD_ENABLED( |$)' "${COMMON_DIR}/include/linux/lsm_count.h")" = "2" ] || \
        die "BBG LSM 启用/禁用宏必须各有且仅有一处"
    [ "$(grep -Ec '^[[:space:]]*BASEBAND_GUARD_ENABLED\)?[[:space:]]*\\?$' "${COMMON_DIR}/include/linux/lsm_count.h")" = "1" ] || \
        die "BBG 在 MAX_LSM_COUNT 中必须恰好计数一次"
    ! grep -Rqs --exclude='lsm_hook.h' 'security_add_hooks[[:space:]]*(' "${KSU_DIR}/kernel" || \
        die "KernelSU 注册额外 LSM 但 lsm_count.h 未获授权增加槽位"
    make -C "${COMMON_DIR}" "${MAKE_ARGS[@]}" security/security.i -j"${BUILD_JOBS}" >/dev/null
    preprocess_file="${BUILD_DIR}/security/security.i"
    [ -s "${preprocess_file}" ] || die "无法生成 LSM 计数预处理证明"
    expanded="$(sed -n 's/.*lsm_idlist\[\([0-9][0-9]*\)\].*/\1/p' "${preprocess_file}" | head -n 1)"
    [ -n "${expanded}" ] || die "无法从 security.i 解析 MAX_LSM_COUNT"
    [ "${expanded}" = "${expected}" ] || die "LSM 槽位展开值异常: ${expanded} != ${expected}"
    log_success "LSM 槽位计数已由目标配置预处理证明: ${expanded}（BBG 1 槽，KernelSU 0 槽）"
}

verify_final_vmlinux_symbols() {
    local verdict
    # 一次读取最终 ELF；读完整个管道才接受结论，不保留或归档 nm 输出。
    verdict="$("${CI_TOOLCHAIN_DIR}/bin/llvm-nm" "${BUILD_DIR}/vmlinux" | LC_ALL=C awk \
        -v ksu="${ENABLE_KERNELSU}" -v bbg="${ENABLE_BBG}" -v bbr="${ENABLE_STAGE5_NETWORK}" '
        BEGIN {
            need["dwc3_msm_host_quirk_init"] = "t"
            if (ksu == 1) {
                need["kernelsu_init"] = "T"
                need["disable_seccomp"] = need["ksu_seccomp_allow_cache"] = "Tt"
                need["ksu_seccomp_clear_cache"] = need["seccomp_filter_release"] = "Tt"
            }
            if (bbg == 1) need["bbg_init"] = need["bbg_mark_untrusted_cred"] = "Tt"
            if (bbr == 1) need["bbr_register"] = "Tt"
        }
        ksu == 1 && tolower($NF) ~ /open_redirect/ { forbidden = 1 }
        NF >= 3 && $1 ~ /^[[:xdigit:]]+$/ && length($2) == 1 {
            valid = 1
            if (NF == 3 && $3 in need && index(need[$3], $2)) seen[$3] = 1
        }
        END {
            if (!valid) print "vmlinux 没有有效的 llvm-nm 符号记录"
            else if (forbidden) print "vmlinux 不得链接已关闭的 SUSFS OPEN_REDIRECT 实现"
            else {
                for (s in need) if (!(s in seen)) { print "vmlinux 缺少预期类型的链接符号: " s " (" need[s] ")"; exit }
                print "OK"
            }
        }
    ')" || die "无法从 vmlinux 完整提取 llvm-nm 符号"
    [[ "${verdict}" == OK ]] || die "${verdict:-vmlinux 符号取证未返回结论}"
}

verify_kernelsu_build() {
    local cmd_file="${BUILD_DIR}/drivers/kernelsu/core/.init.o.cmd"
    local runner="${BUILD_DIR}/drivers/kernelsu/preinit/runner.elf" runner_header runner_program
    [ -s "${BUILD_DIR}/drivers/kernelsu/built-in.a" ] || die "KernelSU built-in archive 缺失"
    [ -s "${cmd_file}" ] || die "KernelSU init 编译命令记录缺失"
    grep -F -- "-DKSU_VERSION=${KSU_VERSION_CODE}" "${cmd_file}" >/dev/null || die "KernelSU version code 未固定为 ${KSU_VERSION_CODE}"
    [ -s "${runner}" ] || die "KernelSU preinit runner 缺失，不能静默关闭新版能力"
    runner_header="$("${CI_TOOLCHAIN_DIR}/bin/llvm-readelf" -h "${runner}")" || die "llvm-readelf 无法读取 runner ELF 文件头"
    grep -Eq 'Machine:[[:space:]]+AArch64' <<< "${runner_header}" && \
        grep -Eq 'Type:[[:space:]]+EXEC' <<< "${runner_header}" || die "KernelSU preinit runner 不是 arm64 可执行文件"
    runner_program="$("${CI_TOOLCHAIN_DIR}/bin/llvm-readelf" -l "${runner}")" || die "llvm-readelf 无法读取 runner 程序头"
    [[ "${runner_program}" =~ [[:space:]]LOAD[[:space:]]+0x[[:xdigit:]]+ ]] || die "runner 缺少有效的 LOAD 程序头"
    if [[ "${runner_program}" =~ [[:space:]](INTERP|DYNAMIC)[[:space:]] ]]; then
        die "KernelSU preinit runner 不得依赖动态加载器或共享库"
    fi
    grep -Eq '[[:space:]]ksu_preinit_runner_start$' "${BUILD_DIR}/System.map" && \
        grep -Eq '[[:space:]]ksu_preinit_runner_end$' "${BUILD_DIR}/System.map" || die "vmlinux 未嵌入 preinit runner"
    [ -s "${BUILD_DIR}/kernel/seccomp.o" ] || die "内核 seccomp 对象缺失"
    [ -s "${BUILD_DIR}/drivers/kernelsu/infra/seccomp_cache.o" ] || die "KernelSU seccomp cache 对象缺失"
    KSU_MANAGER_APK="$(python3 "${HOST_WORKSPACE_DIR}/tools/ksu_manager.py" check \
        --workspace "${HOST_WORKSPACE_DIR}" --ksu-dir "${KSU_DIR}" \
        --kernel-command "${BUILD_DIR}/drivers/kernelsu/manager/.apk_sign.o.cmd" \
        --audit "${AUDIT_DIR}/ksu-manager.current.tsv")" || \
        die "官方 KernelSU Manager 与本次内核的签名或接口不匹配"
    log_success "KernelSU built-in、version code ${KSU_VERSION_CODE}、标准 seccomp 与 OPEN_REDIRECT 关闭状态检查通过"
}

verify_bbg_build() {
    local object exported

    [ -s "${BUILD_DIR}/security/baseband-guard/built-in.a" ] || die "Baseband Guard built-in archive 缺失"
    for object in \
        drivers/kernelsu/policy/app_profile.o \
        drivers/kernelsu/selinux/selinux.o; do
        [ -s "${BUILD_DIR}/${object}" ] || die "Baseband Guard 凭据调用对象缺失: ${object}"
        "${CI_TOOLCHAIN_DIR}/bin/llvm-nm" "${BUILD_DIR}/${object}" | \
            grep -E '[[:space:]]U[[:space:]]+bbg_mark_untrusted_cred$' >/dev/null || \
            die "KernelSU 对 Baseband Guard 凭据标记的调用缺失: ${object}"
    done
    exported="$(awk -F '\t' '
        NF != 5 { bad = 1 }
        $2 == "bbg_mark_untrusted_cred" { found = 1 }
        END { if (NR && !bad) print found ? "present" : "absent" }
    ' "${BUILD_DIR}/Module.symvers")" || die "无法读取 Module.symvers 检查 BBG 导出"
    case "${exported}" in
        absent) ;;
        present) die "Baseband Guard 内部凭据标记不得成为 KMI 导出" ;;
        *) die "Module.symvers 缺少有效导出记录，无法检查 BBG 导出" ;;
    esac
    strings "${BUILD_DIR}/arch/arm64/boot/Image" | grep -F "${BBG_COMMIT:0:8}" >/dev/null || \
        die "Image 未包含固定 Baseband Guard 版本"
    log_success "Baseband Guard built-in、内部凭据标记与版本 ${BBG_COMMIT:0:8} 检查通过"
}

require_config_enabled() {
    local symbol="$1"
    grep -qx "CONFIG_${symbol}=y" "${BUILD_DIR}/.config" || die "配置缺失: CONFIG_${symbol}=y"
}

require_config_module() {
    local symbol="$1"
    grep -qx "CONFIG_${symbol}=m" "${BUILD_DIR}/.config" || die "配置必须为模块: CONFIG_${symbol}=m"
}

require_config_disabled() {
    local symbol="$1"
    grep -qx "# CONFIG_${symbol} is not set" "${BUILD_DIR}/.config" || die "配置必须关闭: CONFIG_${symbol}"
}

require_config_not_enabled() {
    local symbol="$1"
    ! grep -Eq "^CONFIG_${symbol}=[ym]$" "${BUILD_DIR}/.config" || \
        die "配置必须不启用: CONFIG_${symbol}"
}

verify_boot_kmi_config() {
    local symbol
    # SMP, PREEMPT and MODULE_UNLOAD must match the stock module vermagic.
    for symbol in \
        ARM64_4K_PAGES PAGE_SIZE_4KB SMP PREEMPT NET \
        MODULES MODULE_UNLOAD MODVERSIONS \
        ANDROID_VENDOR_HOOKS CFI_CLANG \
        HAVE_ARCH_SECCOMP HAVE_ARCH_SECCOMP_FILTER SECCOMP SECCOMP_FILTER \
        ANDROID_BINDER_IPC_RUST TMPFS TMPFS_XATTR; do
        require_config_enabled "${symbol}"
    done
    for symbol in ARM64_16K_PAGES ARM64_64K_PAGES MODULE_SIG_FORCE; do
        require_config_disabled "${symbol}"
    done
    # These providers belong to stock system_dlkm, not vmlinux.
    for symbol in NETFS_SUPPORT RFKILL CRYPTO_LIB_ARC4; do
        require_config_module "${symbol}"
    done
    log_success "基本启动与 stock 模块加载所需的最小配置检查通过"
}

verify_project_config() {
    local symbol
    for symbol in \
        GKI_HACKS_TO_FIX IKCONFIG IKCONFIG_PROC \
        OF KALLSYMS STACKTRACE_BUILD_ID \
        BASIC_MODVERSIONS EXTENDED_MODVERSIONS GENDWARFKSYMS \
        RUST RUSTC_CLANG_LLVM_COMPATIBLE RUST_INLINE_HELPERS \
        BPF BPF_JIT BPF_JIT_ALWAYS_ON BPF_UNPRIV_DEFAULT_OFF \
        DEBUG_INFO_BTF DEBUG_INFO_BTF_MODULES \
        FUSE_BPF LTO_NONE BLK_WBT MODULE_ALLOW_BTF_MISMATCH \
        ARM_PKVM_GUEST VFIO_PKVM_IOMMU PKVM_PVIOMMU \
        TMPFS_POSIX_ACL \
        EROFS_FS_ZIP EROFS_FS_ZIP_LZMA EROFS_FS_ZIP_DEFLATE EROFS_FS_ZIP_ZSTD \
        XZ_DEC_MICROLZMA WQ_POWER_EFFICIENT_DEFAULT; do
        require_config_enabled "${symbol}"
    done
    for symbol in \
        LOCALVERSION_AUTO TRIM_UNUSED_KSYMS SECCOMP_CACHE_DEBUG BLK_WBT_MQ \
        CRYPTO_AES_ARM64_NEON_BLK EFIVAR_FS PSTORE_BLK \
        SND_AUDIO_GRAPH_CARD USB_XHCI_PCI_RENESAS \
        LTO_CLANG_FULL LTO_CLANG_THIN; do
        require_config_disabled "${symbol}"
    done
    for symbol in PSTORE_ZONE SND_SIMPLE_CARD_UTILS; do
        require_config_not_enabled "${symbol}"
    done
    require_config_disabled ANDROID_BINDER_IPC
    require_config_not_enabled ANDROID_BINDERFS
    require_config_disabled CIFS
    if [ "${ENABLE_KERNELSU}" = "1" ]; then
        for symbol in KSU KPROBES EXT4_FS; do require_config_enabled "${symbol}"; done
        require_config_disabled KSU_DEBUG
        if [ "${ENABLE_SUSFS}" = "1" ]; then
            for symbol in \
                KSU_SUSFS KSU_SUSFS_SUS_PATH KSU_SUSFS_SUS_MOUNT \
                KSU_SUSFS_SUS_KSTAT KSU_SUSFS_SPOOF_UNAME \
                KSU_SUSFS_ENABLE_LOG KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS \
                KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG \
                KSU_SUSFS_SUS_MAP; do
                require_config_enabled "${symbol}"
            done
            require_config_disabled KSU_SUSFS_OPEN_REDIRECT
        fi
        if [ "${ENABLE_BBG}" = "1" ]; then
            require_config_enabled BBG
            require_config_enabled SCSI
            require_config_enabled BLK_DEV_BSG_COMMON
            require_config_disabled BBG_BLOCK_BOOT
            require_config_disabled BBG_BLOCK_RECOVERY
            grep -qx 'CONFIG_LSM="landlock,lockdown,yama,loadpin,safesetid,selinux,smack,tomoyo,apparmor,ipe,bpf,baseband_guard"' "${BUILD_DIR}/.config" || \
                die "CONFIG_LSM 未精确启用 baseband_guard"
        fi
        if [ "${ENABLE_STAGE4_FS}" = "1" ]; then
            for symbol in \
                BLK_DEV_LOOP EROFS_FS EROFS_FS_XATTR EROFS_FS_POSIX_ACL \
                EROFS_FS_SECURITY EROFS_FS_BACKED_BY_FILE EROFS_FS_ZIP \
                EROFS_FS_ZIP_DEFLATE EROFS_FS_ZIP_LZMA EROFS_FS_ZIP_ZSTD \
                EROFS_FS_PCPU_KTHREAD EROFS_FS_PCPU_KTHREAD_HIPRI \
                FS_ENCRYPTION FS_ENCRYPTION_ALGS FS_ENCRYPTION_INLINE_CRYPT \
                FS_VERITY DM_CRYPT DM_DEFAULT_KEY DM_VERITY DM_VERITY_FEC \
                EXT4_FS EXT4_USE_FOR_EXT2 EXT4_FS_POSIX_ACL EXT4_FS_SECURITY \
                F2FS_FS F2FS_FS_XATTR F2FS_FS_POSIX_ACL F2FS_FS_SECURITY \
                F2FS_FS_COMPRESSION F2FS_FS_LZO F2FS_FS_LZORLE F2FS_FS_LZ4 \
                F2FS_FS_LZ4HC F2FS_FS_ZSTD F2FS_IOSTAT F2FS_UNFAIR_RWSEM \
                UNICODE NLS_UTF8 OVERLAY_FS \
                OVERLAY_FS_REDIRECT_ALWAYS_FOLLOW TMPFS TMPFS_POSIX_ACL TMPFS_XATTR \
                INTEGRITY INTEGRITY_AUDIT; do
                require_config_enabled "${symbol}"
            done
            for symbol in \
                EROFS_FS_ONDEMAND OVERLAY_FS_REDIRECT_DIR OVERLAY_FS_INDEX \
                OVERLAY_FS_XINO_AUTO OVERLAY_FS_METACOPY OVERLAY_FS_DEBUG \
                TMPFS_INODE64 TMPFS_QUOTA INTEGRITY_SIGNATURE; do
                require_config_not_enabled "${symbol}"
            done
        fi
        if [ "${ENABLE_STAGE5_NAMESPACES}" = "1" ]; then
            require_config_enabled USER_NS
            require_config_enabled PID_NS
        fi
        if [ "${ENABLE_STAGE5_NETWORK}" = "1" ]; then
            for symbol in TCP_CONG_ADVANCED TCP_CONG_CUBIC TCP_CONG_BBR NET_SCH_FQ; do
                require_config_enabled "${symbol}"
            done
            for symbol in TCP_CONG_BIC TCP_CONG_WESTWOOD TCP_CONG_HTCP; do
                require_config_not_enabled "${symbol}"
            done
            require_config_enabled DEFAULT_CUBIC
            grep -qx 'CONFIG_DEFAULT_TCP_CONG="cubic"' "${BUILD_DIR}/.config" || \
                die "默认 TCP 拥塞控制必须保持 cubic"
            require_config_not_enabled NET_SCH_DEFAULT
        fi
        if [ "${ENABLE_IPSET}" = "1" ]; then
            for symbol in \
                IP_SET IP_SET_BITMAP_IP IP_SET_BITMAP_IPMAC IP_SET_BITMAP_PORT \
                IP_SET_HASH_IP IP_SET_HASH_IPMARK IP_SET_HASH_IPPORT \
                IP_SET_HASH_IPPORTIP IP_SET_HASH_IPPORTNET IP_SET_HASH_IPMAC \
                IP_SET_HASH_MAC IP_SET_HASH_NET IP_SET_HASH_NETNET \
                IP_SET_HASH_NETPORT IP_SET_HASH_NETPORTNET IP_SET_HASH_NETIFACE \
                IP_SET_LIST_SET NETFILTER_XT_SET NET_EMATCH_IPSET; do
                require_config_enabled "${symbol}"
            done
            grep -qx 'CONFIG_IP_SET_MAX=256' "${BUILD_DIR}/.config" || die "CONFIG_IP_SET_MAX 必须固定为 256"
            require_config_not_enabled NF_TABLES
        fi
        for symbol in DMABUF_HEAPS_SYSTEM DMABUF_HEAPS_CMA; do
            require_config_not_enabled "${symbol}"
        done
        for symbol in GUNYAH_QCOM_PLATFORM ARM_SMMU ARM_SMMU_V3 ARM_SMMU_V3_PKVM QCOM_IOMMU; do
            require_config_not_enabled "${symbol}"
        done
        for symbol in GUNYAH GUNYAH_HYPERCALLS GUNYAH_PLATFORM_HOOKS GUNYAH_QCOM_TRUSTED_VM; do
            require_config_enabled "${symbol}"
        done
    fi
    log_success "项目功能与编译配置检查通过"
}

audit_config_snapshot() {
    local config_lines config_sha256
    config_lines="$(wc -l < "${BUILD_DIR}/.config" | tr -d ' ')"
    config_sha256="$(sha256sum "${BUILD_DIR}/.config" | awk '{ print $1 }')"
    audit_compare "config.lines" "${STAGE_CONFIG_LINES}" "${config_lines}"
    audit_compare "config.sha256" "${STAGE_CONFIG_SHA256}" "${config_sha256}"
}

verify_android17_stock_rust_binder_replacement() {
    local symvers="$1" requirements expected_missing actual_missing matching mismatched non_vmlinux
    local requirement_count requirement_sha256 missing_count missing_sha256 match_count
    local cmdline word blacklist="" module_path="kernel/drivers/android/binder/rust_binder.ko" module_object

    require_config_enabled ANDROID_BINDER_IPC_RUST
    require_config_disabled ANDROID_BINDER_IPC
    require_config_enabled CMDLINE_EXTEND
    grep -Fx "${module_path}" "${BUILD_DIR}/modules.builtin" >/dev/null || \
        die "Rust Binder 未进入本次 Image 的 built-in 清单"
    module_object="${module_path#kernel/}"
    ! grep -Fx -e "${module_object}" -e "${module_object%.ko}.o" "${BUILD_DIR}/modules.order" >/dev/null || \
        die "Rust Binder 仍被编译为可加载模块"
    grep -Eq '[[:space:]]__rust_binder_init$' "${BUILD_DIR}/System.map" && \
        grep -Eq '[[:space:]]__rust_binder_initcall$' "${BUILD_DIR}/System.map" || \
        die "vmlinux 缺少 Rust Binder 的内置启动入口"
    ! grep -Eq '[[:space:]]binder_init$' "${BUILD_DIR}/System.map" || \
        die "vmlinux 仍包含 C Binder 启动入口"
    cmdline="$(bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" --state CMDLINE)"
    for word in ${cmdline}; do
        case "${word}" in module_blacklist=*) blacklist="${word#*=}" ;; esac
    done
    case ",${blacklist}," in
        *,rust_binder,*) ;;
        *) die "stock rust_binder.ko 未在符号解析前禁止加载" ;;
    esac

    requirements="${AUDIT_DIR}/rust-binder-requirements.tsv"
    expected_missing="${AUDIT_DIR}/rust-binder-expected-missing.tsv"
    actual_missing="${AUDIT_DIR}/rust-binder-actual-missing.tsv"
    matching="${AUDIT_DIR}/rust-binder-matching.tsv"
    mismatched="${AUDIT_DIR}/rust-binder-crc-mismatch.tsv"
    non_vmlinux="${AUDIT_DIR}/rust-binder-non-vmlinux.tsv"

    grep -Fx "# rust_binder extended requirements: entries=${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT} sha256:${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_SHA256}" \
        "${ANDROID17_STOCK_ABI_FILE}" >/dev/null || \
        die "rust_binder 完整需求身份未绑定到 stock ABI 清单"
    grep -Fx "# rust_binder target result: vmlinux-match=${ANDROID17_STOCK_RUST_BINDER_MATCH_COUNT} missing=${ANDROID17_STOCK_RUST_BINDER_MISSING_COUNT} crc-mismatch=0 non-vmlinux=0 missing-sha256:${ANDROID17_STOCK_RUST_BINDER_MISSING_SHA256}" \
        "${ANDROID17_STOCK_ABI_FILE}" >/dev/null || \
        die "rust_binder 精确例外结果未绑定到 stock ABI 清单"

    awk -F '\t' '
        $1 == "# rust_binder-requirement" {
            if (NF != 3 || $2 !~ /^0x[0-9a-f]{8}$/ ||
                $3 !~ /^[A-Za-z_][A-Za-z0-9_]*$/) bad=1
            else print $2 "\t" $3
        }
        END { exit bad }
    ' "${ANDROID17_STOCK_ABI_FILE}" > "${requirements}" || \
        die "rust_binder 完整需求记录格式非法"
    LC_ALL=C sort -c -t "$(printf '\t')" -k2,2 "${requirements}" || \
        die "rust_binder 完整需求未按符号排序"
    [ -z "$(cut -f2 "${requirements}" | uniq -d | sed -n '1,20p')" ] || \
        die "rust_binder 完整需求存在重复符号"
    requirement_count="$(wc -l < "${requirements}" | tr -d ' ')"
    requirement_sha256="$(sha256sum "${requirements}" | awk '{ print $1 }')"
    audit_compare "hard.rust-binder.requirements.count" \
        "${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT}" "${requirement_count}"
    audit_compare "hard.rust-binder.requirements.sha256" \
        "${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_SHA256}" "${requirement_sha256}"

    awk -F '\t' '
        $1 == "# rust_binder-missing" {
            if (NF != 3 || $2 !~ /^0x[0-9a-f]{8}$/ ||
                $3 !~ /^[A-Za-z_][A-Za-z0-9_]*$/) bad=1
            else print $2 "\t" $3
        }
        END { exit bad }
    ' "${ANDROID17_STOCK_ABI_FILE}" > "${expected_missing}" || \
        die "rust_binder 缺失例外记录格式非法"
    LC_ALL=C sort -c -t "$(printf '\t')" -k2,2 "${expected_missing}" || \
        die "rust_binder 缺失例外未按符号排序"
    [ -z "$(cut -f2 "${expected_missing}" | uniq -d | sed -n '1,20p')" ] || \
        die "rust_binder 缺失例外存在重复符号"
    missing_count="$(wc -l < "${expected_missing}" | tr -d ' ')"
    missing_sha256="$(sha256sum "${expected_missing}" | awk '{ print $1 }')"
    [ "${missing_count}" = "${ANDROID17_STOCK_RUST_BINDER_MISSING_COUNT}" ] || \
        die "rust_binder 缺失例外数量错误: ${missing_count}"
    [ "${missing_sha256}" = "${ANDROID17_STOCK_RUST_BINDER_MISSING_SHA256}" ] || \
        die "rust_binder 缺失例外 SHA-256 不匹配"
    awk -F '\t' '
        NR == FNR { required[$2]=$1; next }
        !($2 in required) || required[$2] != $1 { bad=1 }
        END { exit bad }
    ' "${requirements}" "${expected_missing}" || \
        die "rust_binder 缺失例外不是完整需求的精确子集"

    : > "${actual_missing}"
    : > "${matching}"
    : > "${mismatched}"
    : > "${non_vmlinux}"
    awk -F '\t' \
        -v missing_file="${actual_missing}" \
        -v matching_file="${matching}" \
        -v mismatch_file="${mismatched}" \
        -v non_vmlinux_file="${non_vmlinux}" '
        NR == FNR {
            required[$2]=$1
            order[++count]=$2
            next
        }
        NF == 5 {
            actual_crc[$2]=$1
            provider[$2]=$3
        }
        END {
            for (i=1; i <= count; i++) {
                symbol=order[i]
                if (!(symbol in actual_crc))
                    print required[symbol] "\t" symbol > missing_file
                else if (actual_crc[symbol] != required[symbol])
                    print symbol "\tstock=" required[symbol] "\tbuild=" actual_crc[symbol] > mismatch_file
                else if (provider[symbol] != "vmlinux")
                    print symbol "\tprovider=" provider[symbol] > non_vmlinux_file
                else
                    print required[symbol] "\t" symbol > matching_file
            }
        }
    ' "${requirements}" "${symvers}"

    # The fixed stock module is blocked and replaced, not claimed ABI-compatible.
    # Keep its complete import comparison as evidence; the other OTA consumers
    # still pass the unchanged strict symbol/CRC/provider/namespace closure.
    match_count="$(wc -l < "${matching}" | tr -d ' ')"

    printf 'MATCH\thard.rust-binder.replacement\tbuiltin-and-stock-blocked\tbuiltin-and-stock-blocked\n' \
        >> "${AUDIT_REPORT}"
    printf 'INFO\tunused.stock-rust-binder.match.count\t-\t%s\n' "${match_count}" >> "${AUDIT_REPORT}"
    printf 'INFO\tunused.stock-rust-binder.missing.count\t-\t%s\n' \
        "$(wc -l < "${actual_missing}" | tr -d ' ')" >> "${AUDIT_REPORT}"
    printf 'INFO\tunused.stock-rust-binder.crc-mismatch.count\t-\t%s\n' \
        "$(wc -l < "${mismatched}" | tr -d ' ')" >> "${AUDIT_REPORT}"
    printf 'INFO\tunused.stock-rust-binder.non-vmlinux.count\t-\t%s\n' \
        "$(wc -l < "${non_vmlinux}" | tr -d ' ')" >> "${AUDIT_REPORT}"
    log_success "内置 Rust Binder 与 stock 同名模块屏蔽已验证，保留 stock 原始 ${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT} 项需求审计"
}

verify_android17_stock_abi() {
    local all_symvers="$1" missing_symbols mismatched_symbols
    local stock_tuples stock_tuple_count stock_tuple_sha256
    # 固定输入已在编译前预检；消费时核对身份，避免预检之后被替换。
    [ "$(sha256sum "${ANDROID17_STOCK_ABI_FILE}" | awk '{ print $1 }')" = \
      "${ANDROID17_STOCK_ABI_SHA256}" ] || die "Android 17 stock ABI 清单 SHA-256 不匹配"

    # 清单与已验证的 Module.symvers 都按符号排序。
    missing_symbols="$(LC_ALL=C comm -23 \
        <(awk -F '\t' '!/^#/ && NF { print $2 }' "${ANDROID17_STOCK_ABI_FILE}") \
        <(awk -F '\t' '$3 == "vmlinux" { print $2 }' "${all_symvers}") | \
        sed -n '1,20p')"
    [ -z "${missing_symbols}" ] || \
        die "Android 17 stock 模块依赖的 vmlinux 符号缺失:\n${missing_symbols}"
    mismatched_symbols="$(LC_ALL=C join -t "$(printf '\t')" -1 1 -2 1 \
        <(awk -F '\t' '!/^#/ && NF { print $2 "\t" $1 }' "${ANDROID17_STOCK_ABI_FILE}") \
        <(awk -F '\t' '$3 == "vmlinux" { print $2 "\t" $1 }' "${all_symvers}") | \
        awk -F '\t' '$2 != $3 { print $1 " stock=" $2 " build=" $3 }' | sed -n '1,20p')"
    [ -z "${mismatched_symbols}" ] || \
        die "Android 17 stock 模块所需 vmlinux CRC 不兼容:\n${mismatched_symbols}"

    stock_tuples="${AUDIT_DIR}/stock-required-vmlinux-tuples.tsv"
    awk -F '\t' '
        NR == FNR && !/^#/ && NF { required[$2]=1; next }
        NF == 5 && $3 == "vmlinux" && ($2 in required) {
            namespace=$5
            if (namespace == "") namespace="-"
            printf "%s\t%s\t%s\t%s\t%s\n", $2, $1, $3, $4, namespace
        }
    ' "${ANDROID17_STOCK_ABI_FILE}" "${all_symvers}" > "${stock_tuples}"
    stock_tuple_count="$(wc -l < "${stock_tuples}" | tr -d ' ')"
    stock_tuple_sha256="$(sha256sum "${stock_tuples}" | awk '{ print $1 }')"
    audit_compare "hard.stock-vmlinux-tuples.count" \
        "${ANDROID17_STOCK_ABI_TUPLE_COUNT}" "${stock_tuple_count}"
    audit_compare "hard.stock-vmlinux-tuples.sha256" \
        "${ANDROID17_STOCK_ABI_TUPLE_SHA256}" "${stock_tuple_sha256}"
    python3 "${HOST_WORKSPACE_DIR}/tools/stock_module_exports.py" \
        --manifest "${ANDROID17_STOCK_EXPORTS_FILE}" --abi "${ANDROID17_STOCK_ABI_FILE}" \
        --symvers "${all_symvers}" || die "stock 模块导出清单校验失败或与 vmlinux 同名冲突"
    verify_android17_stock_rust_binder_replacement "${all_symvers}"
    log_success "小米 17 固定 OTA 模块闭包硬门禁通过 (${stock_tuple_count} 个 vmlinux 依赖及完整 tuple)"
}

verify_android17_stock_system_dlkm_identity() {
    [ -f "${ANDROID17_STOCK_SYSTEM_DLKM_FILE}" ] && \
        [ ! -L "${ANDROID17_STOCK_SYSTEM_DLKM_FILE}" ] || \
        die "缺少安全的同 OTA system_dlkm.img: ${ANDROID17_STOCK_SYSTEM_DLKM_FILE}"
    [ "$(stat -c '%s' "${ANDROID17_STOCK_SYSTEM_DLKM_FILE}")" = \
      "${ANDROID17_STOCK_SYSTEM_DLKM_SIZE}" ] || \
        die "system_dlkm.img 大小与固定 OTA 不符"
    [ "$(sha256sum "${ANDROID17_STOCK_SYSTEM_DLKM_FILE}" | awk '{ print $1 }')" = \
      "${ANDROID17_STOCK_SYSTEM_DLKM_SHA256}" ] || \
        die "system_dlkm.img SHA-256 与固定 OTA 不符"
    log_success "同 OTA system_dlkm 大小与固定 SHA-256 匹配"
}

verify_stage_abi() {
    local all_symvers full_vmlinux duplicate_symbols
    local all_export_count all_export_sha256 abi_export_count abi_sha256

    all_symvers="${AUDIT_DIR}/module-symvers.full.tsv"
    full_vmlinux="${AUDIT_DIR}/vmlinux.full.tsv"
    LC_ALL=C awk -F '\t' '
        NF != 5 || $1 !~ /^0x[0-9a-f]{8}$/ ||
        $2 !~ /^[A-Za-z_][A-Za-z0-9_]*$/ || $3 !~ /^[!-~]+$/ ||
        ($4 != "EXPORT_SYMBOL" && $4 != "EXPORT_SYMBOL_GPL") ||
        ($5 != "" && $5 !~ /^[!-~]+$/) { bad=1; next }
        { printf "%s\t%s\t%s\t%s\t%s\n", $1, $2, $3, $4, $5 }
        END { exit bad }
    ' "${BUILD_DIR}/Module.symvers" | LC_ALL=C sort -t "$(printf '\t')" \
        -k2,2 -k3,3 -k1,1 -k4,4 -k5,5 > "${all_symvers}" || \
        die "Module.symvers 五列格式非法"
    duplicate_symbols="$(cut -f2 "${all_symvers}" | uniq -d | sed -n '1,20p')"
    [ -z "${duplicate_symbols}" ] || \
        die "Module.symvers 存在重复符号提供者，拒绝不确定匹配:\n${duplicate_symbols}"
    verify_android17_stock_abi "${all_symvers}"

    awk -F '\t' '$3 == "vmlinux" { print $1 "\t" $2 }' "${all_symvers}" > "${full_vmlinux}"

    all_export_count="$(wc -l < "${all_symvers}" | tr -d ' ')"
    all_export_sha256="$(sha256sum "${all_symvers}" | awk '{ print $1 }')"
    audit_compare "module-symvers.full.count" \
        "${STAGE_ABI_ALL_EXPORT_COUNT}" "${all_export_count}"
    audit_compare "module-symvers.full.sha256" \
        "${STAGE_ABI_ALL_SHA256}" "${all_export_sha256}"

    abi_export_count="$(wc -l < "${full_vmlinux}" | tr -d ' ')"
    abi_sha256="$(sha256sum "${full_vmlinux}" | awk '{ print $1 }')"
    audit_compare "vmlinux.exports.full.count" \
        "${STAGE_ABI_EXPORT_COUNT}" "${abi_export_count}"
    audit_compare "vmlinux.exports.full.sha256" \
        "${STAGE_ABI_SHA256}" "${abi_sha256}"

    audit_vendor_symbols "${all_symvers}"
    audit_full_stg "${full_vmlinux}"
    log_success "固定 OTA 模块闭包通过；全量审计结果保存在 ${AUDIT_DIR}"
}

audit_vendor_symbols() {
    local all_symvers="$1" vendor_count vendor_sha256
    local vendor_names="${AUDIT_DIR}/vendor-symbol-list.full.txt"
    local vendor_map="${AUDIT_DIR}/module-symvers.by-symbol.tsv"
    local vendor_crc="${AUDIT_DIR}/vendor-kmi.full.tsv"
    # 未导出的名单条目以 '-' 记录，无需再生成单独的缺失名单。
    if awk '/^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*$/ {
            gsub(/^[[:space:]]+|[[:space:]]+$/, ""); print
        }' "${COMMON_DIR}/gki/aarch64/symbols/qcom" \
           "${COMMON_DIR}/gki/aarch64/symbols/xiaomi" | LC_ALL=C sort -u > "${vendor_names}" &&
        [ -s "${vendor_names}" ] &&
        awk -F '\t' '{ print $2 "\t" $1 }' "${all_symvers}" > "${vendor_map}" &&
        LC_ALL=C join -t $'\t' -a 1 -e '-' -o 1.1,2.2 "${vendor_names}" "${vendor_map}" | \
            awk -F '\t' '{ print $2 "\t" $1 }' > "${vendor_crc}" &&
        vendor_count="$(wc -l < "${vendor_crc}" | tr -d ' ')" &&
        [ "${vendor_count}" = "$(wc -l < "${vendor_names}" | tr -d ' ')" ] &&
        vendor_sha256="$(sha256sum "${vendor_crc}" | awk '{ print $1 }')"; then
        audit_compare "vendor-kmi.full.count" "${VENDOR_KMI_BASELINE_COUNT}" "${vendor_count}"
        audit_compare "vendor-kmi.full.sha256" "${VENDOR_KMI_BASELINE_SHA256}" "${vendor_sha256}"
    else
        audit_warn "vendor-kmi.full" '无法生成完整 QCOM/Xiaomi 名单快照'
    fi
}

audit_full_stg() {
    local full_vmlinux="$1" abi_stg_symbol_count abi_stg_sha256
    local stg_bin="${CI_TOOLCHAIN_DIR}/build-tools/bin/stg"
    local abi_stg_filter="${AUDIT_DIR}/abi-exported-symbols"
    local abi_stg="${AUDIT_DIR}/abi-exported.stg"
    # 独立运行也限制提取时间；CI 另为强制终止和后续归档、打包留出余量。
    local budget=300 kill_grace=5 packaging_reserve=180 available
    if [[ -n "${CI_BUILD_DEADLINE:-}" ]]; then
        if ! [[ "${CI_BUILD_DEADLINE}" =~ ^[1-9][0-9]{0,9}$ ]]; then
            audit_warn "stg.full" 'CI 截止时间无效，跳过 STG 提取'
            return 0
        fi
        available=$((CI_BUILD_DEADLINE - $(date +%s) - kill_grace - packaging_reserve))
        if (( available <= 0 )); then
            audit_warn "stg.full" 'CI 剩余时间已留给归档和打包，跳过 STG 提取'
            return 0
        fi
        if (( available < budget )); then budget=${available}; fi
    fi
    if [ ! -x "${stg_bin}" ]; then
        audit_warn "stg.full" 'STG 提取工具不可用'
    elif printf '[abi_symbol_list]\n' > "${abi_stg_filter}" &&
        awk -F '\t' '{ print "  " $2 }' "${full_vmlinux}" >> "${abi_stg_filter}" &&
        timeout --kill-after="${kill_grace}s" "${budget}s" "${stg_bin}" --elf "${BUILD_DIR}/vmlinux" \
            --symbols ":${abi_stg_filter}" --output "${abi_stg}" 2> "${AUDIT_DIR}/stg.stderr" &&
        # 先核对本次过滤名单；历史摘要相同不能证明新导出没有漏提。
        abi_stg_symbol_count="$(LC_ALL=C awk -F '\t' '
            NR == FNR { required[$2]=1; next }
            /^elf_symbol \{$/ { if (inside) bad=1; inside=1; name=""; next }
            inside && /^  name: / {
                if (name != "" || $0 !~ /^  name: "[A-Za-z_][A-Za-z0-9_]*"$/) bad=1
                name=substr($0, 10, length($0)-10); next
            }
            inside && /^}$/ {
                if (!(name in required)) bad=1; else delete required[name]
                count++; inside=0
            }
            END { if (bad || inside || !count || length(required)) exit 1; print count }
        ' "${full_vmlinux}" "${abi_stg}")" &&
        abi_stg_sha256="$(sha256sum "${abi_stg}" | awk '{ print $1 }')"; then
        audit_compare "stg.full.count" "${STAGE_ABI_EXPORT_COUNT}" "${abi_stg_symbol_count}"
        audit_compare "stg.full.sha256" "${STAGE_ABI_STG_SHA256}" "${abi_stg_sha256}"
    else
        case "$?" in
            124|137) audit_warn "stg.full" "STG 提取超时或被终止（预算 ${budget} 秒），未作参考比对" ;;
            *) audit_warn "stg.full" 'STG 提取失败或未完整覆盖本次 vmlinux 导出，未作参考比对' ;;
        esac
    fi
}

enable_project_ccache() {
    [ "${ENABLE_CCACHE:-0}" = 1 ] && command -v ccache >/dev/null 2>&1 || return 1
    prepare_workspace_directory work/cache/ccache
    export CCACHE_DIR="${PREPARED_DIRECTORY}"
    export CCACHE_COMPRESS=1 CCACHE_HASHDIR=1 CCACHE_SLOPPINESS=''
    export CCACHE_MAXSIZE="${CCACHE_MAX_SIZE:?缺少 ccache 容量上限}"
}

SCRIPT_SOURCE="${BASH_SOURCE[0]:-$0}"
HOST_WORKSPACE_DIR="$(cd "$(dirname "${SCRIPT_SOURCE}")/.." && pwd -P)"

[ -f "${HOST_WORKSPACE_DIR}/.env" ] || die "缺少受版本控制的 .env"
load_env_file "${HOST_WORKSPACE_DIR}/.env"
[ "${ENABLE_KERNELSU:-0}" = "1" ] || \
    die "Luna 固定构建只支持 ENABLE_KERNELSU=1；拒绝未审计的第二套产品矩阵"
[ "${ENABLE_SUSFS:-0}" = "1" ] || \
    die "Luna 固定构建只支持 ENABLE_SUSFS=1；拒绝未审计的第二套产品矩阵"

ARTIFACT_MANIFEST_NAME=".build-artifacts"

BUILD_OUTPUT_DIR="${BUILD_OUTPUT_DIR:-kernel_out}"
PRODUCT_DIR=""

resolve_project_identity
resolve_build_id
prepare_release_directories
trap 'finish_work_history "$?"' EXIT

KERNEL_REPO="${KERNEL_REPO:-https://github.com/MiCode/Xiaomi_Kernel_OpenSource.git}"
KERNEL_COMMIT="${KERNEL_COMMIT:-45705be1220b4cfa8100516ad86711656c0b634e}"
SOC_DIR="$(resolve_workspace_path "${SOC_SOURCE_DIR:-sources/xiaomi_sm8850_soc}")"
COMMON_REPO="${COMMON_REPO:-https://android.googlesource.com/kernel/common}"
COMMON_COMMIT="${COMMON_COMMIT:-b2cdfe5a0a81aee4c60e952f35957cfcfe1ca29f}"
COMMON_DIR="$(resolve_workspace_path "${COMMON_SOURCE_DIR:-sources/aosp_common_6.12.92_kmi6_2026-09_r22}")"
TEGRA_MC_KMI_PATCH_FILE="${HOST_WORKSPACE_DIR}/${TEGRA_MC_KMI_PATCH:-patches/kmi/tegra-mc-opaque-pointer-kmi-r21.patch}"
TEGRA_MC_KMI_PATCH_SHA256="${TEGRA_MC_KMI_PATCH_SHA256:-ed862fd9b766ba5ee47baef59b4f6485c9ee8545c5a3270f2f58258082a9a792}"
TEGRA_MC_KMI_PATCH_ID="${TEGRA_MC_KMI_PATCH_ID:-120d76a884b594c227377b034f0eecf1071b5b91}"
ENABLE_KERNELSU="${ENABLE_KERNELSU:-0}"
KSU_REPO="${KSU_REPO:-https://github.com/tiann/KernelSU.git}"
KSU_REF="${KSU_REF:-main}"
KSU_COMMIT="${KSU_COMMIT:-64b69190d1afabf23262391cb55149ce078904ff}"
KSU_DIR="$(resolve_workspace_path "${KSU_SOURCE_DIR:-sources/kernelsu}")"
KSU_INTEGRATION_MODE="${KSU_INTEGRATION_MODE:-builtin}"
KSU_GIT_VERSION_COUNT="${KSU_GIT_VERSION_COUNT:-2772}"
KSU_VERSION_CODE="${KSU_VERSION_CODE:-32772}"
KSU_ENHANCED_SECURITY_REMOVAL_COMMIT="${KSU_ENHANCED_SECURITY_REMOVAL_COMMIT:-1b6e2ed6b38dad1c8af90402a82ed2f752b05cfa}"
ENABLE_SUSFS="${ENABLE_SUSFS:-0}"
SUSFS_REPO="${SUSFS_REPO:-https://gitlab.com/simonpunk/susfs4ksu.git}"
SUSFS_REF="${SUSFS_REF:-gki-android16-6.12}"
SUSFS_COMMIT="${SUSFS_COMMIT:-d76cbfa9b467183868bccb0dc7e202e6eefb4327}"
SUSFS_DIR="$(resolve_workspace_path "${SUSFS_SOURCE_DIR:-sources/susfs4ksu}")"
SUSFS_LOG_POLICY_PATCH_FILE="${HOST_WORKSPACE_DIR}/${SUSFS_LOG_POLICY_PATCH}"
ENABLE_BBG="${ENABLE_BBG:-0}"
BBG_REPO="${BBG_REPO:-https://github.com/vc-teahouse/Baseband-guard.git}"
BBG_REF="${BBG_REF:-main}"
BBG_COMMIT="${BBG_COMMIT:-48d9fdea643bcb41d204541400e9d8656b97a54f}"
BBG_DIR="$(resolve_workspace_path "${BBG_SOURCE_DIR:-sources/baseband_guard}")"
BBG_LSM_COUNT_PATCH="${HOST_WORKSPACE_DIR}/${BBG_LSM_COUNT_PATCH:-patches/bbg/aosp-6.12.69-lsm-count.patch}"
BBG_LSM_COUNT_PATCH_SHA256="${BBG_LSM_COUNT_PATCH_SHA256:-f3792ead7a5dfd1b813e3260a2840e16a2eba548ca6a7c7e72f9bf144c9b30a1}"
BBG_LSM_COUNT_PATCH_ID="${BBG_LSM_COUNT_PATCH_ID:-d52557f81ce48d80782f0419c437de33f16c07c1}"
BBG_LUNA_FIX_PATCH="${HOST_WORKSPACE_DIR}/${BBG_LUNA_FIX_PATCH:-}"
BBG_LUNA_FIX_PATCH_SHA256="${BBG_LUNA_FIX_PATCH_SHA256:-}"
BBG_LUNA_FIX_PATCH_ID="${BBG_LUNA_FIX_PATCH_ID:-}"
BBG_COMMON_CREDENTIAL_PATCH="${HOST_WORKSPACE_DIR}/${BBG_COMMON_CREDENTIAL_PATCH:-patches/bbg/aosp-6.12.69-credential-api.patch}"
BBG_COMMON_CREDENTIAL_PATCH_SHA256="${BBG_COMMON_CREDENTIAL_PATCH_SHA256:-2898be21ea20f4b80cacb12459f0e3cab25faff25921a9b81bae0d9226ab42be}"
BBG_COMMON_CREDENTIAL_PATCH_ID="${BBG_COMMON_CREDENTIAL_PATCH_ID:-a770f38f4f9c7a1a14e7cf46b81bfa1f6a7db897}"
BBG_KSU_CREDENTIAL_PATCH="${HOST_WORKSPACE_DIR}/${BBG_KSU_CREDENTIAL_PATCH:-patches/bbg/kernelsu-75e179d3-credential-marking.patch}"
BBG_KSU_CREDENTIAL_PATCH_SHA256="${BBG_KSU_CREDENTIAL_PATCH_SHA256:-c2a3a8cb62f77cdf663be0dc0c214b5bc225f65c15598ad20553d57dc865e3e0}"
BBG_KSU_CREDENTIAL_PATCH_ID="${BBG_KSU_CREDENTIAL_PATCH_ID:-2eec8ddd3b3257dd38e7ed342eb83a17191f972b}"
BBG_TRACKED_DIFF_SHA256="${BBG_TRACKED_DIFF_SHA256:-}"
ENABLE_STAGE4_FS="${ENABLE_STAGE4_FS:-0}"
ENABLE_F2FS_ACL_ENTRY_BOUNDS_FIX="${ENABLE_F2FS_ACL_ENTRY_BOUNDS_FIX:-0}"
F2FS_ACL_ENTRY_BOUNDS_STABLE_COMMIT="${F2FS_ACL_ENTRY_BOUNDS_STABLE_COMMIT:-aba4f94ac1832c7299c33e1b4fe5f87eef6dc8f1}"
F2FS_ACL_ENTRY_BOUNDS_PATCH_ID="${F2FS_ACL_ENTRY_BOUNDS_PATCH_ID:-3021795cf81293828302c01bb7d52bb4d52a7259}"
ENABLE_F2FS_LISTXATTR_BOUNDS_FIX="${ENABLE_F2FS_LISTXATTR_BOUNDS_FIX:-0}"
F2FS_LISTXATTR_BOUNDS_STABLE_COMMIT="${F2FS_LISTXATTR_BOUNDS_STABLE_COMMIT:-7dd01f7d0291583e3e5420c95c7d584e114899bd}"
F2FS_LISTXATTR_BOUNDS_PATCH_ID="${F2FS_LISTXATTR_BOUNDS_PATCH_ID:-daaf1f38e2ef4939e6981e7a563c1a488225a11c}"
ENABLE_BLKCG_RSTAT_RELEASE_FIX="${ENABLE_BLKCG_RSTAT_RELEASE_FIX:-0}"
BLKCG_RSTAT_RELEASE_STABLE_COMMIT="${BLKCG_RSTAT_RELEASE_STABLE_COMMIT:-bbebd9425cad3573d1527441753899b926525a0f}"
BLKCG_RSTAT_RELEASE_PATCH_ID="${BLKCG_RSTAT_RELEASE_PATCH_ID:-5149120b23c377e425b11bfdcb1933e39245a1c7}"
ENABLE_F2FS_FOREGROUND_GC_DEADLOCK_FIX="${ENABLE_F2FS_FOREGROUND_GC_DEADLOCK_FIX:-0}"
F2FS_FOREGROUND_GC_DEADLOCK_STABLE_COMMIT="${F2FS_FOREGROUND_GC_DEADLOCK_STABLE_COMMIT:-44480f7e3f8369671452c0d262831c51aa5a9c20}"
F2FS_FOREGROUND_GC_DEADLOCK_PATCH_ID="${F2FS_FOREGROUND_GC_DEADLOCK_PATCH_ID:-8d86d1f0ff47ad109628af8462bd4506c81dd4f6}"
F2FS_GC_MERGE_DEADLOCK_STABLE_COMMIT="${F2FS_GC_MERGE_DEADLOCK_STABLE_COMMIT:-b885c7783c19c36c7bf899492a0bffcd68afa8c7}"
F2FS_GC_MERGE_DEADLOCK_PATCH_ID="${F2FS_GC_MERGE_DEADLOCK_PATCH_ID:-f1e7da7bf78fadbfd5f41ae8f1d1b196ee96b98d}"
F2FS_FOREGROUND_GC_PATCH_FILE="${HOST_WORKSPACE_DIR}/${F2FS_FOREGROUND_GC_PATCH:-patches/backports/f2fs-foreground-gc-deadlock-r21.patch}"
F2FS_FOREGROUND_GC_PATCH_SHA256="${F2FS_FOREGROUND_GC_PATCH_SHA256:?缺少 F2FS foreground GC 补丁摘要 pin}"
F2FS_FOREGROUND_GC_PATCH_ID="${F2FS_FOREGROUND_GC_PATCH_ID:-70442d9fb39ac24622e33231473817e5dc60249b}"
ENABLE_TIMER_BASE_FAST_PATH="${ENABLE_TIMER_BASE_FAST_PATH:-0}"
TIMER_BASE_FAST_PATH_COMMIT="${TIMER_BASE_FAST_PATH_COMMIT:-3ec955713d9617059d2fc8f2816d0b95ace72256}"
TIMER_BASE_FAST_PATH_COMMIT_DATE="${TIMER_BASE_FAST_PATH_COMMIT_DATE:-2025-01-16}"
TIMER_BASE_FAST_PATH_PATCH_ID="${TIMER_BASE_FAST_PATH_PATCH_ID:-68dca003ed5b13fb40d3b777155c6568438563ef}"
ENABLE_F2FS_DIO_OVERWRITE_FAST_PATH="${ENABLE_F2FS_DIO_OVERWRITE_FAST_PATH:-0}"
F2FS_DIO_OVERWRITE_FAST_PATH_COMMIT="${F2FS_DIO_OVERWRITE_FAST_PATH_COMMIT:-d860974a7e38d35e9e2c4dc8a9f4223b38b6ad99}"
F2FS_DIO_OVERWRITE_FAST_PATH_PATCH_ID="${F2FS_DIO_OVERWRITE_FAST_PATH_PATCH_ID:-fec231f96375f0622cf9bd9427ef2baf5614ac03}"
ENABLE_BLK_WBT_DONE_FAST_PATH="${ENABLE_BLK_WBT_DONE_FAST_PATH:-0}"
BLK_WBT_DONE_FAST_PATH_COMMIT="${BLK_WBT_DONE_FAST_PATH_COMMIT:-d8b96a79622e03813c221450498ca9742704ebf2}"
BLK_WBT_DONE_FAST_PATH_PATCH_ID="${BLK_WBT_DONE_FAST_PATH_PATCH_ID:-097d27325d53feb894b26bb0c7e152fca314e7b9}"
ENABLE_MEMCG_RSTAT_FAST_PATH="${ENABLE_MEMCG_RSTAT_FAST_PATH:-0}"
MEMCG_RSTAT_FAST_PATH_COMMIT="${MEMCG_RSTAT_FAST_PATH_COMMIT:-60cada258dfe3694e15c4539259173c37bd5f1fe}"
MEMCG_RSTAT_FAST_PATH_PATCH_ID="${MEMCG_RSTAT_FAST_PATH_PATCH_ID:-5b12701394b4f6a128f5456e3bd8fed4f8740c27}"
ENABLE_TCP_RECV_MSTAMP_FAST_PATH="${ENABLE_TCP_RECV_MSTAMP_FAST_PATH:-0}"
TCP_RECV_MSTAMP_FAST_PATH_COMMIT="${TCP_RECV_MSTAMP_FAST_PATH_COMMIT:-0ae1ac7335ca2328c42fbbe2b71bc9c3fc8e65d9}"
TCP_RECV_MSTAMP_FAST_PATH_PATCH_ID="${TCP_RECV_MSTAMP_FAST_PATH_PATCH_ID:-66387ee17b01507a8f2a2b6537c9f7e22c86b509}"
ENABLE_IPV6_MLD_UAF_FIX="${ENABLE_IPV6_MLD_UAF_FIX:-0}"
IPV6_MLD_UAF_FIX_COMMIT="${IPV6_MLD_UAF_FIX_COMMIT:-791c91dc7a9dfb2457d5e29b8216a6484b9c4b40}"
IPV6_MLD_UAF_FIX_PATCH_ID="${IPV6_MLD_UAF_FIX_PATCH_ID:-1358ebc3d619657f50c2f0f50f5408f60ea5b732}"
ENABLE_IPV6_MLD_DELAYED_WORK_UAF_FIX="${ENABLE_IPV6_MLD_DELAYED_WORK_UAF_FIX:-0}"
IPV6_MLD_DELAYED_WORK_STABLE_COMMIT="${IPV6_MLD_DELAYED_WORK_STABLE_COMMIT:-ebbebf6cee950d7f1c81990256c0eae9e62572ae}"
IPV6_MLD_DELAYED_WORK_UPSTREAM_COMMIT="${IPV6_MLD_DELAYED_WORK_UPSTREAM_COMMIT:-9b26518b6896a16b809b1e42986f4ebac7bccc1e}"
IPV6_MLD_DELAYED_WORK_COMMIT_DATE="${IPV6_MLD_DELAYED_WORK_COMMIT_DATE:-2026-07-24}"
IPV6_MLD_DELAYED_WORK_OFFICIAL_PATCH_ID="${IPV6_MLD_DELAYED_WORK_OFFICIAL_PATCH_ID:-4fcf3ce5ec83da4c8203e344d896802035700c78}"
IPV6_MLD_DELAYED_WORK_PATCH="${IPV6_MLD_DELAYED_WORK_PATCH:-patches/backports/ipv6-mld-delayed-work-uaf-r21.patch}"
IPV6_MLD_DELAYED_WORK_PATCH_SHA256="${IPV6_MLD_DELAYED_WORK_PATCH_SHA256:-7bd3339c3a5db6b1aa034585a5bb5eb53d90a0ac98775e5bdfc941547d5c1c5b}"
IPV6_MLD_DELAYED_WORK_PATCH_ID="${IPV6_MLD_DELAYED_WORK_PATCH_ID:-8d28904741b04eefe83489706946e55a0682fe08}"
IPV6_MLD_DELAYED_WORK_PATCH_FILE="${HOST_WORKSPACE_DIR}/${IPV6_MLD_DELAYED_WORK_PATCH}"
COMMON_BASE_TRACKED_DIFF_SHA256="${COMMON_BASE_TRACKED_DIFF_SHA256:-}"
KSU_TRACKED_DIFF_SHA256="${KSU_TRACKED_DIFF_SHA256:-}"
ENABLE_STAGE5_NAMESPACES="${ENABLE_STAGE5_NAMESPACES:-0}"
ENABLE_STAGE5_NETWORK="${ENABLE_STAGE5_NETWORK:-0}"
ENABLE_IPSET="${ENABLE_IPSET:-0}"
XIAOMI_ACK_BRANCH="${XIAOMI_ACK_BRANCH:-android16-6.12-2025-06_r8}"
XIAOMI_ACK_COMMIT="${XIAOMI_ACK_COMMIT:-f1bdb13583da85a47fcf1632a78ef52d6e6da651}"

BACKPORT_BUNDLE_LIBRARY=1 . "${HOST_WORKSPACE_DIR}/patches/backport_manifest.sh"
verify_backport_bundle "${HOST_WORKSPACE_DIR}"
verify_repo_identity "Xiaomi popsicle soc-repo" "${SOC_DIR}" "${KERNEL_REPO}" "${KERNEL_COMMIT}"
verify_repo_identity "Android 16 GKI common 九月 KMI6" "${COMMON_DIR}" "${COMMON_REPO}" "${COMMON_COMMIT}" "0"
[ "$(sed -n 's/^VERSION = //p' "${COMMON_DIR}/Makefile").$(sed -n 's/^PATCHLEVEL = //p' "${COMMON_DIR}/Makefile").$(sed -n 's/^SUBLEVEL = //p' "${COMMON_DIR}/Makefile")" = "${COMMON_VERSION:?缺少 COMMON_VERSION}" ] || \
    die "GKI common 版本不是 ${COMMON_VERSION}"
[ "$(sed -n 's/^KMI_GENERATION=//p' "${COMMON_DIR}/build.config.constants")" = "6" ] || \
    die "GKI common KMI generation 不是 6"
verify_first_batch_linux_backports
verify_second_batch_backports
verify_memcg_rstat_fast_path
verify_tcp_recv_mstamp_fast_path
verify_ipv6_mld_uaf_fix
verify_ipv6_mld_delayed_work_uaf_fix
verify_android17_selected_fixes
[ "${ENABLE_SELECTED_BACKPORTS:-0}" != "1" ] || \
    bash "${HOST_WORKSPACE_DIR}/patches/backport_manifest.sh" verify-applied "${COMMON_DIR}"
[ "${ENABLE_KERNELSU}" != "1" ] || verify_kernelsu_source_state
KSU_MANAGER_APK="$(python3 "${HOST_WORKSPACE_DIR}/tools/ksu_manager.py" check \
    --workspace "${HOST_WORKSPACE_DIR}" --ksu-dir "${KSU_DIR}")" || \
    die "官方 KernelSU Manager 缺失或校验失败，请先运行 patches/init.sh"
[ "${ENABLE_SUSFS}" != "1" ] || verify_susfs_source_state
[ "${ENABLE_BBG}" != "1" ] || verify_bbg_source_state
[ "$(sed -n '1p' "${SOC_DIR}/android/ACK_SHA")" = "${XIAOMI_ACK_COMMIT}" ] || die "小米 ACK_SHA commit 已变化"
[ "$(sed -n '2p' "${SOC_DIR}/android/ACK_SHA")" = "${XIAOMI_ACK_BRANCH}" ] || die "小米 ACK_SHA tag 已变化"

BUILD_JOBS="$(detect_cpu_count)"
BUILD_DIR="$(resolve_workspace_path "${BUILD_DIR:-work/cache/kernel/sm8850-oryon1-kmi6-2026-09}")"
LUNA_MODULE_BLACKLIST="${LUNA_MODULE_BLACKLIST:-}"
STAGE_CONFIG_LINES="${STAGE_CONFIG_LINES:-}"
STAGE_CONFIG_SHA256="${STAGE_CONFIG_SHA256:-}"
STAGE_MODULE_COUNT="${STAGE_MODULE_COUNT:-}"
STAGE_MODULES_ORDER_SHA256="${STAGE_MODULES_ORDER_SHA256:-}"
VENDOR_KMI_BASELINE_COUNT="${VENDOR_KMI_BASELINE_COUNT-}"
VENDOR_KMI_BASELINE_SHA256="${VENDOR_KMI_BASELINE_SHA256-}"
STAGE_ABI_EXPORT_COUNT="${STAGE_ABI_EXPORT_COUNT:-}"
STAGE_ABI_SHA256="${STAGE_ABI_SHA256:-}"
STAGE_ABI_STG_SHA256="${STAGE_ABI_STG_SHA256:-}"
STAGE_ABI_ALL_EXPORT_COUNT="${STAGE_ABI_ALL_EXPORT_COUNT:-}"
STAGE_ABI_ALL_SHA256="${STAGE_ABI_ALL_SHA256:-}"
ANDROID17_STOCK_ABI_FILE="$(resolve_workspace_path "${ANDROID17_STOCK_ABI_MANIFEST:-abi/xiaomi17-android17-stock-common-abi.tsv}")"
ANDROID17_STOCK_EXPORTS_FILE="$(dirname -- "${ANDROID17_STOCK_ABI_FILE}")/xiaomi17-android17-stock-module-exports.tsv"
ANDROID17_STOCK_ABI_COUNT="${ANDROID17_STOCK_ABI_COUNT:-}"
ANDROID17_STOCK_ABI_SHA256="${ANDROID17_STOCK_ABI_SHA256:-}"
ANDROID17_STOCK_ABI_TUPLE_COUNT="${ANDROID17_STOCK_ABI_TUPLE_COUNT:-}"
ANDROID17_STOCK_ABI_TUPLE_SHA256="${ANDROID17_STOCK_ABI_TUPLE_SHA256:-}"
ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT="${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT:-}"
ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_SHA256="${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_SHA256:-}"
ANDROID17_STOCK_RUST_BINDER_MATCH_COUNT="${ANDROID17_STOCK_RUST_BINDER_MATCH_COUNT:-}"
ANDROID17_STOCK_RUST_BINDER_MISSING_COUNT="${ANDROID17_STOCK_RUST_BINDER_MISSING_COUNT:-}"
ANDROID17_STOCK_RUST_BINDER_MISSING_SHA256="${ANDROID17_STOCK_RUST_BINDER_MISSING_SHA256:-}"
ANDROID17_STOCK_MODULE_VERMAGIC_SUFFIX="${ANDROID17_STOCK_MODULE_VERMAGIC_SUFFIX:-}"
ANDROID17_STOCK_MODULE_COUNT="${ANDROID17_STOCK_MODULE_COUNT:-}"
ANDROID17_STOCK_MODULES_ORDER_SHA256="${ANDROID17_STOCK_MODULES_ORDER_SHA256:-}"
ANDROID17_STOCK_SYSTEM_DLKM_FILE="$(resolve_workspace_path "${ANDROID17_STOCK_SYSTEM_DLKM_IMAGE:?缺少固定 OTA system_dlkm 镜像路径 pin}")"
ANDROID17_STOCK_SYSTEM_DLKM_SHA256="${ANDROID17_STOCK_SYSTEM_DLKM_SHA256:-}"
ANDROID17_STOCK_SYSTEM_DLKM_SIZE="${ANDROID17_STOCK_SYSTEM_DLKM_SIZE:-}"
ANDROID17_STOCK_SYSTEM_DLKM_RELEASE="${ANDROID17_STOCK_SYSTEM_DLKM_RELEASE:-}"
ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT="${ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT:-}"
KERNEL_LOCALVERSION="-android16-luna-g${LUNA_PROJECT_SHORT}-4k"
KERNEL_BUILD_USER="${KERNEL_BUILD_USER:-luna}"
KERNEL_BUILD_HOST="${KERNEL_BUILD_HOST:-luna-build}"
KERNEL_BUILD_TIMESTAMP="${KERNEL_BUILD_TIMESTAMP:-2026-12-08 01:47:00 -0800}"
KERNEL_BUILD_VERSION="${KERNEL_BUILD_VERSION:-1}"
AK3_BOOT_PARTITION_SIZE="${AK3_BOOT_PARTITION_SIZE:-100663296}"
AK3_UPSTREAM_COMMIT="${AK3_UPSTREAM_COMMIT:-}"
AK3_ARM64_TOOLS_COMMIT="${AK3_ARM64_TOOLS_COMMIT:-}"
AK3_BUSYBOX_SHA256="${AK3_BUSYBOX_SHA256:-}"
AK3_ANYKERNEL_SH_SHA256="${AK3_ANYKERNEL_SH_SHA256:-}"
AK3_UPDATE_BINARY_SHA256="${AK3_UPDATE_BINARY_SHA256:-}"
AK3_UPDATER_SCRIPT_SHA256="${AK3_UPDATER_SCRIPT_SHA256:-}"
AK3_CORE_SHA256="${AK3_CORE_SHA256:-}"
AK3_LICENSE_SHA256="${AK3_LICENSE_SHA256:-}"
AK3_LUNA_PATCH_SHA256="${AK3_LUNA_PATCH_SHA256:-}"
AK3_LUNA_ANYKERNEL_SH_SHA256="${AK3_LUNA_ANYKERNEL_SH_SHA256:-}"
AK3_LUNA_UPDATE_BINARY_SHA256="${AK3_LUNA_UPDATE_BINARY_SHA256:-}"
AK3_LUNA_UPDATER_SCRIPT_SHA256="${AK3_LUNA_UPDATER_SCRIPT_SHA256:-}"
AK3_LUNA_CORE_SHA256="${AK3_LUNA_CORE_SHA256:-}"
MAGISK_VERSION="${MAGISK_VERSION:-31.1}"
MAGISK_COMMIT="${MAGISK_COMMIT:-0972f67d97f9b6302b67c5171283330c74114b4a}"
MAGISKBOOT_ARM64_SHA256="${MAGISKBOOT_ARM64_SHA256:-97e9ec75731103d31c9e1effca7a50c6444309ce8f78c2ec27e9fe721da4bb54}"
[ "${KERNEL_BUILD_USER}" = "luna" ] || die "内核构建用户必须固定为 luna"
[ "${KERNEL_BUILD_HOST}" = "luna-build" ] || die "内核构建主机标识必须固定为 luna-build"
[ "${KERNEL_BUILD_TIMESTAMP}" = "$(git -C "${COMMON_DIR}" show -s --format=%ci "${COMMON_COMMIT}")" ] || die "内核构建时间必须固定为 common 提交时间"
[ "${KERNEL_BUILD_VERSION}" = "1" ] || die "内核构建版本必须固定为 1"
[ "${AK3_BOOT_PARTITION_SIZE}" = "100663296" ] || die "小米 17 boot 分区容量必须固定为 100663296 字节"
[[ "${AK3_UPSTREAM_COMMIT}" =~ ^[0-9a-f]{40}$ ]] || die "AnyKernel3 脚本 commit 格式错误"
[[ "${AK3_ARM64_TOOLS_COMMIT}" =~ ^[0-9a-f]{40}$ ]] || die "AnyKernel3 工具 commit 格式错误"
for ak3_sha256 in \
    "${AK3_BUSYBOX_SHA256}" \
    "${AK3_ANYKERNEL_SH_SHA256}" \
    "${AK3_UPDATE_BINARY_SHA256}" \
    "${AK3_UPDATER_SCRIPT_SHA256}" \
    "${AK3_CORE_SHA256}" \
    "${AK3_LICENSE_SHA256}" \
    "${AK3_LUNA_PATCH_SHA256}" \
    "${AK3_LUNA_ANYKERNEL_SH_SHA256}" \
    "${AK3_LUNA_UPDATE_BINARY_SHA256}" \
    "${AK3_LUNA_UPDATER_SCRIPT_SHA256}" \
    "${AK3_LUNA_CORE_SHA256}"; do
    [[ "${ak3_sha256}" =~ ^[0-9a-f]{64}$ ]] || die "AnyKernel3 SHA-256 pin 格式错误"
done
[[ "${MAGISK_COMMIT}" =~ ^[0-9a-f]{40}$ ]] || die "Magisk commit 格式错误"
[[ "${MAGISKBOOT_ARM64_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "arm64 magiskboot SHA-256 格式错误"
[[ "${COMMON_BASE_TRACKED_DIFF_SHA256}" =~ ^[0-9a-f]{64}$ ]] || \
    die "GKI common 基础差异快照格式错误或尚未固定"
[[ "${KSU_TRACKED_DIFF_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "KernelSU 精确差异快照格式错误或尚未固定"
[[ "${ANDROID17_STOCK_ABI_COUNT}" =~ ^[1-9][0-9]*$ ]] || die "Android 17 stock ABI 数量快照格式错误"
[[ "${ANDROID17_STOCK_ABI_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "Android 17 stock ABI SHA-256 快照格式错误"
[[ "${ANDROID17_STOCK_ABI_TUPLE_COUNT}" =~ ^[1-9][0-9]*$ ]] || die "Android 17 stock ABI tuple 数量格式错误"
[[ "${ANDROID17_STOCK_ABI_TUPLE_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "Android 17 stock ABI tuple SHA-256 格式错误"
[ "${ANDROID17_STOCK_ABI_TUPLE_COUNT}" = "${ANDROID17_STOCK_ABI_COUNT}" ] || \
    die "Android 17 stock ABI tuple 数量未覆盖全部清单依赖"
[[ "${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT}" =~ ^[1-9][0-9]*$ ]] || \
    die "rust_binder 完整需求数量格式错误"
[[ "${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_SHA256}" =~ ^[0-9a-f]{64}$ ]] || \
    die "rust_binder 完整需求 SHA-256 格式错误"
[[ "${ANDROID17_STOCK_RUST_BINDER_MATCH_COUNT}" =~ ^[1-9][0-9]*$ ]] || \
    die "rust_binder 匹配数量格式错误"
[[ "${ANDROID17_STOCK_RUST_BINDER_MISSING_COUNT}" =~ ^[1-9][0-9]*$ ]] || \
    die "rust_binder 缺失数量格式错误"
[[ "${ANDROID17_STOCK_RUST_BINDER_MISSING_SHA256}" =~ ^[0-9a-f]{64}$ ]] || \
    die "rust_binder 缺失 SHA-256 格式错误"
[ "$((ANDROID17_STOCK_RUST_BINDER_MATCH_COUNT + ANDROID17_STOCK_RUST_BINDER_MISSING_COUNT))" = \
  "${ANDROID17_STOCK_RUST_BINDER_REQUIREMENT_COUNT}" ] || \
    die "rust_binder 匹配与缺失数量未覆盖完整需求"
[ "${ANDROID17_STOCK_MODULE_VERMAGIC_SUFFIX}" = "SMP preempt mod_unload modversions aarch64" ] || \
    die "固定 OTA 模块 vermagic 后缀异常"
[[ "${ANDROID17_STOCK_MODULE_COUNT}" =~ ^[1-9][0-9]*$ ]] || die "固定 OTA modules.order 数量格式错误"
[[ "${ANDROID17_STOCK_MODULES_ORDER_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "固定 OTA modules.order SHA-256 格式错误"
[[ "${ANDROID17_STOCK_SYSTEM_DLKM_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "system_dlkm.img SHA-256 快照格式错误"
[[ "${ANDROID17_STOCK_SYSTEM_DLKM_SIZE}" =~ ^[1-9][0-9]*$ ]] || die "system_dlkm.img 大小快照格式错误"
[ "${ANDROID17_STOCK_SYSTEM_DLKM_IMAGE:-}" = "work/cache/downloads/ota/os4.0.8.0/system_dlkm.img" ] || \
    die "system_dlkm 兼容性输入路径必须固定为 work/cache/downloads/ota/os4.0.8.0/system_dlkm.img"
[ -n "${ANDROID17_STOCK_SYSTEM_DLKM_RELEASE}" ] && \
    [[ "${ANDROID17_STOCK_SYSTEM_DLKM_RELEASE}" =~ ^[A-Za-z0-9._+-]+$ ]] || \
    die "system_dlkm stock release 快照格式错误"
[ -n "${ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT}" ] && \
    [[ "${ANDROID17_STOCK_SYSTEM_DLKM_FINGERPRINT}" =~ ^[A-Za-z0-9./:_+-]+$ ]] || \
    die "system_dlkm OTA fingerprint 快照格式错误"
verify_project_patch "Tegra MC opaque-pointer KMI compatibility" \
    "${TEGRA_MC_KMI_PATCH_FILE}" "${TEGRA_MC_KMI_PATCH_SHA256}" \
    "${TEGRA_MC_KMI_PATCH_ID}"
git -C "${COMMON_DIR}" apply --reverse --check "${TEGRA_MC_KMI_PATCH_FILE}" || \
    die "Tegra MC opaque-pointer KMI compatibility patch status is invalid"
verify_project_patch "小米 17 DDR MEMLAT 首次绑定顺序适配" \
    "${HOST_WORKSPACE_DIR}/${MI17_MEMLAT_PATCH}" "${MI17_MEMLAT_PATCH_SHA256}" "${MI17_MEMLAT_PATCH_ID}"
git -C "${COMMON_DIR}" apply --reverse --check "${HOST_WORKSPACE_DIR}/${MI17_MEMLAT_PATCH}" || \
    die "小米 17 DDR MEMLAT 顺序适配不完整"
verify_project_patch "DWC3 OTG 主机 Gen1 限制适配" \
    "${HOST_WORKSPACE_DIR}/${SM8850_USB_HOST_PATCH}" "${SM8850_USB_HOST_PATCH_SHA256}" "${SM8850_USB_HOST_PATCH_ID}"
git -C "${COMMON_DIR}" apply --reverse --check "${HOST_WORKSPACE_DIR}/${SM8850_USB_HOST_PATCH}" || \
    die "DWC3 OTG 主机 Gen1 限制适配不完整"
verify_final_source_deltas
EXPECTED_RELEASE="${COMMON_VERSION}${KERNEL_LOCALVERSION}"
EXPECTED_VERSION_LINE="Linux version ${EXPECTED_RELEASE} (${KERNEL_BUILD_USER}@${KERNEL_BUILD_HOST}) (${CI_CLANG_VERSION_LINE:?缺少 Clang 版本 pin}, ${CI_LLD_VERSION_TEXT:?缺少 LLD 版本 pin}) #${KERNEL_BUILD_VERSION} SMP PREEMPT ${KERNEL_BUILD_TIMESTAMP}"

ENVIRONMENT_DIR="$(resolve_workspace_path "${BUILD_ENVIRONMENT_DIR:-work/tools}")"
CI_TOOLCHAIN_DIR="$(python3 "${HOST_WORKSPACE_DIR}/tools/ci_dependencies.py" check-toolchain \
    --workspace "${HOST_WORKSPACE_DIR}")" || die "工具链来源或安装树校验失败，请运行 ./patches/init.sh"
MAGISKBOOT_ARM64_PATH="${ENVIRONMENT_DIR}/magisk/v${MAGISK_VERSION}/magiskboot-arm64"
AK3_TEMPLATE_DIR="$(python3 "${HOST_WORKSPACE_DIR}/tools/ci_dependencies.py" ak3-check \
    --workspace "${HOST_WORKSPACE_DIR}")" || die "固定 AK3 模板未准备或内容不匹配"
AK3_BUSYBOX_PATH="${ENVIRONMENT_DIR}/anykernel3/${AK3_ARM64_TOOLS_COMMIT}/busybox-arm64"

[ -x "${CI_TOOLCHAIN_DIR}/bin/clang" ] || die "工具链未初始化，请先运行 ./patches/init.sh"
[ -x "${CI_TOOLCHAIN_DIR}/rust/bin/rustc" ] || die "Rust 工具链未初始化，请先运行 ./patches/init.sh"
[ -x "${CI_TOOLCHAIN_DIR}/bin/bindgen" ] || die "bindgen 未初始化，请先运行 ./patches/init.sh"
[ -d "${CI_TOOLCHAIN_DIR}/build-tools/bin" ] || die "build-tools 未初始化，请先运行 ./patches/init.sh"
[ -x "${MAGISKBOOT_ARM64_PATH}" ] || die "arm64 magiskboot 未初始化，请先运行 ./patches/init.sh"
[ "$(sha256sum "${MAGISKBOOT_ARM64_PATH}" | awk '{ print $1 }')" = "${MAGISKBOOT_ARM64_SHA256}" ] || \
    die "arm64 magiskboot SHA-256 校验失败，请重新运行 ./patches/init.sh"
[ -x "${AK3_BUSYBOX_PATH}" ] || die "AnyKernel3 arm64 BusyBox 未初始化，请先运行 ./patches/init.sh"
[ "$(sha256sum "${AK3_BUSYBOX_PATH}" | awk '{ print $1 }')" = "${AK3_BUSYBOX_SHA256}" ] || \
    die "AnyKernel3 arm64 BusyBox SHA-256 校验失败，请重新运行 ./patches/init.sh"
python3 "${HOST_WORKSPACE_DIR}/tools/stock_module_exports.py" check-input --workspace "${HOST_WORKSPACE_DIR}" || \
    die "固定 OTA 清单预检失败"
verify_android17_stock_system_dlkm_identity
log_success "构建工具链安装树完整性校验通过"

export PATH="${CI_TOOLCHAIN_DIR}/host-bin:${CI_TOOLCHAIN_DIR}/rust/bin:${CI_TOOLCHAIN_DIR}/build-tools/bin:${CI_TOOLCHAIN_DIR}/bin:${PATH}"
export RUSTC=rustc HOSTRUSTC=rustc BINDGEN=bindgen LIBCLANG_PATH="${CI_TOOLCHAIN_DIR}/lib"
[ -d "${CI_TOOLCHAIN_DIR}/rust/lib/rustlib/src/rust/library" ] && export RUST_LIB_SRC="${CI_TOOLCHAIN_DIR}/rust/lib/rustlib/src/rust/library"
export ARCH=arm64 SUBARCH=arm64 CLANG_TRIPLE=aarch64-linux-gnu- CROSS_COMPILE=aarch64-linux-gnu- CROSS_COMPILE_COMPAT=arm-linux-gnueabi-
export KBUILD_GENDWARFKSYMS_STABLE=1 IN_KERNEL_MODULES=1 DO_NOT_STRIP_MODULES=1 PAGE_SIZE=4096
export CC=clang HOSTCC="${CI_TOOLCHAIN_DIR}/host-bin/cc" LD=ld.lld HOSTLD=/usr/bin/ld HOSTRUSTFLAGS="-Clinker=/usr/bin/x86_64-linux-gnu-gcc"
if enable_project_ccache; then
    CC='ccache clang'
    log_success "复用项目 ccache 编译缓存: ${CCACHE_DIR}"
fi

[ "${KERNEL_EXTTSP_LLVM_FLAGS:?缺少 ExtTSP 参数 pin}" = \
    '-enable-ext-tsp-block-placement=true -ext-tsp-apply-without-profile=false' ] || \
    die "ExtTSP 必须仅作用于有 profile 的函数"
[ "${KERNEL_AUTOFDO_LLVM_FLAGS:?缺少 AutoFDO 后端参数 pin}" = \
    '-sample-profile-even-flow-distribution=false' ] || \
    die "AutoFDO 必须使用已验证的单路径增广策略"
[[ "${RUST_CORE_THREADS:?缺少 Rust core 前端并行度 pin}" =~ ^[1-9][0-9]*$ ]] || \
    die "Rust core 前端并行度无效"
read -r -a KERNEL_LLVM_FLAGS <<< "${KERNEL_EXTTSP_LLVM_FLAGS} ${KERNEL_AUTOFDO_LLVM_FLAGS}"
KERNEL_LLVM_CFLAGS=''
KERNEL_LLVM_RUSTFLAGS=''
for flag in "${KERNEL_LLVM_FLAGS[@]}"; do
    KERNEL_LLVM_CFLAGS+=" -mllvm ${flag}"
    KERNEL_LLVM_RUSTFLAGS+=" -Cllvm-args=${flag}"
done

MAKE_ARGS=(
    ARCH=arm64 SUBARCH=arm64 LLVM=1 LLVM_IAS=1 O="${BUILD_DIR}"
    LD=ld.lld AR=llvm-ar NM=llvm-nm OBJCOPY=llvm-objcopy OBJDUMP=llvm-objdump OBJSIZE=llvm-size READELF=llvm-readelf STRIP=llvm-strip
    CC="${CC}" HOSTCC="${CI_TOOLCHAIN_DIR}/host-bin/cc" HOSTCFLAGS="-Wno-error=discarded-qualifiers"
    CLANG_TRIPLE=aarch64-linux-gnu- CROSS_COMPILE=aarch64-linux-gnu- CROSS_COMPILE_COMPAT=arm-linux-gnueabi-
    RUSTC=rustc HOSTRUSTC=rustc HOSTRUSTFLAGS="-Clinker=/usr/bin/x86_64-linux-gnu-gcc"
    BINDGEN=bindgen HOSTLD=/usr/bin/ld
    KCFLAGS="-march=${SM8850_C_ARCH:?缺少 SM8850 C ISA pin} -mtune=${SM8850_TUNE_CPU:?缺少 SM8850 调度模型 pin}${KERNEL_LLVM_CFLAGS}"
    KRUSTFLAGS="-Ctarget-cpu=generic -Ztune-cpu=${SM8850_TUNE_CPU} -Ctarget-feature=${SM8850_RUST_FEATURES:?缺少 SM8850 Rust ISA pin}${KERNEL_LLVM_RUSTFLAGS}"
    RUSTFLAGS_core.o="-Zthreads=${RUST_CORE_THREADS}"
    LOCALVERSION="${KERNEL_LOCALVERSION}"
    KBUILD_BUILD_USER="${KERNEL_BUILD_USER}"
    KBUILD_BUILD_HOST="${KERNEL_BUILD_HOST}"
    KBUILD_BUILD_TIMESTAMP="${KERNEL_BUILD_TIMESTAMP}"
    KBUILD_BUILD_VERSION="${KERNEL_BUILD_VERSION}"
)

AUDIT_DIR="${RELEASE_AUDIT_DIR}/snapshot"
[ ! -L "${AUDIT_DIR}" ] || die "ABI/KMI 审计目录不得为符号链接"
mkdir -p "${AUDIT_DIR}"
AUDIT_REPORT="${AUDIT_DIR}/summary.tsv"
AUDIT_DRIFT_COUNT=0
{
    printf '# Luna Xiaomi 17 build snapshot audit\n'
    printf '# DRIFT and WARN are advisory: reference differs or audit did not complete.\n'
    printf '# Fixed OTA module-closure failures abort immediately and cannot be reviewed away.\n'
    printf 'status\tmetric\treference\tactual\n'
} > "${AUDIT_REPORT}"

verify_autofdo_profile
MAKE_ARGS+=(CLANG_AUTOFDO_PROFILE="${AUTOFDO_PROFILE}")
configure_binder_remap
configure_object_flags

log_step "生成 Android 16 GKI ${COMMON_VERSION} 配置"
make -C "${COMMON_DIR}" "${MAKE_ARGS[@]}" gki_defconfig
KERNEL_CMDLINE="$(bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" --state CMDLINE)"
KERNEL_CMDLINE="${KERNEL_CMDLINE} module_blacklist=${LUNA_MODULE_BLACKLIST}"
bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
    --set-str CMDLINE "${KERNEL_CMDLINE}" \
    --enable CMDLINE_EXTEND \
    --disable CMDLINE_FROM_BOOTLOADER \
    --disable CMDLINE_FORCE
bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
    --enable ANDROID_BINDER_IPC_RUST \
    --disable ANDROID_BINDER_IPC \
    --disable ANDROID_BINDERFS \
    --disable ANDROID_BINDER_IPC_SELFTEST \
    --disable WERROR \
    --disable LOCALVERSION_AUTO \
    --disable TRIM_UNUSED_KSYMS \
    --enable BASIC_MODVERSIONS \
    --enable EXTENDED_MODVERSIONS \
    --enable BPF_UNPRIV_DEFAULT_OFF \
    --enable SECCOMP \
    --enable SECCOMP_FILTER \
    --disable SECCOMP_CACHE_DEBUG \
    --enable EROFS_FS_ZIP_LZMA \
    --enable EROFS_FS_ZIP_DEFLATE \
    --enable EROFS_FS_ZIP_ZSTD \
    --enable TMPFS_XATTR \
    --enable TMPFS_POSIX_ACL \
    --enable XZ_DEC_MICROLZMA \
    --enable WQ_POWER_EFFICIENT_DEFAULT \
    --disable BLK_WBT_MQ \
    --enable MODULE_ALLOW_BTF_MISMATCH \
    --enable ARM_PKVM_GUEST \
    --enable VFIO_PKVM_IOMMU \
    --enable PKVM_PVIOMMU \
    --disable CRYPTO_AES_ARM64_NEON_BLK \
    --disable EFIVAR_FS \
    --disable PSTORE_BLK \
    --disable PSTORE_ZONE \
    --disable SND_AUDIO_GRAPH_CARD \
    --disable SND_SIMPLE_CARD_UTILS \
    --disable USB_XHCI_PCI_RENESAS \
    --set-str LOCALVERSION ""
if [ "${ENABLE_KERNELSU}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable KSU \
        --disable KSU_DEBUG
fi
if [ "${ENABLE_SUSFS}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable KSU_SUSFS \
        --disable KSU_SUSFS_OPEN_REDIRECT
fi
if [ "${ENABLE_BBG}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable BBG \
        --disable BBG_BLOCK_BOOT \
        --disable BBG_BLOCK_RECOVERY \
        --set-str LSM "landlock,lockdown,yama,loadpin,safesetid,selinux,smack,tomoyo,apparmor,ipe,bpf,baseband_guard"
fi
if [ "${ENABLE_STAGE4_FS}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable BLK_DEV_LOOP \
        --enable EROFS_FS \
        --enable EROFS_FS_XATTR \
        --enable EROFS_FS_POSIX_ACL \
        --enable EROFS_FS_SECURITY \
        --enable EROFS_FS_BACKED_BY_FILE \
        --enable EROFS_FS_ZIP \
        --enable EROFS_FS_ZIP_DEFLATE \
        --enable EROFS_FS_ZIP_LZMA \
        --enable EROFS_FS_ZIP_ZSTD \
        --disable EROFS_FS_ONDEMAND \
        --enable EROFS_FS_PCPU_KTHREAD \
        --enable EROFS_FS_PCPU_KTHREAD_HIPRI \
        --enable FS_ENCRYPTION \
        --enable FS_ENCRYPTION_ALGS \
        --enable FS_ENCRYPTION_INLINE_CRYPT \
        --enable FS_VERITY \
        --enable DM_CRYPT \
        --enable DM_DEFAULT_KEY \
        --enable DM_VERITY \
        --enable DM_VERITY_FEC \
        --enable EXT4_FS \
        --enable EXT4_USE_FOR_EXT2 \
        --enable EXT4_FS_POSIX_ACL \
        --enable EXT4_FS_SECURITY \
        --enable F2FS_FS \
        --enable F2FS_FS_XATTR \
        --enable F2FS_FS_POSIX_ACL \
        --enable F2FS_FS_SECURITY \
        --enable F2FS_FS_COMPRESSION \
        --enable F2FS_FS_LZO \
        --enable F2FS_FS_LZORLE \
        --enable F2FS_FS_LZ4 \
        --enable F2FS_FS_LZ4HC \
        --enable F2FS_FS_ZSTD \
        --enable F2FS_IOSTAT \
        --enable F2FS_UNFAIR_RWSEM \
        --enable UNICODE \
        --enable NLS_UTF8 \
        --module NETFS_SUPPORT \
        --disable CIFS \
        --enable OVERLAY_FS \
        --disable OVERLAY_FS_REDIRECT_DIR \
        --enable OVERLAY_FS_REDIRECT_ALWAYS_FOLLOW \
        --disable OVERLAY_FS_INDEX \
        --disable OVERLAY_FS_XINO_AUTO \
        --disable OVERLAY_FS_METACOPY \
        --disable OVERLAY_FS_DEBUG \
        --enable TMPFS \
        --enable TMPFS_POSIX_ACL \
        --enable TMPFS_XATTR \
        --disable TMPFS_INODE64 \
        --disable TMPFS_QUOTA \
        --disable INTEGRITY_SIGNATURE \
        --enable INTEGRITY_AUDIT \
        --enable INTEGRITY
fi
if [ "${ENABLE_STAGE5_NAMESPACES}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable USER_NS \
        --enable PID_NS
fi
if [ "${ENABLE_STAGE5_NETWORK}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable TCP_CONG_ADVANCED \
        --enable TCP_CONG_CUBIC \
        --enable TCP_CONG_BBR \
        --enable NET_SCH_FQ \
        --enable DEFAULT_CUBIC \
        --disable TCP_CONG_BIC \
        --disable TCP_CONG_WESTWOOD \
        --disable TCP_CONG_HTCP
fi
if [ "${ENABLE_IPSET}" = "1" ]; then
    bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
        --enable NETFILTER_XTABLES \
        --disable NF_TABLES \
        --enable IP_SET \
        --set-val IP_SET_MAX 256 \
        --enable IP_SET_BITMAP_IP \
        --enable IP_SET_BITMAP_IPMAC \
        --enable IP_SET_BITMAP_PORT \
        --enable IP_SET_HASH_IP \
        --enable IP_SET_HASH_IPMARK \
        --enable IP_SET_HASH_IPPORT \
        --enable IP_SET_HASH_IPPORTIP \
        --enable IP_SET_HASH_IPPORTNET \
        --enable IP_SET_HASH_IPMAC \
        --enable IP_SET_HASH_MAC \
        --enable IP_SET_HASH_NET \
        --enable IP_SET_HASH_NETNET \
        --enable IP_SET_HASH_NETPORT \
        --enable IP_SET_HASH_NETPORTNET \
        --enable IP_SET_HASH_NETIFACE \
        --enable IP_SET_LIST_SET \
        --enable NETFILTER_XT_SET \
        --enable NET_EMATCH \
        --enable NET_EMATCH_IPSET
fi
bash "${COMMON_DIR}/scripts/config" --file "${BUILD_DIR}/.config" \
    --disable DMABUF_HEAPS_SYSTEM \
    --disable DMABUF_HEAPS_CMA
make -C "${COMMON_DIR}" "${MAKE_ARGS[@]}" olddefconfig -j"${BUILD_JOBS}"
verify_boot_kmi_config
verify_project_config
audit_config_snapshot
cp -f "${BUILD_DIR}/.config" "${AUDIT_DIR}/config.current"
[ "${ENABLE_BBG}" != "1" ] || verify_lsm_slot_capacity

log_step "先验证新编译器的实际 C、Rust core 与 inline helper 编译路径"
make -C "${COMMON_DIR}" "${MAKE_ARGS[@]}" rust/core.o rust/kernel.o \
    kernel/locking/mutex.o kernel/locking/rwsem.o lib/lockref.o kernel/locking/spinlock.o \
    kernel/sched/core.o kernel/sched/fair.o kernel/rcu/tree.o mm/filemap.o mm/page_alloc.o mm/slub.o \
    fs/f2fs/node.o fs/f2fs/namei.o fs/dcache.o arch/arm64/kernel/syscall.o -j"${BUILD_JOBS}"
verify_autofdo_compile_commands --preflight
cp -f "${AUDIT_DIR}/autofdo-compile-commands.current.tsv" \
    "${AUDIT_DIR}/autofdo-compile-commands.preflight.tsv"
cp -f "${AUDIT_DIR}/llvm-target-attributes.current.tsv" \
    "${AUDIT_DIR}/llvm-target-attributes.preflight.tsv"

log_step "编译 GKI arm64 Image 与模块对象 (并行度: ${BUILD_JOBS})"
make -C "${COMMON_DIR}" "${MAKE_ARGS[@]}" KBUILD_MODPOST_NOFINAL=1 Image modules -j"${BUILD_JOBS}"

IMAGE_PATH="${BUILD_DIR}/arch/arm64/boot/Image"
[ -f "${IMAGE_PATH}" ] || die "编译完成但未找到 Image: ${IMAGE_PATH}"
[ -s "${BUILD_DIR}/Module.symvers" ] || die "编译完成但未找到 Module.symvers"
[ -s "${BUILD_DIR}/modules.order" ] || die "编译完成但未找到 modules.order"
MODULE_COUNT="$(sed '/^[[:space:]]*$/d' "${BUILD_DIR}/modules.order" | wc -l | tr -d ' ')"
MODULES_ORDER_SHA256="$(sha256sum "${BUILD_DIR}/modules.order" | awk '{ print $1 }')"
MODULE_SAMPLE_PATH=""
while IFS= read -r module_path; do
    [ -z "${module_path}" ] && continue
    case "${module_path}" in
        /*|../*|*/../*|*/..) die "modules.order 含不安全路径: ${module_path}" ;;
        *.o) ;;
        *) die "modules.order 条目不是模块对象: ${module_path}" ;;
    esac
    [ -s "${BUILD_DIR}/${module_path}" ] || die "活动模块对象缺失: ${module_path}"
    [ -s "${BUILD_DIR}/${module_path%.o}.mod.c" ] || die "活动模块 modpost 输出缺失: ${module_path}"
    [ ! -e "${BUILD_DIR}/${module_path%.o}.ko" ] || die "活动模块意外生成 ELF: ${module_path}"
    [ -n "${MODULE_SAMPLE_PATH}" ] || MODULE_SAMPLE_PATH="${module_path%.o}.ko"
done < "${BUILD_DIR}/modules.order"
[ -n "${MODULE_SAMPLE_PATH}" ] || die "modules.order 不含活动模块"
cp -f "${BUILD_DIR}/modules.order" "${AUDIT_DIR}/modules.order.current"
MODULE_SAMPLE_ORDER="${BUILD_DIR}/.luna-vermagic.order"
printf '%s\n' "${MODULE_SAMPLE_PATH%.ko}.o" > "${MODULE_SAMPLE_ORDER}"
# 从输出目录调用顶层 Kbuild，使 -o 在同一层生效并保留全量 modpost 结果。
make --no-print-directory -C "${BUILD_DIR}" -f "${COMMON_DIR}/Makefile" "${MAKE_ARGS[@]}" \
    -o modpost -o modules_prepare -o vmlinux \
    KBUILD_MODPOST_NOFINAL=0 MODORDER="${MODULE_SAMPLE_ORDER}" modules
[ -s "${BUILD_DIR}/${MODULE_SAMPLE_PATH}" ] || die "vermagic 样本 ELF 缺失: ${MODULE_SAMPLE_PATH}"
cmp -s "${BUILD_DIR}/modules.order" "${AUDIT_DIR}/modules.order.current" || die "样本链接改变了全量 modules.order"
verify_autofdo_compile_commands
MODULE_SAMPLE_VERMAGIC="$("${CI_TOOLCHAIN_DIR}/bin/llvm-readelf" -p .modinfo \
    "${BUILD_DIR}/${MODULE_SAMPLE_PATH}" | sed -n 's/^.*] vermagic=//p')"
[ "$(printf '%s\n' "${MODULE_SAMPLE_VERMAGIC}" | sed '/^$/d' | wc -l | tr -d ' ')" = "1" ] || \
    die "无法从活动模块提取唯一 vermagic: ${MODULE_SAMPLE_PATH}"
audit_compare "hard.module-vermagic.suffix" "${ANDROID17_STOCK_MODULE_VERMAGIC_SUFFIX}" \
    "${MODULE_SAMPLE_VERMAGIC#* }"
audit_compare "modules.order.count" "${STAGE_MODULE_COUNT}" "${MODULE_COUNT}"
audit_compare "modules.order.sha256" "${STAGE_MODULES_ORDER_SHA256}" "${MODULES_ORDER_SHA256}"
log_success "全量模块通过 modpost (${MODULE_COUNT} 个)，仅链接 ${MODULE_SAMPLE_PATH}，vermagic 后缀与固定 OTA 一致"

verify_final_vmlinux_symbols
[ "${ENABLE_KERNELSU}" != "1" ] || verify_kernelsu_build
[ "${ENABLE_BBG}" != "1" ] || verify_bbg_build

EMBEDDED_CONFIG_FILE="${AUDIT_DIR}/image.config.current"
EMBEDDED_CONFIG_LOG="${AUDIT_DIR}/image-config-extract.stderr"
if ! "${COMMON_DIR}/scripts/extract-ikconfig" "${IMAGE_PATH}" \
    > "${EMBEDDED_CONFIG_FILE}" 2> "${EMBEDDED_CONFIG_LOG}"; then
    die "无法从 Image 提取内嵌配置:\n$(sed -n '1,20p' "${EMBEDDED_CONFIG_LOG}")"
fi
EMBEDDED_CONFIG_LINES="$(wc -l < "${EMBEDDED_CONFIG_FILE}" | tr -d ' ')"
EMBEDDED_CONFIG_SHA256="$(sha256sum "${EMBEDDED_CONFIG_FILE}" | awk '{ print $1 }')"
GENERATED_CONFIG_SHA256="$(sha256sum "${BUILD_DIR}/.config" | awk '{ print $1 }')"
[ "${EMBEDDED_CONFIG_SHA256}" = "${GENERATED_CONFIG_SHA256}" ] || \
    die "Image 内嵌配置与本次已审查生成配置不一致"
ACTUAL_VERSION_LINE="$(strings "${IMAGE_PATH}" | grep -Fx -- "${EXPECTED_VERSION_LINE}" | sort -u || true)"
[ "${ACTUAL_VERSION_LINE}" = "${EXPECTED_VERSION_LINE}" ] || die "Image 缺少完整目标版本行"
audit_compare "image.config.lines" "${STAGE_CONFIG_LINES}" "${EMBEDDED_CONFIG_LINES}"
audit_compare "image.config.sha256" "${STAGE_CONFIG_SHA256}" "${EMBEDDED_CONFIG_SHA256}"
verify_stage_abi

printf '# drift_count=%s\n' "${AUDIT_DRIFT_COUNT}" >> "${AUDIT_REPORT}"
printf '[AUDIT] 全量参考快照差异 %s 项（仅记录，不阻断打包）\n' "${AUDIT_DRIFT_COUNT}"

log_success "目标 OTA 模块静态门禁通过；stock rust_binder.ko 由内置驱动替代并禁止加载。实际模块加载待真机验收"

mkdir -p "${PRODUCT_DIR}"
RELEASE_ARTIFACTS=()
[ ! -e "${PRODUCT_DIR}/${KSU_MANAGER_APK_NAME}" ] && [ ! -L "${PRODUCT_DIR}/${KSU_MANAGER_APK_NAME}" ] || \
    die "拒绝覆盖已有 KernelSU Manager APK"
cp -- "${KSU_MANAGER_APK}" "${PRODUCT_DIR}/${KSU_MANAGER_APK_NAME}"
[ "$(sha256_file "${PRODUCT_DIR}/${KSU_MANAGER_APK_NAME}")" = "${KSU_MANAGER_APK_SHA256}" ] || \
    die "交付目录中的 KernelSU Manager APK 摘要错误"
RELEASE_ARTIFACTS+=("${PRODUCT_RELATIVE_DIR}/${KSU_MANAGER_APK_NAME}")
AUDIT_ARTIFACT="luna-xiaomi17-g${LUNA_PROJECT_SHORT}-${RELEASE_DATE}-audit.zip"
normalize_archive_timestamps "${AUDIT_DIR}"
(cd "${AUDIT_DIR}" && \
    TZ=UTC 7z a -tzip -mtc=off -mta=off "${RELEASE_AUDIT_DIR}/${AUDIT_ARTIFACT}" . >/dev/null)
unzip -tq "${RELEASE_AUDIT_DIR}/${AUDIT_ARTIFACT}" >/dev/null || die "兼容性审计归档损坏"
[ "$(unzip -Z1 "${RELEASE_AUDIT_DIR}/${AUDIT_ARTIFACT}" | grep -Fxc 'summary.tsv')" = "1" ] || \
    die "兼容性审计归档缺少唯一 summary.tsv"
RELEASE_ARTIFACTS+=("${RELEASE_AUDIT_RELATIVE_DIR}/${AUDIT_ARTIFACT}")
TARGET_IMAGE="${PRODUCT_DIR}/Image-luna-xiaomi17-g${LUNA_PROJECT_SHORT}-${RELEASE_DATE}"
cp -f "${IMAGE_PATH}" "${TARGET_IMAGE}"
RELEASE_ARTIFACTS+=("${PRODUCT_RELATIVE_DIR}/$(basename "${TARGET_IMAGE}")")
log_success "内核 Image 编译成功: ${TARGET_IMAGE}"

AK3_UPSTREAM_DIR="${AK3_TEMPLATE_DIR}/upstream"
AK3_LUNA_PATCH="${AK3_TEMPLATE_DIR}/luna.patch"
for ak3_source in \
    "${AK3_UPSTREAM_DIR}/anykernel.sh:${AK3_ANYKERNEL_SH_SHA256}" \
    "${AK3_UPSTREAM_DIR}/META-INF/com/google/android/update-binary:${AK3_UPDATE_BINARY_SHA256}" \
    "${AK3_UPSTREAM_DIR}/META-INF/com/google/android/updater-script:${AK3_UPDATER_SCRIPT_SHA256}" \
    "${AK3_UPSTREAM_DIR}/tools/ak3-core.sh:${AK3_CORE_SHA256}" \
    "${AK3_TEMPLATE_DIR}/LICENSE:${AK3_LICENSE_SHA256}" \
    "${AK3_LUNA_PATCH}:${AK3_LUNA_PATCH_SHA256}"; do
    ak3_source_path=${ak3_source%%:*}
    ak3_source_sha256=${ak3_source#*:}
    [ -f "${ak3_source_path}" ] || die "AnyKernel3 固定源码缺失: ${ak3_source_path}"
    [ "$(sha256sum "${ak3_source_path}" | awk '{ print $1 }')" = "${ak3_source_sha256}" ] || \
        die "AnyKernel3 固定源码 SHA-256 校验失败: ${ak3_source_path}"
done
[ -f "${AK3_TEMPLATE_DIR}/SOURCE.md" ] || die "AnyKernel3 来源记录缺失"

log_step "从固定源码组装 AnyKernel3 刷机包"
ZIP_NAME="${PRODUCT_DIR}/luna-xiaomi17-g${LUNA_PROJECT_SHORT}-${RELEASE_DATE}.zip"
AK3_STAGE="$(mktemp -d "${BUILD_TEMP_DIR}/ak3-package.XXXXXX")"
cp -a "${AK3_UPSTREAM_DIR}/." "${AK3_STAGE}/"
cp -f "${AK3_TEMPLATE_DIR}/LICENSE" "${AK3_STAGE}/LICENSE"
cp -f "${AK3_TEMPLATE_DIR}/SOURCE.md" "${AK3_STAGE}/SOURCE.md"
patch -d "${AK3_STAGE}" -p1 --batch --forward < "${AK3_LUNA_PATCH}" >/dev/null || \
    die "Luna AnyKernel3 差异补丁无法应用到固定上游"
cp -f "${AK3_BUSYBOX_PATH}" "${AK3_STAGE}/tools/busybox"
cp -f "${MAGISKBOOT_ARM64_PATH}" "${AK3_STAGE}/tools/magiskboot"
cp -f "${IMAGE_PATH}" "${AK3_STAGE}/Image"
chmod 0755 \
    "${AK3_STAGE}/META-INF/com/google/android/update-binary" \
    "${AK3_STAGE}/tools/ak3-core.sh" \
    "${AK3_STAGE}/tools/busybox" \
    "${AK3_STAGE}/tools/magiskboot"

[ "$(sha256sum "${AK3_STAGE}/anykernel.sh" | awk '{ print $1 }')" = "${AK3_LUNA_ANYKERNEL_SH_SHA256}" ] || \
    die "Luna anykernel.sh 结果摘要不匹配"
[ "$(sha256sum "${AK3_STAGE}/META-INF/com/google/android/update-binary" | awk '{ print $1 }')" = \
  "${AK3_LUNA_UPDATE_BINARY_SHA256}" ] || die "Luna update-binary 结果摘要不匹配"
[ "$(sha256sum "${AK3_STAGE}/META-INF/com/google/android/updater-script" | awk '{ print $1 }')" = \
  "${AK3_LUNA_UPDATER_SCRIPT_SHA256}" ] || die "Luna updater-script 结果摘要不匹配"
[ "$(sha256sum "${AK3_STAGE}/tools/ak3-core.sh" | awk '{ print $1 }')" = "${AK3_LUNA_CORE_SHA256}" ] || \
    die "Luna ak3-core.sh 结果摘要不匹配"

grep -Fx 'do.devicecheck=0' "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 未禁用 do.devicecheck"
grep -Fx 'do.modules=0' "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 不得安装或替换模块"
grep -Fx 'do.systemless=0' "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 不得修改 ramdisk"
grep -Fx 'kernel.string=Luna Kernel for Xiaomi 17' "${AK3_STAGE}/anykernel.sh" >/dev/null || \
    die "AnyKernel3 品牌或设备标识不正确"
for AK3_SHELL_SCRIPT in META-INF/com/google/android/update-binary tools/ak3-core.sh anykernel.sh; do
    bash -n "${AK3_STAGE}/${AK3_SHELL_SCRIPT}" || die "AnyKernel3 脚本语法错误: ${AK3_SHELL_SCRIPT}"
done
for AK3_SLOT_SCRIPT in META-INF/com/google/android/update-binary tools/ak3-core.sh; do
    grep -Fq 'find_slot_from_bootconfig() {' "${AK3_STAGE}/${AK3_SLOT_SCRIPT}" || \
        die "AnyKernel3 缺少 bootconfig 槽位检测: ${AK3_SLOT_SCRIPT}"
    grep -Fq '  slot=$(find_slot_from_bootconfig);' "${AK3_STAGE}/${AK3_SLOT_SCRIPT}" || \
        die "AnyKernel3 未优先使用 bootconfig 槽位: ${AK3_SLOT_SCRIPT}"
    grep -Fq 'bootctl get-current-slot' "${AK3_STAGE}/${AK3_SLOT_SCRIPT}" || \
        die "AnyKernel3 缺少 boot control 当前槽检测: ${AK3_SLOT_SCRIPT}"
    grep -Fq '_a|_b) echo "$1";;' "${AK3_STAGE}/${AK3_SLOT_SCRIPT}" || \
        die "AnyKernel3 未将槽位限制为 _a/_b: ${AK3_SLOT_SCRIPT}"
    if grep -Eq 'ak3-slot-compat\.env|find_slot_from_propfiles' "${AK3_STAGE}/${AK3_SLOT_SCRIPT}"; then
        die "AnyKernel3 包含不可信的临时文件或静态属性槽位猜测: ${AK3_SLOT_SCRIPT}"
    fi
done
[ "$(grep -Fxc '      SLOT=$(find_slot);' "${AK3_STAGE}/tools/ak3-core.sh")" = "1" ] || \
    die "AnyKernel3 未唯一使用受检槽位解析入口"
grep -Fx 'SLOT_SELECT=active;' "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 未固定刷写当前启动槽"
grep -Fx '[ ! -d /postinstall/tmp ] || abort "OTA post-install is not supported. Aborting...";' \
    "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 未拒绝语义不同的 OTA post-install 环境"
grep -Fx 'luna_expected_boot="/dev/block/by-name/boot$SLOT";' "${AK3_STAGE}/anykernel.sh" >/dev/null || \
    die "AnyKernel3 未绑定带槽位后缀的 boot 目标"
grep -Fx '[ "$BLOCK" = "$luna_expected_boot" ] || \' "${AK3_STAGE}/anykernel.sh" >/dev/null || \
    die "AnyKernel3 未拒绝无后缀或错槽 boot 目标"
grep -Fx "boot_partition_size=${AK3_BOOT_PARTITION_SIZE};" "${AK3_STAGE}/anykernel.sh" >/dev/null || \
    die "AnyKernel3 未固定小米 17 boot 分区容量"
grep -Fx '  partition_size="$(blockdev --getsize64 "$BLOCK" 2>/dev/null)";' \
    "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 未读取真实 boot 块设备容量"
grep -Fx '  if [ "$partition_size" -ne "$boot_partition_size" ]; then' \
    "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 未校验小米 17 boot 分区容量"
grep -Fx '  elif [ "$image_size" -gt "$partition_size" ]; then' \
    "${AK3_STAGE}/anykernel.sh" >/dev/null || die "AnyKernel3 未限制新 boot 镜像大小"
grep -Fx '  luna_verify_boot_image_size boot-new.img;' "${AK3_STAGE}/tools/ak3-core.sh" >/dev/null || \
    die "AnyKernel3 未使用真实 boot 分区容量门禁"
if grep -F 'wc -c < boot.img' "${AK3_STAGE}/tools/ak3-core.sh" >/dev/null; then
    die "AnyKernel3 仍按原 boot 镜像文件长度拒绝刷写"
fi
AK3_BOOT_FLOW="$(sed 's/[[:space:]]*#.*$//' "${AK3_STAGE}/anykernel.sh" | \
    sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | \
    grep -E '^(split_boot|flash_boot|dump_boot|write_boot|flash_generic);$')"
[ "${AK3_BOOT_FLOW}" = $'split_boot;\nflash_boot;' ] || die "AnyKernel3 不是严格的 Image-only boot 流程"

normalize_archive_timestamps "${AK3_STAGE}"
(cd "${AK3_STAGE}" && TZ=UTC 7z a -tzip -mtc=off -mta=off "${ZIP_NAME}" \
    Image LICENSE SOURCE.md anykernel.sh \
    META-INF/com/google/android/update-binary \
    META-INF/com/google/android/updater-script \
    patch/placeholder ramdisk/placeholder \
    tools/ak3-core.sh tools/busybox tools/magiskboot >/dev/null)

unzip -tq "${ZIP_NAME}" >/dev/null || die "刷机包 ZIP 完整性校验失败"
AK3_FILE_LIST="$(unzip -Z1 "${ZIP_NAME}" | sed '/\/$/d' | LC_ALL=C sort)"
[ "${AK3_FILE_LIST}" = $'Image\nLICENSE\nMETA-INF/com/google/android/update-binary\nMETA-INF/com/google/android/updater-script\nSOURCE.md\nanykernel.sh\npatch/placeholder\nramdisk/placeholder\ntools/ak3-core.sh\ntools/busybox\ntools/magiskboot' ] || \
    die "刷机包文件白名单不匹配"
[ "$(unzip -p "${ZIP_NAME}" tools/busybox | sha256sum | awk '{ print $1 }')" = "${AK3_BUSYBOX_SHA256}" ] || \
    die "刷机包 arm64 BusyBox SHA-256 校验失败"
[ "$(unzip -p "${ZIP_NAME}" tools/magiskboot | sha256sum | awk '{ print $1 }')" = \
  "${MAGISKBOOT_ARM64_SHA256}" ] || die "刷机包 arm64 magiskboot SHA-256 校验失败"
[ "$(unzip -p "${ZIP_NAME}" Image | sha256sum | awk '{ print $1 }')" = \
  "$(sha256sum "${IMAGE_PATH}" | awk '{ print $1 }')" ] || die "刷机包 Image 与本次构建产物不一致"

case "${AK3_STAGE}" in
    "${BUILD_TEMP_DIR}"/ak3-package.*) rm -rf -- "${AK3_STAGE}" ;;
    *) die "拒绝清理异常 AnyKernel3 暂存目录" ;;
esac
RELEASE_ARTIFACTS+=("${PRODUCT_RELATIVE_DIR}/$(basename "${ZIP_NAME}")")
log_success "AnyKernel3 刷机包已生成: ${ZIP_NAME}"

{
    printf 'field\tvalue\n'
    printf 'build_id\t%s\nproject_commit\t%s\nvalidation_status\tawaiting-device\n' \
        "${LUNA_BUILD_ID}" "${LUNA_PROJECT_COMMIT}"
    printf 'ksu_manager_apk\t%s\n' "${KSU_MANAGER_APK_NAME}"
} > "${RELEASE_AUDIT_DIR}/release.tsv"
: > "${ARTIFACT_MANIFEST}"
for artifact in "${RELEASE_ARTIFACTS[@]}"; do
    [ -f "${HOST_WORKSPACE_DIR}/${artifact}" ] && [ ! -L "${HOST_WORKSPACE_DIR}/${artifact}" ] || \
        die "当前构建产物缺失或不安全: ${artifact}"
    artifact_sha256="$(sha256sum "${HOST_WORKSPACE_DIR}/${artifact}")"
    printf '%s  %s\n' "${artifact_sha256%% *}" "${artifact}" >> "${ARTIFACT_MANIFEST}"
done
python3 "${HOST_WORKSPACE_DIR}/tools/release_artifacts.py" check \
    "${HOST_WORKSPACE_DIR}" "${LUNA_BUILD_ID}"
# The verified ZIP retains the full snapshot; do not keep a second unpacked copy.
rm -rf -- "${AUDIT_DIR}"
log_success "当前构建 ${#RELEASE_ARTIFACTS[@]} 个产物已分目录记录，等待真机验收"

log_success "Luna Kernel for Xiaomi 17 构建、固定 OTA 可启动门禁与全量差异审计完成"
