# Luna Kernel

Luna Kernel 是为小米 17（`pudding`）HyperOS 4 / Android 17 打造的 4 KiB GKI 内核。

项目以小米官方公开源码和 AOSP GKI 为基线，集成可追溯修复、KernelSU/SUSFS 与 SM8850 编译优化，保留目标系统模块兼容性检查。

## 支持范围

| 项目 | 版本 |
| --- | --- |
| 设备 | 小米 17（`pudding`） |
| 当前静态模块闭包 | HyperOS 4 `OS4.0.8.0.XPCCNXM` / Android 17 |
| 历史实机验收系统 | `OS4.0.6.0.XPCCNXM`（仅限下述 Image） |
| 内核 | Linux 6.12.92（r21）、4 KiB |
| AOSP 基线 | `android16-6.12-2026-09_r21` / KMI generation 6 |
| 安装方式 | AnyKernel3，仅替换 boot 中的 `Image` |

已验收 Image 与系统版本见[验证记录](docs/VALIDATION.md)。刷写前请备份当前 boot，并确保能够进入 Fastboot 或 Recovery 恢复。

## 上游

- 小米 SoC/vendor 公开基线：[MiCode/Xiaomi_Kernel_OpenSource](https://github.com/MiCode/Xiaomi_Kernel_OpenSource)，`popsicle-w-oss`。
- 实际 GKI Image 源码：[AOSP kernel/common](https://android.googlesource.com/kernel/common)，`android16-6.12-2026-09_r21`。

`android16` 是 GKI/KMI 分支名；目标 ROM 为 Android 17。源码、组件与工具链的完整提交和摘要统一固定于 [`.env`](.env)。

## 功能与改进

- KernelSU 内置，version code 32761 / UAPI 6；每次交付配套官方 CI Manager APK。
- SUSFS v2.4.0；`OPEN_REDIRECT` 未编译，调试日志默认关闭。
- Baseband Guard，保护基带及关键块设备写入口。
- IPSet 7.24 内核支持与独立 KernelSU 用户态模块；用户态模块在 [extra-modules](https://github.com/LunaKernel/extra-modules) 独立构建和交付。
- Rust Binder 内置，屏蔽 ROM 同名模块；保留 seccomp、CFI、BPF JIT、FUSE BPF、pKVM guest、BBR v1 与 FQ 等能力。
- Oryon-1 编译调优、固定 SM8850 ISA、AutoFDO 与仅对有 profile 函数启用的 ExtTSP；以 `-O2` 为主，保持 `LTO_NONE`。
- 回移 AOSP、Linux stable 和 mainline 中当前基线仍缺少的文件系统、内存、调度、块层、网络与安全修复。

完整回移来源与顺序见 [`patches/backports/`](patches/backports/)；独立回移可单独审计和回退。

## 构建

完整编译统一通过 GitHub Actions 的 `build.yml` 从 main 手动触发，操作与产物下载见 [CI 构建说明](docs/BUILDING.md)。固定依赖、AnyKernel3 模板源码与 OTA 校验镜像由 [ci-dependencies](https://github.com/LunaKernel/ci-dependencies) 管理，主仓在初始化时下载并校验固定输入。通过内容、模块闭包与发布检查后，交付 Image、AnyKernel3 ZIP、官方 Manager APK 和构建审计。

## 验证状态

`6.12.92-android16-luna-g1d3c30f1-4k` 已在 `OS4.0.6.0.XPCCNXM` 完成实机验收，并通过同一 OTA 的静态模块闭包核对。该验收不适用于 `OS4.0.8.0.XPCCNXM`；完整记录见[验证记录](docs/VALIDATION.md)。

## 文档

- [项目协作约束](docs/PROJECT_RULES.md)
- [CI 构建、输入与验证方法](docs/BUILDING.md)
- [运行时优化：累计成本、热冷路径取舍与任务清单](docs/PERFORMANCE.md)
- [验证记录](docs/VALIDATION.md)
- [贡献与回移维护](docs/CONTRIBUTING.md)
- [安全问题](docs/SECURITY.md)

## 许可证

项目自有脚本与补丁按 [GPL-2.0-only](LICENSE) 发布。集成组件继续受各自许可证约束。
