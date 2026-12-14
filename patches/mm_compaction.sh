#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# 实验补丁单独固定，不改变通用回移包及其输入。
readonly MM_COMPACTION_PATCH_FILE="${BASH_SOURCE[0]%/*}/mm-compaction.patch"
readonly MM_COMPACTION_PATCH_SHA256='3de68bf26cd11796b0de2f3fdce0fddd64f1ade1a3f4310c71746366b93f7395'
readonly MM_COMPACTION_PATCH_ID='974df38f063608eecfe362c8bacf089f0a8905fb'
readonly MM_COMPACTION_HEADER=mm/mthp_compact.h

mm_compaction_paths() {
    printf '%s\n' include/trace/events/compaction.h mm/Kconfig mm/compaction.c "${MM_COMPACTION_HEADER}" mm/page_alloc.c
}

verify_mm_compaction_paths() {
    local tree="$1" paths summary
    [ -f "${MM_COMPACTION_PATCH_FILE}" ] && [ ! -L "${MM_COMPACTION_PATCH_FILE}" ] || \
        die "定向整理补丁缺失或不安全"
    paths="$(git -C "${tree}" apply --numstat "${MM_COMPACTION_PATCH_FILE}" | cut -f3- | LC_ALL=C sort)"
    summary="$(LC_ALL=C git -C "${tree}" apply --summary "${MM_COMPACTION_PATCH_FILE}")"
    [ "${paths}" = "$(mm_compaction_paths)" ] && [ "${summary}" = " create mode 100644 ${MM_COMPACTION_HEADER}" ] || \
        die "定向整理补丁路径或文件类型不匹配"
}

verify_mm_compaction_patch() {
    local digest patch_id
    verify_mm_compaction_paths "$1"
    digest="$(sha256sum "${MM_COMPACTION_PATCH_FILE}" | awk '{ print $1 }')"
    [ "${digest}" = "${MM_COMPACTION_PATCH_SHA256}" ] || die "定向整理补丁 SHA-256 不匹配"
    patch_id="$(git patch-id --stable < "${MM_COMPACTION_PATCH_FILE}" | awk '{ print $1 }')"
    [ "${patch_id}" = "${MM_COMPACTION_PATCH_ID}" ] || die "定向整理补丁 patch-id 不匹配"
}
