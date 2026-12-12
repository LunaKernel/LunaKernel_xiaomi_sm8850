# CI 构建 Luna Kernel

## GitHub Actions

- **本地检查**：在仓库根目录运行 `bash tools/ci/check.sh`，检查差异、脚本语法、单元测试、输入 pin 与工作流。推送到 `main` 或向 `main` 提 PR 时，[轻量检查](../.github/workflows/check.yml)自动运行，不编译内核。
- **完整构建**：在 Actions 选择 [Build Luna Kernel](../.github/workflows/build.yml) → **Run workflow** → `main`。`build` 在 Linux runner 上从干净提交构建、校验并上传产物，不在主仓打 tag 或创建 GitHub Release。任务摘要列出提交、构建身份、各阶段耗时、缓存命中及参考差异。
- **通知**：`notify` 用仓库 secrets `TG_BOT_TOKEN`、`CHAT_ID` 将同次构建的 AK3 ZIP 和官方 Manager APK 发到 Telegram。50 MB 是单个 Telegram 附件的发送上限，不限制 Actions 归档。若只在通知阶段失败，可直接下载同次交付件；若是临时网络错误，先核对是否已部分送达，再在产物有效期内单独重跑通知，无需重新编译。

## 输入与流程

固定来源、版本、URL 和摘要见 [`.env`](../.env)。[CI 调度脚本](../tools/ci/run_build.sh)按以下顺序执行：

| 阶段 | 输入与输出 |
| --- | --- |
| `metadata` | 在准备宿主机、恢复大缓存前，固定构建身份，核对两份仓内 OTA 清单、四分区摘要绑定和必要符号数量；不下载镜像。 |
| [init](../patches/init.sh) | 校验或下载源码、回移包、工具链、AK3 模板、固定 OTA 的 `system_dlkm.img` 和官方 Manager APK。`INIT_FETCH_JOBS` 只控制准备依赖的并发。 |
| [patch](../patches/patch.sh) → [patch_external](../patches/patch_external.sh) | 在固定 common 上应用官方回移，再接入已准备的外部组件。 |
| [build](../patches/build.sh) | 生成配置、编译 4 KiB Image，核对目标模块、关键配置和交付件，归档审计并打包。 |

常规 CI 只需已固定的 `system_dlkm.img` 和清单，不下载仅供重建的解析工具。重建时用 `bash patches/init.sh --stock-tools` 准备专用工具，另备**同一 OTA** 的四个镜像、固定工具链及分类用的 AOSP 历史提交。[提取器](../tools/extract_xiaomi17_android17_stock_common_kmi.py)先校验工具和分区摘要，再核验两份 `dlkm` 的 AVB 哈希树、提取 EROFS，生成 [vmlinux 需求](../abi/xiaomi17-android17-stock-common-abi.tsv)，用 `--module-exports-output` 同次写出[原厂模块导出清单](../abi/xiaomi17-android17-stock-module-exports.tsv)。`--avbtool` 校验工具及其运行库的固定摘要，不接受 PATH 里任意一个同名程序；`--common-repo` 须含官方标签 `android16-6.12-2026-06_r8`，不是常规 CI 的单提交检出。`extract-ikconfig` 默认取自 `.env` 的 `COMMON_SOURCE_DIR`；可用 `--extract-ikconfig` 指定同摘要的副本。镜像不进刷机包。

提取器仅接受 `OS4.0.8.0.XPCCNXM` 的固定镜像。将四镜像放在 `evidence/os4.0.8.0/`，用空目录保存重建结果，与仓内两份清单逐字节对照（`$history` 为上述历史仓，`$symvers` 为待核对内核实际编译出的五列 `Module.symvers`）：

```bash
out=$(mktemp -d)
python3 tools/extract_xiaomi17_android17_stock_common_kmi.py \
  "$out/abi.tsv" --module-exports-output "$out/exports.tsv" \
  --system-dlkm-image evidence/os4.0.8.0/system_dlkm.img \
  --common-repo "$history" --module-symvers "$symvers"
cmp "$out/abi.tsv" abi/xiaomi17-android17-stock-common-abi.tsv
cmp "$out/exports.tsv" abi/xiaomi17-android17-stock-module-exports.tsv
```

## 编译策略

