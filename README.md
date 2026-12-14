# Luna Kernel

Luna Kernel 是为 **小米 17（`pudding`，SM8850）** HyperOS 4 / Android 17 打造的 4 KiB GKI 内核。

“Luna”取月亮小巧、安静、纯净的意境。项目以小米官方公开源码和 AOSP GKI 为基线，在保持系统模块兼容的前提下，整合来源明确的修复、必要功能与轻量性能改进。

AnyKernel3 刷机包只替换 `boot` 中的 `Image`，保留原有的 ramdisk、启动镜像头和设备树，沿用 HyperOS 的原厂驱动模块。

## 适用范围

| 项目 | 规格 |
| --- | --- |
| 目标系统 | HyperOS 4 `OS4.0.8.0.XPCCNXM` / Android 17 |
| 内核 | Linux 6.12.92 · arm64 · 4 KiB 页 |
| GKI 基线 | [AOSP kernel/common](https://android.googlesource.com/kernel/common) · `android16-6.12-2026-09_r22` · KMI generation 6 |
| 设备适配参考 | [小米公开源码](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/tree/popsicle-w-oss) · `popsicle-w-oss` |

基线名称中的 `android16` 指 GKI 分支，目标系统为 Android 17。

## 项目特色

- **原厂模块兼容性**：构建时按目标 OTA 核对模块依赖、符号版本和导出冲突。Rust Binder 内置于内核，屏蔽 ROM 中的同名模块，避免重复加载。
- **设备适配**：调整 [DDR MEMLAT 与调度模块的初始化顺序](docs/BUILDING.md#小米-17-ddr-绑定验收)，缓解并行加载时的注册竞争。对符合条件的 [USB OTG 链路](docs/BUILDING.md#usb-otg-主机验收)解除主机侧 Gen1 限制，无需外置解锁模块；实际速率取决于主机、线材和外设。
- **权限与存储保护**：内置 KernelSU（32772 / UAPI 7）和 SUSFS v2.4.0，配套官方 KernelSU Manager。Baseband Guard 限制对基带及关键块设备的写入。保留 SELinux、seccomp 和 CFI。
- **网络支持**：内核默认使用 CUBIC，另支持 BBR v1、FQ 和 IPSet 7.24。[extra-modules](https://github.com/LunaKernel/extra-modules) 以独立的 KernelSU 模块提供 IPSet 用户态工具。
- **编译优化与上游修复**：针对 Oryon-1 调优，结合 AutoFDO 和 ExtTSP 优化热点代码布局。从 AOSP、Linux stable 和主线回移文件系统、内存管理、调度、块层、网络及安全修复。

## 获取与使用

在 [GitHub Actions](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/workflows/build.yml) 中选择对应构建，下载并解压 `luna-delivery-…`。其中包含 **AnyKernel3 刷机包**、配套的 Manager APK 和[校验清单](docs/BUILDING.md#交付与身份)。请勿直接刷入外层压缩包。

刷写前请核对设备代号和完整系统版本，备份当前 `boot`，并确保能够通过 Fastboot 或 Recovery 恢复。

## 文档

- **构建与验证**：[构建指南](docs/BUILDING.md) · [版本验证记录](docs/VALIDATION.md) · [性能评估](docs/PERFORMANCE.md)
- **开发与维护**：[贡献指南](docs/CONTRIBUTING.md) · [兼容性要求](docs/PROJECT_RULES.md) · [维护流程](docs/MAINTENANCE.md)
- **问题报告**：[构建与兼容性问题](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/issues/new?template=bug_report.yml) · [安全漏洞报告](docs/SECURITY.md)

## 许可证

项目自有脚本与补丁按 [GPL-2.0-only](LICENSE) 发布。集成组件继续受各自许可证约束。
