#!/usr/bin/env bash
# 仅在显式指定本仓历史交付件且 Manager 缓存未命中时使用；不解包、不执行附件。
set -euo pipefail
id=${MANAGER_DELIVERY_ARTIFACT_ID:?}
repo=${GITHUB_REPOSITORY:?}
[[ $id =~ ^[1-9][0-9]{0,17}$ && $repo =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || {
    echo '历史交付 artifact ID 或仓库名无效' >&2; exit 1;
}
api="repos/$repo/actions"
# GitHub API 的 artifact.size_in_bytes 可能不是下载的外层 ZIP 字节数。两端各自限量。
read -r run commit < <(timeout -k 5s 30s gh api "$api/artifacts/$id" | python3 -c '
import json, re, sys
a = json.load(sys.stdin)
w = a["workflow_run"]
if (str(a["id"]) != sys.argv[1] or a["expired"] is not False or
        not 0 < a["size_in_bytes"] <= 268435456 or w["head_branch"] != "main" or
        not all(str(w[k]) == sys.argv[2] for k in ("repository_id", "head_repository_id")) or
        not re.fullmatch(r"luna-delivery-%d-[1-9][0-9]*" % w["id"], a["name"])):
    sys.exit(1)
print(w["id"], w["head_sha"])
' "$id" "${GITHUB_REPOSITORY_ID:?}") || { echo '不是本仓 main 的有效历史交付件' >&2; exit 1; }
[[ $run =~ ^[1-9][0-9]*$ && $commit =~ ^[a-f0-9]{40}$ ]] || exit 1
timeout -k 5s 30s gh api "$api/runs/$run" | python3 -c '
import json, sys
r = json.load(sys.stdin)
sys.exit(0 if (r["path"], r["event"], r["head_branch"], r["head_sha"]) ==
         (".github/workflows/build.yml", "workflow_dispatch", "main", sys.argv[1]) else 1)
' "$commit" || {
    echo '历史 artifact 不属于指定构建工作流' >&2; exit 1;
}
archive=$(mktemp "${RUNNER_TEMP:?}/luna-manager-delivery.XXXXXXXX.zip")
# 除 API 元数据外还在下载进程直接限制磁盘写入（Bash 默认每块 1024 字节）。
(unset POSIXLY_CORRECT; set +o posix; ulimit -f 262144; timeout -k 5s 180s gh api "$api/artifacts/$id/zip" > "$archive")
[[ -s $archive ]] || { echo '交付归档为空' >&2; exit 1; }
printf 'LUNA_MANAGER_DELIVERY_ZIP=%s\n' "$archive" >> "${GITHUB_ENV:?}"
