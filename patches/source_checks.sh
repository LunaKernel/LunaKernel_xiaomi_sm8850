#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# patch_external 和 build 各自校验当前源码，不复用上一阶段的检查结果。
# 配置、仓库身份、补丁应用和构建策略由调用方负责。
. "${BASH_SOURCE[0]%/*}/mm_compaction.sh"

verify_project_patch() {
    local label="$1" patch_file="$2" expected_sha256="$3" expected_patch_id="$4"
    local actual_sha256 actual_patch_id
    [ -s "${patch_file}" ] || die "${label}缺失"
    actual_sha256="$(sha256sum "${patch_file}" | awk '{ print $1 }')"
    [ "${actual_sha256}" = "${expected_sha256}" ] || die "${label} SHA-256 不匹配"
    actual_patch_id="$(git patch-id --stable < "${patch_file}" | awk '{ print $1 }')"
    [ "${actual_patch_id}" = "${expected_patch_id}" ] || die "${label} patch-id 不匹配"
}

verify_common_project_patches() {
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
    verify_mm_compaction_patch "${COMMON_DIR}"
    git -C "${COMMON_DIR}" apply --reverse --check "${MM_COMPACTION_PATCH_FILE}" || \
        die "定向整理补丁不完整"
}

verify_clean_tree() {
    local label="$1" repo_dir="$2" status
    status="$(git -C "${repo_dir}" status --porcelain --untracked-files=normal)" || \
        die "${label} 无法读取工作树状态"
    [ -z "${status}" ] || die "${label} 工作树不干净"
}

verify_allowed_paths() {
    local label="$1" repo_dir="$2" allowed_file="$3"
    local status status_line path
    # 先确认 status 成功，不能将读取失败视为空差异。重命名两端分别核对。
    status="$(git -C "${repo_dir}" status --porcelain --untracked-files=all --no-renames)" || \
        die "${label} 无法读取工作树状态"
    while IFS= read -r status_line; do
        [ -n "${status_line}" ] || continue
        path="${status_line:3}"
        grep -Fx -- "${path}" "${allowed_file}" >/dev/null || \
            die "${label} 存在未授权差异: ${status_line}"
    done <<< "${status}"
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

verify_kernelsu_overlay() {
    local kconfig_line='source "drivers/kernelsu/Kconfig"'
    local makefile_line='obj-$(CONFIG_KSU) += kernelsu/'
    grep -Fxq "static const __u32 KERNEL_SU_UAPI_VERSION = ${KSU_UAPI_VERSION};" \
        "${KSU_DIR}/uapi/supercall.h" || die "KernelSU UAPI 版本与固定内核接口不匹配"
    [ "$(grep -Fxc "${kconfig_line}" "${COMMON_DIR}/drivers/Kconfig")" = "1" ] || die "KernelSU Kconfig 接入状态异常"
    [ "$(tail -n 2 "${COMMON_DIR}/drivers/Kconfig")" = "${kconfig_line}"$'\nendmenu' ] || die "KernelSU Kconfig 接入位置异常"
    [ "$(grep -Fxc "${makefile_line}" "${COMMON_DIR}/drivers/Makefile")" = "1" ] || die "KernelSU Kbuild 接入状态异常"
    [ -L "${COMMON_DIR}/drivers/kernelsu" ] || die "KernelSU drivers 链接缺失"
    [ "$(readlink -f "${COMMON_DIR}/drivers/kernelsu")" = "${KSU_DIR}/kernel" ] || die "KernelSU drivers 链接目标错误"
}

verify_susfs_inputs() {
    [ "$(env GIT_NO_LAZY_FETCH=1 git -C "${SUSFS_DIR}" rev-parse \
        refs/backport-audit/susfs-kernelsu-patch 2>/dev/null || true)" = \
        "${SUSFS_COMMIT}" ] || \
        die "SUSFS KernelSU 兼容补丁固定引用缺失，请先运行 ./patches/init.sh"
    verify_project_patch "SUSFS common 日志策略补丁" \
        "${SUSFS_LOG_POLICY_PATCH_FILE}" "${SUSFS_LOG_POLICY_PATCH_SHA256}" \
        "${SUSFS_LOG_POLICY_PATCH_ID}"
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

verify_susfs_integration() {
    local ksu_patch="$1" common_patch="$2" allowed_common allowed_ksu source_file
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

    allowed_ksu="$(mktemp)"
    allowed_common="$(mktemp)"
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
        mm_compaction_paths
        patch_paths_excluding "${common_patch}" \
            fs/notify/fdinfo.c
        printf '%s\n' fs/susfs.c include/linux/susfs.h include/linux/susfs_def.h
        if [ "${ENABLE_BBG}" = "1" ]; then
            printf '%s\n' security/Kconfig security/Makefile security/baseband-guard include/linux/lsm_count.h
            patch_paths_excluding "${BBG_COMMON_CREDENTIAL_PATCH}"
        fi
        if [ "${ENABLE_MEMCG_RSTAT_FAST_PATH:-0}" = "1" ]; then
            printf '%s\n' mm/memcontrol.c
        fi
        if [ "${ENABLE_TCP_RECV_MSTAMP_FAST_PATH:-0}" = "1" ]; then
            printf '%s\n' net/ipv4/tcp.c net/ipv4/tcp_input.c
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
        if [ "${ENABLE_IPV6_MLD_UAF_FIX:-0}" = "1" ]; then
            printf '%s\n' net/ipv6/mcast.c
        fi
        if [ "${ENABLE_IPV6_MLD_DELAYED_WORK_UAF_FIX:-0}" = "1" ]; then
            printf '%s\n' include/net/addrconf.h net/ipv6/mcast.c
        fi
        if [ "${ENABLE_SELECTED_BACKPORTS:-0}" = "1" ]; then
            bash "${HOST_WORKSPACE_DIR}/patches/backport_manifest.sh" list-paths
        fi
        bash "${HOST_WORKSPACE_DIR}/patches/independent_backports.sh" list-paths
    } | sort -u > "${allowed_common}"
    verify_allowed_paths "KernelSU" "${KSU_DIR}" "${allowed_ksu}"
    verify_allowed_paths "GKI common" "${COMMON_DIR}" "${allowed_common}"
    rm -f "${allowed_ksu}" "${allowed_common}"
}

verify_bbg_integration() {
    local kconfig_line='source "security/baseband-guard/Kconfig"'
    local makefile_line='obj-$(CONFIG_BBG) += baseband-guard/'
    local allowed actual_sha256 marker_count token hook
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
