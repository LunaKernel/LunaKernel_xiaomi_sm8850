# CI 构建 Luna Kernel

## GitHub Actions

- **本地检查**：在仓库根目录运行 `bash tools/ci/check.sh`，检查差异、脚本语法、单元测试、输入 pin 与工作流。推送到 `main` 或向 `main` 提 PR 时，[轻量检查](../.github/workflows/check.yml)自动运行，不编译内核。
- **完整构建**：在 Actions 选择 [Build Luna Kernel](../.github/workflows/build.yml) → **Run workflow** → `main`。`build` 在 Linux runner 上从干净提交构建、校验并上传产物，不创建 GitHub Release。任务摘要列出提交、构建身份、各阶段耗时、缓存命中及参考差异。
- **通知**：`notify` 用仓库 secrets `TG_BOT_TOKEN`、`CHAT_ID` 将同次构建的 AK3 ZIP 和官方 Manager APK 发到 Telegram。若只在通知阶段失败，先核对是否已部分送达；在产物有效期内单独重跑失败的 job，无需重新编译。

## 输入与流程

固定来源、版本、URL 和摘要见 [`.env`](../.env)。[CI 调度脚本](../tools/ci/run_build.sh)按以下顺序执行：

| 阶段 | 输入与输出 |
| --- | --- |
| [init](../patches/init.sh) | 校验或下载源码、回移包、工具链、AK3 模板、固定 OTA 的 `system_dlkm.img` 和官方 Manager APK。`INIT_FETCH_JOBS` 只控制准备依赖的并发。 |
| [patch](../patches/patch.sh) → [patch_external](../patches/patch_external.sh) | 在固定 common 上应用官方回移，再接入已准备的外部组件。 |
| [build](../patches/build.sh) | 生成配置、编译 4 KiB Image，核对目标模块、关键配置和交付件，归档审计并打包。 |

常规 CI 比对 `system_dlkm.img` 的固定摘要及清单绑定，不需整包 OTA。重建清单时用**同一 OTA** 的 `boot`、`vendor_boot`、`vendor_dlkm`、`system_dlkm` 镜像；[提取工具](../tools/extract_xiaomi17_android17_stock_common_kmi.py)校验 `dlkm` 的 AVB 哈希树并提取 EROFS，`--avbtool` 可指定工具路径，`--common-repo` 指向 AOSP 历史仓库。镜像不进刷机包。

## 编译策略

- 调整架构和工具链时，在 `.env` 查 `SM8850_C_ARCH`、`SM8850_RUST_FEATURES` 和工具链 pin；用本次 C/Rust 编译命令及 LLVM 属性核对实际生效值。普通 Rust 与早期启动 C 的对齐要求不同。
- AutoFDO 使用固定 common 自带的 profile；`KERNEL_AUTOFDO_LLVM_FLAGS`、`KERNEL_EXTTSP_LLVM_FLAGS` 控制权重推断及有 profile 函数的布局，`RUST_CORE_THREADS` 只控制 Rust core 前端。KernelSU preinit 是独立静态用户态程序，不继承内核优化参数。
- 增量输出在 `work/cache/kernel/`，ccache 在 `work/cache/ccache/`。CI 分别恢复已校验的依赖和编译缓存；排查慢构建时对照各阶段耗时与 ccache 统计，不只看是否恢复缓存。

## 交付与身份

从该次 Actions 运行下载 `luna-delivery-<run_id>-<attempt>`：内含**只替换 Image 的 AK3 ZIP、配套官方 Manager APK 和 `delivery.json`**。清单记录提交、构建身份和附件摘要；需要独立 Image 时从 AK3 ZIP 提取。审计 ZIP 单独下载，两类产物均保留 30 天。runner 对应目录为 `kernel_out/<build_id>/` 和 `work/audit/<build_id>/`。

固定 OTA 的目标闭包不兼容会阻断打包。参考 `DRIFT` 或审计 `WARN` 记录在任务摘要和审计包的 `summary.tsv`，不要求改 pin 或重跑；宿主加速取证只记日志。Manager 缺失时恢复同摘要官方 APK 或重新审查 pin，不以本地编译件替代。构建通过仍为 `awaiting-device`；实机状态见[验证记录](VALIDATION.md)，完整边界见[项目约束](PROJECT_RULES.md)。
