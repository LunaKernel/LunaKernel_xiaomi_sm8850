#!/usr/bin/env bash
# 轻量检查不准备内核源码、不编译、不访问 Telegram。
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "${ROOT}"
export PYTHONDONTWRITEBYTECODE=1

fail() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }

check_range() {
    local base="${CI_CHECK_BASE:-}" head
    git diff --check
    if [[ "${GITHUB_ACTIONS:-}" != true ]]; then
        git diff --cached --check
        git show --first-parent --format= --check HEAD
        return
    fi
    head="$(git rev-parse HEAD)"
    [[ "${GITHUB_SHA:-}" == "${head}" && "${base}" =~ ^[0-9a-f]{40}$ ]] || fail '缺少有效事件基线或检出与事件提交不符'
    case "${GITHUB_EVENT_NAME:-}" in
        pull_request)
            # checkout 是测试合并提交，比较相对目标分支的净改动，而非 combined diff。
            [[ "$(git rev-parse --verify 'HEAD^1')" == "${base}" ]] || fail 'PR 合并提交的第一父提交与事件基线不符'
            ;;
        push)
            if [[ "${base}" == '0000000000000000000000000000000000000000' ]]; then
                # 新建分支没有旧端点，整个新树都属于本次推送。
                base="$(git hash-object -w -t tree --stdin </dev/null)"
            elif ! git cat-file -e "${base}^{commit}" 2>/dev/null; then
                # 多提交或 force push 只需另一端的树，不需要共同祖先或完整历史。
                GIT_TERMINAL_PROMPT=0 timeout --kill-after=5s 90s git fetch --no-tags \
                    --no-recurse-submodules --depth=1 origin "${base}" || fail "无法取得 push 旧端点 ${base}，不缩小检查范围"
            fi
            ;;
        *) fail '轻量 CI 缺少受支持的变更事件' ;;
    esac
    printf '[CHECK] %s: %s -> %s\n' "${GITHUB_EVENT_NAME}" "${base}" "${head}"
    git diff --check "${base}" "${head}" --
}

[[ $# == 0 || ( $# == 1 && ${1-} == --range-only ) ]] || fail '用法: check.sh [--range-only]'
check_range
[[ $# == 0 ]] || exit 0
. ./.env
for script in patches/*.sh tools/ci/*.sh; do
    bash -n "${script}"
done
python3 - <<'PY'
from pathlib import Path
for path in (*Path('tools').glob('*.py'), *Path('tools/ci').glob('*.py')):
    compile(path.read_text(), str(path), 'exec')
PY
# 先检查 checkout 内的固定输入与清单，无需下载依赖；随后执行完整离线回归。
bash tools/ci/run_build.sh check-input
python3 -m unittest discover -s tools/ci -p 'test_*.py'

# actionlint 是固定摘要的宿主检查工具，留在可复用工具目录。
checker="work/tools/ci/actionlint-${CI_ACTIONLINT_VERSION}"
archive="${checker}/actionlint.tar.gz"
mkdir -p "${checker}"
if [[ ! -f "${archive}" ]]; then
    timeout --kill-after=10s 3m curl --fail --location --proto '=https' \
        --connect-timeout 15 --max-time 150 --retry 2 \
        --header 'Accept: application/octet-stream' "${CI_ACTIONLINT_URL:?缺少 actionlint URL pin}" \
        --output "${archive}.part"
    mv "${archive}.part" "${archive}"
fi
printf '%s  %s\n' "${CI_ACTIONLINT_ARCHIVE_SHA256}" "${archive}" | sha256sum --check --status
tar -xzf "${archive}" -C "${checker}" actionlint
"${checker}/actionlint" -shellcheck= .github/workflows/check.yml .github/workflows/build.yml