- 调整架构和工具链时，在 `.env` 查 `SM8850_C_ARCH`、`SM8850_RUST_FEATURES` 和工具链 pin；用本次 C/Rust 编译命令及 LLVM 属性核对实际生效值。普通 Rust 与早期启动 C 的对齐要求不同。
- AutoFDO 使用固定 common 自带的 profile；`KERNEL_AUTOFDO_LLVM_FLAGS`、`KERNEL_EXTTSP_LLVM_FLAGS` 控制权重推断及有 profile 函数的布局，`RUST_CORE_THREADS` 只控制 Rust core 前端。KernelSU preinit 是独立静态用户态程序，不继承内核优化参数。
- `SM8850_HOT_C_OBJECTS` 按完整目标路径选择调度、futex、内存、VFS、epoll 和 Unix 套接字的内置 C 对象。`SM8850_HOT_C_FLAGS` 启用固定 Clang 的 MLGO 寄存器驱逐模型和 16 字节循环对齐（最多填充 8 字节），不更改函数对齐或优化等级。预检和完整审计核对实际命令，不传入 Rust、最终 bitcode 编译、早期启动或 LZO。
- 仅 `rust_binder_main.o` 的 rustc 通过 [符号对照表](../patches/rust-binder-autofdo.map) 匹配原始样本。`name` 后的十进制长度与完整 Rust v0 名字构成一个 LLVM 名称，不改 crate 身份，不二次加载 profile。更新 common、profile 或 rustc 时，逐项复核采样源码（`kernel/common` 的 `f82d63769e69a466e16c4895f07a627665651cea`）与目标函数体、有效行偏移及实际符号；不同体、越界或只靠模糊同名的函数不映射。审计包 `binder-autofdo.current.tsv` 列出实际 `AppliedSamples` 记录数和 bitcode 入口权重，前者不是运行次数。
- 增量输出在 `work/cache/kernel/`，ccache 在 `work/cache/ccache/`。源码、工具链等依赖按组件校验和保存。后续打包工具下载失败，不影响已验组件在重跑中复用；未完成校验的组件不保存。精确命中仅跳过再次保存所需的扫描，不跳过输入校验：例如工具链仍须核对原始来源凭据及安装树。ccache 在 init 成功后、进入编译前才恢复。排查慢构建时对照各阶段耗时与 ccache 统计，不只看是否恢复缓存。
- Image 内嵌配置与版本检查、目标 OTA 符号/CRC/提供者与同名冲突检查均为硬门禁。STG 只作参考：提取最多 300 秒，CI 另为强制终止留 5 秒、为归档和打包留 180 秒。不足以启动或提取超时记 `WARN`，不据残缺输出判断差异。

## 小米 17 运行时对照

在仓库根目录用 Zig 0.14.1 交叉编译一次，后续复用**同一二进制**。运行前确认 ADB 指向获准测试的 `pudding`、已允许 `su` 只读采集环境、手机静置且屏幕与供电状态一致。启动至少 5 分钟且负载稳定后，每版执行一次 `--serial`，自动独立运行三次，不将一次内的批次当作三次测试。中断保留原始记录，不择优补样。它临时上传到 `/data/local/tmp/luna-mi17-bench-v1`，普通 shell 限时执行，核对摘要后删除；不锁频、清缓存或改变系统策略。原始批次、二进制摘要和前后环境写到 `evidence/device/`，不提交。

```bash
mkdir -p work/tools
zig cc -target aarch64-linux-musl -O2 -static -s -Wall -Wextra -Werror -pthread \
  tools/mi17_bench.c -o work/tools/luna-mi17-bench-v1
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL"
python3 tools/mi17_bench.py --compare "$BASE1" "$BASE2" "$BASE3" --new "$NEW1" "$NEW2" "$NEW3"
```

CPU 4/7 交替运行，预热后取 11 批的单次均值中位数、MAD 和批均值 P90，不是单请求尾延迟。对照要求每版至少三份独立记录，取所有运行都满足起止同频且各至少 5 批的交集；匿名缺页另按每次操作的实际缺页数分组，避免把大页命中率变化算作优化。各次先取批次中位数，组内再取中位数，正百分比为耗时下降。对照保留每次结果，频率端点不能排除批内变频，也不能反映 Binder 服务端频率。PMU 不可用显示 `-`。先看纯用户态对照和温控、频率上限，再看 Binder（服务管理器同步 PING 和版本 ioctl 分开）、同簇跨核唤醒、VFS 缓存读、匿名缺页、Unix 套接字及 epoll。差值落在自然离散范围或缺少同频样本时不下性能结论。该基准不代表冷启动、闪存吞吐或实机功能验收。

## 交付与身份

从该次 Actions 运行下载 `luna-delivery-<run_id>-<attempt>`：内含**只替换 Image 的 AK3 ZIP、配套官方 Manager APK 和 `delivery.json`**。清单记录提交、构建身份、两个附件的摘要，以及原始 Image 和审计 ZIP 的 SHA-256（`image_sha256`、`audit_sha256`）。从 AK3 ZIP 提取 Image 后，可用该值核对待验收的内核。审计 ZIP 单独下载，两类产物均保留 30 天。runner 对应目录为 `kernel_out/<build_id>/` 和 `work/audit/<build_id>/`。

固定 OTA 的目标闭包不兼容会阻断打包。参考 `DRIFT` 或审计 `WARN` 记录在任务摘要和审计包的 `summary.tsv`，不要求改 pin 或重跑；宿主加速取证只记日志。Manager 缓存缺失、上游临时工件已不可用时，可在手动派发的 `manager_delivery_artifact_id` 填**本仓未过期的历史 `luna-delivery-…` 工件 ID**（不是 run ID）。只有缓存未命中才下载这个确切工件，只取 APK，按当前固定摘要、签名、接口重新验证；不采信历史包自述身份，不查找 latest。若没有可用副本，仍须重新审查来源，不以本地编译件替代。构建通过仍为 `awaiting-device`；实机状态见[验证记录](VALIDATION.md)，完整边界见[项目约束](PROJECT_RULES.md)。
