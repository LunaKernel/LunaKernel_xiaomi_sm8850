#!/usr/bin/env bash
#
# patch_external.sh - authorized external-project kernel patch stage
#
set -euo pipefail
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null
export GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1 GIT_PAGER=cat

die() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }
log_info() { printf '[INFO] %s\n' "$1"; }
log_step() { printf '[STEP] %s\n' "$1"; }
log_success() { printf '[OK] %s\n' "$1"; }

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

load_env_file() {
    local env_file="$1"
    local had_allexport=0
    [ -f "${env_file}" ] || return
    case "$-" in *a*) had_allexport=1 ;; esac
    set -a
    . "${env_file}"
    [ "${had_allexport}" = "1" ] || set +a
    reject_git_environment_overrides
}

resolve_workspace_path() { case "$1" in /*) printf '%s\n' "$1" ;; *) printf '%s/%s\n' "${HOST_WORKSPACE_DIR}" "$1" ;; esac; }
normalize_git_url() { printf '%s' "$1" | sed -e 's#/$##' -e 's#\.git$##'; }
reject_git_object_overrides() {
    local label="$1" repo_dir="$2" git_dir replace_refs unexpected_config
    local hooks_path is_bare top_level
    git_dir="$(git -C "${repo_dir}" rev-parse --absolute-git-dir 2>/dev/null)" || die "${label} 不是 Git 仓库"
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
verify_repo_identity() {
    local label="$1" repo_dir="$2" expected_url="$3" expected_commit="$4"
    local actual_url actual_commit
    git -C "${repo_dir}" rev-parse --git-dir >/dev/null 2>&1 || die "${label} 未初始化，请先运行 ./patches/init.sh"
    reject_git_object_overrides "${label}" "${repo_dir}"
    verify_no_hidden_index_flags "${label}" "${repo_dir}"
    actual_url="$(git -C "${repo_dir}" remote get-url origin 2>/dev/null || true)"
    actual_commit="$(git -C "${repo_dir}" rev-parse HEAD)"
    [ "$(normalize_git_url "${actual_url}")" = "$(normalize_git_url "${expected_url}")" ] || die "${label} remote 不匹配: ${actual_url}"
    [ "${actual_commit}" = "${expected_commit}" ] || die "${label} commit 不匹配: ${actual_commit}"
}

apply_patch_once() {
    local label="$1" repo_dir="$2" patch_file="$3"
    shift 3
    if git -C "${repo_dir}" apply --check "$@" "${patch_file}" >/dev/null 2>&1; then
        git -C "${repo_dir}" apply "$@" "${patch_file}"
        log_success "已应用 ${label}"
    elif git -C "${repo_dir}" apply --reverse --check "$@" "${patch_file}" >/dev/null 2>&1; then
        log_info "${label} 已存在"
    else
        die "${label} 无法干净应用或识别为已应用状态"
    fi
}

apply_bbg_integration() {
    local kconfig_line='source "security/baseband-guard/Kconfig"'
    local makefile_line='obj-$(CONFIG_BBG) += baseband-guard/'
    if ! grep -Fqx "${kconfig_line}" "${COMMON_DIR}/security/Kconfig"; then
        awk -v line="${kconfig_line}" '
            { lines[NR] = $0; if ($0 ~ /^endmenu[[:space:]]*$/) last = NR }
            END {
                if (!last) exit 2
                for (i = 1; i <= NR; i++) {
                    if (i == last) print line
                    print lines[i]
                }
            }
        ' "${COMMON_DIR}/security/Kconfig" > "${COMMON_DIR}/security/Kconfig.bbg.tmp" || \
            die "security/Kconfig 没有可用的末尾 endmenu"
        mv "${COMMON_DIR}/security/Kconfig.bbg.tmp" "${COMMON_DIR}/security/Kconfig"
    fi
    if ! grep -Fqx "${makefile_line}" "${COMMON_DIR}/security/Makefile"; then
        printf '\n%s\n' "${makefile_line}" >> "${COMMON_DIR}/security/Makefile"
    fi
    if [ -e "${COMMON_DIR}/security/baseband-guard" ] && [ ! -L "${COMMON_DIR}/security/baseband-guard" ]; then
        die "security/baseband-guard 已存在且不是符号链接"
    fi
    if [ ! -L "${COMMON_DIR}/security/baseband-guard" ]; then
        ln -s "$(realpath --relative-to="${COMMON_DIR}/security" "${BBG_DIR}")" "${COMMON_DIR}/security/baseband-guard"
    fi
    apply_patch_once "AOSP 6.12.69 Baseband Guard LSM 计数适配" \
        "${COMMON_DIR}" "${BBG_LSM_COUNT_PATCH}"
    apply_patch_once "AOSP 6.12.69 Baseband Guard 内部凭据接口" \
        "${COMMON_DIR}" "${BBG_COMMON_CREDENTIAL_PATCH}"
}

apply_susfs_integration() {
    local source_file target_file

    if [ "${ENABLE_BBG}" = "1" ] && git -C "${KSU_DIR}" apply --reverse --check \
        "${BBG_KSU_CREDENTIAL_PATCH}" >/dev/null 2>&1; then
        log_info "KernelSU 已叠加 BBG 凭据标记，将在临时索引中校验 SUSFS 官方层"
    else
        apply_patch_once "SUSFS 对 KernelSU ${KSU_REF} 的官方兼容补丁" \
            "${KSU_DIR}" "${KSU_SUSFS_PATCH_FILE}"
    fi

    # fdinfo hunk is deliberately excluded; verify_susfs_integration() proves
    # both its official presence and the untouched AOSP target afterwards.
    apply_patch_once "SUSFS Android 16/6.12 官方主补丁（排除经审计拒绝项）" \
        "${COMMON_DIR}" "${COMMON_SUSFS_PATCH_FILE}" \
        --exclude=fs/notify/fdinfo.c

    for source_file in fs/susfs.c include/linux/susfs.h include/linux/susfs_def.h; do
        target_file="${COMMON_DIR}/${source_file}"
        if [ ! -e "${target_file}" ] && [ ! -L "${target_file}" ]; then
            cp "${SUSFS_DIR}/kernel_patches/${source_file}" "${target_file}"
        fi
    done

    apply_patch_once "Luna SUSFS 日志默认关闭策略" \
        "${COMMON_DIR}" "${SUSFS_LOG_POLICY_PATCH_FILE}"
}

apply_kernelsu_integration() {
    local kconfig_line='source "drivers/kernelsu/Kconfig"'
    local makefile_line='obj-$(CONFIG_KSU) += kernelsu/'
    if ! grep -Fqx "${kconfig_line}" "${COMMON_DIR}/drivers/Kconfig"; then
        [ "$(tail -n 1 "${COMMON_DIR}/drivers/Kconfig")" = "endmenu" ] || die "drivers/Kconfig 末尾结构变化，不能安全插入 KernelSU"
        sed -i '$i source "drivers/kernelsu/Kconfig"' "${COMMON_DIR}/drivers/Kconfig"
    fi
    if ! grep -Fqx "${makefile_line}" "${COMMON_DIR}/drivers/Makefile"; then
        printf '\n%s\n' "${makefile_line}" >> "${COMMON_DIR}/drivers/Makefile"
    fi
    if [ -e "${COMMON_DIR}/drivers/kernelsu" ] && [ ! -L "${COMMON_DIR}/drivers/kernelsu" ]; then
        die "drivers/kernelsu 已存在且不是符号链接"
    fi
    if [ ! -L "${COMMON_DIR}/drivers/kernelsu" ]; then
        ln -s "$(realpath --relative-to="${COMMON_DIR}/drivers" "${KSU_DIR}/kernel")" "${COMMON_DIR}/drivers/kernelsu"
    fi
}

SCRIPT_SOURCE="${BASH_SOURCE[0]:-$0}"
HOST_WORKSPACE_DIR="$(cd "$(dirname "${SCRIPT_SOURCE}")/.." && pwd -P)"
[ -f "${HOST_WORKSPACE_DIR}/.env" ] || die "缺少受版本控制的 .env"
load_env_file "${HOST_WORKSPACE_DIR}/.env"
. "${HOST_WORKSPACE_DIR}/patches/source_checks.sh"
[ "${ENABLE_KERNELSU:-0}" = "1" ] || \
    die "Luna 固定构建只支持 ENABLE_KERNELSU=1；拒绝未审计的第二套产品矩阵"
[ "${ENABLE_SUSFS:-0}" = "1" ] || \
    die "Luna 固定构建只支持 ENABLE_SUSFS=1；拒绝未审计的第二套产品矩阵"

COMMON_REPO="${COMMON_REPO:-https://android.googlesource.com/kernel/common}"
COMMON_COMMIT="${COMMON_COMMIT:-b2cdfe5a0a81aee4c60e952f35957cfcfe1ca29f}"
COMMON_DIR="$(resolve_workspace_path "${COMMON_SOURCE_DIR:-sources/aosp_common_6.12.92_kmi6_2026-09_r22}")"
TEGRA_MC_KMI_PATCH_FILE="${HOST_WORKSPACE_DIR}/${TEGRA_MC_KMI_PATCH:-patches/kmi/tegra-mc-opaque-pointer-kmi-r21.patch}"
TEGRA_MC_KMI_PATCH_SHA256="${TEGRA_MC_KMI_PATCH_SHA256:-ed862fd9b766ba5ee47baef59b4f6485c9ee8545c5a3270f2f58258082a9a792}"
TEGRA_MC_KMI_PATCH_ID="${TEGRA_MC_KMI_PATCH_ID:-120d76a884b594c227377b034f0eecf1071b5b91}"
KSU_REPO="${KSU_REPO:-https://github.com/tiann/KernelSU.git}"
KSU_REF="${KSU_REF:-main}"
KSU_COMMIT="${KSU_COMMIT:-64b69190d1afabf23262391cb55149ce078904ff}"
KSU_DIR="$(resolve_workspace_path "${KSU_SOURCE_DIR:-sources/kernelsu}")"
KSU_INTEGRATION_MODE="${KSU_INTEGRATION_MODE:-builtin}"
[ "${KSU_INTEGRATION_MODE}" = "builtin" ] || die "本阶段只允许经批准的 KernelSU built-in 模式"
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

verify_repo_identity "Android 16 GKI common 九月 KMI6" "${COMMON_DIR}" "${COMMON_REPO}" "${COMMON_COMMIT}"
verify_common_project_patches
verify_repo_identity "KernelSU ${KSU_REF}" "${KSU_DIR}" "${KSU_REPO}" "${KSU_COMMIT}"
verify_repo_identity "SUSFS ${SUSFS_REF}" "${SUSFS_DIR}" "${SUSFS_REPO}" "${SUSFS_COMMIT}"
verify_clean_tree "SUSFS 上游" "${SUSFS_DIR}"
verify_susfs_inputs

log_step "应用 KernelSU ${KSU_REF} built-in 外部补丁"
apply_kernelsu_integration
KSU_SUSFS_PATCH_FILE="$(mktemp)"
COMMON_SUSFS_PATCH_FILE="$(mktemp)"
trap 'rm -f "${KSU_SUSFS_PATCH_FILE:-}" "${COMMON_SUSFS_PATCH_FILE:-}"' EXIT
git -C "${SUSFS_DIR}" show "${SUSFS_COMMIT}:kernel_patches/KernelSU/10_enable_susfs_for_ksu.patch" > "${KSU_SUSFS_PATCH_FILE}"
git -C "${SUSFS_DIR}" show "${SUSFS_COMMIT}:kernel_patches/50_add_susfs_in_gki-android16-6.12.patch" > "${COMMON_SUSFS_PATCH_FILE}"
log_step "应用 SUSFS v2.4.0 官方 Android 16/6.12 补丁"
apply_susfs_integration
verify_kernelsu_overlay
verify_susfs_integration "${KSU_SUSFS_PATCH_FILE}" "${COMMON_SUSFS_PATCH_FILE}"
log_success "SUSFS 官方补丁、经审计拒绝项与默认日志策略校验通过"
if [ "${ENABLE_BBG}" = "1" ]; then
    verify_repo_identity "Baseband Guard ${BBG_REF}" "${BBG_DIR}" "${BBG_REPO}" "${BBG_COMMIT}"
    verify_project_patch "Baseband Guard 保护边界修复" \
        "${BBG_LUNA_FIX_PATCH}" "${BBG_LUNA_FIX_PATCH_SHA256}" \
        "${BBG_LUNA_FIX_PATCH_ID}"
    apply_patch_once "Baseband Guard 保护边界修复" \
        "${BBG_DIR}" "${BBG_LUNA_FIX_PATCH}"
    verify_project_patch "KernelSU Baseband Guard 凭据标记补丁" \
        "${BBG_KSU_CREDENTIAL_PATCH}" "${BBG_KSU_CREDENTIAL_PATCH_SHA256}" \
        "${BBG_KSU_CREDENTIAL_PATCH_ID}"
    apply_patch_once "KernelSU Baseband Guard 凭据标记" \
        "${KSU_DIR}" "${BBG_KSU_CREDENTIAL_PATCH}"
    verify_project_patch "AOSP 6.12.69 Baseband Guard LSM 计数适配补丁" \
        "${BBG_LSM_COUNT_PATCH}" "${BBG_LSM_COUNT_PATCH_SHA256}" \
        "${BBG_LSM_COUNT_PATCH_ID}"
    verify_project_patch "AOSP 6.12.69 Baseband Guard 内部凭据接口补丁" \
        "${BBG_COMMON_CREDENTIAL_PATCH}" "${BBG_COMMON_CREDENTIAL_PATCH_SHA256}" \
        "${BBG_COMMON_CREDENTIAL_PATCH_ID}"
    log_step "应用 Baseband Guard ${BBG_COMMIT:0:12} overlay"
    apply_bbg_integration
    verify_bbg_integration
fi
log_success "KernelSU ${KSU_REF} built-in 接入完成"
