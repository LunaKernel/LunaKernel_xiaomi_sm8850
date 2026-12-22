"""手动构建和通知共用的分支规则，不从检出的 SHA 推断分支。"""

import os
import re
import sys


def is_experimental(ref):
    if ref == "refs/heads/main":
        return False
    if re.fullmatch(r"refs/heads/experimental/[a-z0-9]+(?:-[a-z0-9]+)*", ref or ""):
        return True
    raise ValueError("构建分支缺失或不受支持")


if __name__ == "__main__":
    try:
        is_experimental(os.environ.get("GITHUB_REF"))
    except ValueError as error:
        sys.exit(f"[FAIL] {error}")
