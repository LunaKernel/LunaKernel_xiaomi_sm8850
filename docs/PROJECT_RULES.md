# Luna Kernel 协作约束

本文规定源码变更、构建和评审的技术要求。仓库根目录的 [`.env`](../.env) 记录固定版本、提交、构建参数与参考摘要。访问令牌等私密配置使用仓库 Secrets，不写入构建参数、日志或产物。

## 1. 项目与基线

目标是小米 17（`pudding`）HyperOS 4 / Android 17，当前静态兼容性检查仅针对 `OS4.0.8.0.XPCCNXM`。三种来源各有用途：

| 来源 | 用途 |
| --- | --- |
| 小米 `popsicle-w-oss` | SM8850 SoC/vendor 公开基线；`android/ACK_SHA` 仅供完整性核对。 |
| AOSP `kernel/common` | 实际编译 `Image` 的源码：`android16-6.12`、KMI generation 6、arm64、4 KiB。与小米仓独立检出、校验。 |
| 零售 OTA | 确定目标模块及其期望接口。保留分区 fingerprint 原始字段；GKI 名称和 `system_dlkm` 中的 Android 16 不改变整包的 Android 17 身份。 |

内核 release 使用 `<Linux 版本>-android16-luna-g<干净项目提交前8位>-4k`。

## 2. 来源与改动边界

内核修复取自可追溯的 AOSP/Linux 官方历史。先核对上游意图、目标设备调用路径和已有实现；已吸收或无目标作用的改动不再回移。不能从无关内核整树复制代码。第三方组件保留来源、提交及许可证。

- **回移**：以 [`patches/backports/`](../patches/backports/) 清单限定来源和顺序。selected 集合不可拆；independent 每份清单一个逻辑项（含不可拆的前置和补修），独立固定 SHA-256。用临时 Git index 验证单项应用、撤销和全量有序重放；说明配置、UAPI、syscall、ABI/KMI 影响。小米 vendor hooks 仅引入选定的官方接口及配套 ABI，策略由 vendor 模块提供。
- **限定适配**：Kbuild 特例限 670/680 的 kallsyms 索引和参数探测缓存，验证结果及参数顺序等价，保留原生 Kconfig 语法。tegra_mc 补丁仅用 `ANDROID_KABI_TYPE_STRING` 固定两个不透明指针的版本字符串；固定 SHA-256、patch-id 和差异，不改布局、机器 ABI 或运行时代码。
- **小米 17 设备特例**：[DDR MEMLAT 顺序适配](../patches/mi17-memlat-order.patch)是项目自有代码，仅允许固定调度模块首次初始化前有界等待 DDR 组绑定，超时放行。不改原厂模块、投票接口或闭包，不改写初始化返回值。按[实际绑定与监视器](BUILDING.md#小米-17-ddr-绑定验收)验收，不能仅凭模块加载成功判定。更换 OTA 须复核模块 Build ID、DT、加载脚本与竞争条件；厂商解决后移除。
- **USB 主机适配**：[项目自有补丁](../patches/sm8850-usb-host.patch)仅按启用的 DWC3 OTG 拓扑、速率声明、PHY 校准及限速条件判定，不检查品牌、机型或 SoC 名称。仅在初始化时移除展开树中单独的 `host-force-gen1`，不改交付的 DTB/DTBO、原厂模块、寄存器或其他属性。适配命中不等于 Gen2 协商成功。更换 OTA 须复核驱动读取路径和[主机验收](BUILDING.md#usb-otg-主机验收)；不扩大正式支持范围。
- **KernelSU / SUSFS**：内置 KernelSU，嵌入独立构建的 arm64 静态 preinit runner。SUSFS 的 common、KernelSU 补丁来自同一官方提交；只交付内核能力，保留原生 inotify fdinfo，关闭 `OPEN_REDIRECT`，日志默认关闭。外部组件先原样接入，只做必要的集成适配，不代修组件内部问题。
- **BBG / IPSet**：BBG 按 KernelSU 凭据保护块设备及 raw SCSI、UFS BSG、io_uring、共享可写映射入口，保留官方槽位匹配、boot/recovery 白名单和限速日志。主仓保留 IPSet 内核支持，用户态模块由 [extra-modules](https://github.com/LunaKernel/extra-modules) 独立交付。

## 3. 小米 17 可启动兼容性硬门禁

**判定依据是目标 OTA 能否启动、模块能否加载，不是整张符号表是否与上次相同。** 覆盖同一 OTA 的 `boot`、`vendor_boot`、`vendor_dlkm`、`system_dlkm`，含按硬件或服务条件加载的模块，不限于一次启动的 `lsmod`。

| 检查对象 | 判定 |
| --- | --- |
| 目标模块及其依赖 | 所需符号缺失、CRC 与 stock 期望不符，或 provider、导出类型、namespace、相关类型、依赖顺序、vermagic、CFI/BTF 不兼容：阻断。Image 新增导出若与应加载的原厂模块同名也阻断；无冲突的新增导出只记参考差异。新增交付模块须与 Image 同次构建并单独验证。 |
| 启动和核心功能 | 保持架构、页大小、KMI 代际、模块版本机制，以及存储、显示、Binder、SELinux/LSM、seccomp、BPF 和设备安全路径所需的配置与语义。新增启动检查须指出具体失败机制。 |
| 全量参考快照 | 导出、QCOM/Xiaomi 名单、STG、完整配置、`modules.order` 对照参考并归档。`DRIFT`（有差异）与 `WARN`（参考无效或审计未完成）不阻断交付，不自动更新基准。实际符号表与目标清单仍须通过硬检查。 |

不得通过删减验证对象、更改实际符号提供者记录或扩大例外范围绕过检查。没有导出且没有目标消费者的两个 C Binder tracepoint 记 `-`。项目功能、源码来源、构建策略与交付完整性均单独检查，与启动兼容性分开判定。

## 4. 脚本职责

主仓消费固定输入；[ci-dependencies](https://github.com/LunaKernel/ci-dependencies) 按主仓固定提交制作依赖，记录来源、许可证、manifest 和内容摘要。`init.sh` 校验源码、归档、输入绑定和安装树；`patch.sh` 应用项目适配和官方回移，核对 patch-id、允许路径及幂等性；`patch_external.sh` 接入外部组件；`build.sh` 编译、检查、打包。后两阶段分别执行[源码校验](../patches/source_checks.sh)，不复用上次结果。源码树须干净，或能由补丁反向校验与精确差异证明。

完整编译仅经[构建 CI](BUILDING.md#github-actions)手动触发：`main` 用于正式交付，`experimental/<短名>` 用于实验验证，沿用同一套门禁。实验分支可执行带通知的工作流，应限制其写权限，派发前核对目标提交及工作流。实验产物不能替代主线交付或实机验收。

| 位置 | 用途与保留规则 |
| --- | --- |
| `kernel_out/` | 只放 Image、AK3 ZIP、官方 Manager APK。每套用提交和上海时间命名，同名不覆盖。保留最新三套；第四套通过实机验收后才清理最旧一套。构建开始或失败时不删除旧产物。 |
| `work/` | 工具、缓存和中间文件；`audit/`、`components/` 只按构建命名轮换，各保留最近三份（含失败审计）。 |
| `evidence/` | 本地 OTA 镜像与实机验证资料，不自动清理。 |

以上目录及 `sources/`、日志、转储和测试包不提交。检查失败时修复输入或构建过程，不直接修改产物。新增产物目录须事先明确用途和保留规则，并经维护者确认。

## 5. 构建与发布门槛

[构建说明](BUILDING.md) 给出运行入口，具体断言在 [`patches/build.sh`](../patches/build.sh)。以下要求不能用全量快照匹配代替：

- **OTA 身份与 Binder**：重建清单时校验同 OTA 四分区、提取工具及 `dlkm` 的 AVB 哈希树与 EROFS 内容；常规构建校验固定 `system_dlkm.img` 的大小、SHA-256 及清单绑定。103 个 `system_dlkm` 模块中，102 个纳入严格静态门禁；符号、CRC 和导出属性核验不代替实机模块加载验收。唯一替代是内置 Rust Binder（含 Binderfs），关闭 C Binder 及其专用 Binderfs；保留 vendor hooks 和原始 cmdline，以 `CMDLINE_EXTEND` 追加 `module_blacklist=rust_binder`。用 `modules.builtin`、`modules.order`、`System.map` 及实际 cmdline 证明替代和屏蔽。旧 `.ko` 的身份、原始需求及无导出、无依赖或反向依赖证据仍保留，不宣称可加载。
- **关键配置**：只交付 4 KiB；保持 SMP、PREEMPT、模块与 BASIC/EXTENDED_MODVERSIONS、GENDWARFKSYMS、vendor hooks、IKCONFIG、CFI、Rust、BPF JIT、module BTF、MODULE_ALLOW_BTF_MISMATCH 和 FUSE BPF。关闭 `LOCALVERSION_AUTO`、`TRIM_UNUSED_KSYMS`、强制模块签名和 Full/Thin LTO。遵循 stock 写回节流（`BLK_WBT=y`、`BLK_WBT_MQ=n`）、原生 Unicode/casefold 和 F2FS `LOOKUP_PERF`。
- **设备及安全配置**：保持 `BPF_UNPRIV_DEFAULT_OFF` 与 seccomp；普通应用应为 `Seccomp: 2`，获准 root 可为 `0`。关闭 DMA-BUF system/CMA heaps、GUNYAH_QCOM_PLATFORM、ARM_SMMU、ARM_SMMU_V3、ARM_SMMU_V3_PKVM、QCOM_IOMMU；启用 ARM_PKVM_GUEST、VFIO_PKVM_IOMMU、PKVM_PVIOMMU。LSM 槽数精确匹配启用项，BBG 占一槽，KernelSU 不额外注册。
- **编译身份**：固定 AOSP 工具链，Clang/Rust 的 LLVM 主版本一致，保持 Rust inline helpers。AutoFDO 必须用固定 common 自带的 `kernel.afdo`，核对 blob、摘要、LLVM 可读性和实际 C/Rust sample-use 命令；不得静默回退。保持 `LTO_NONE`、Profi 单路径增广，ExtTSP 仅用于有 profile 的函数。Rust 用 softfloat，以 `-strict-align,-neon` 收尾；只对 core 启用固定前端线程数，保留 jobserver、单 CGU；早期启动 C 仍严格对齐。
- **交付**：AK3 仅替换 Image，不改 DTB/DTBO、vendor modules、ramdisk 或 boot header；保留 `kernel.string=Luna Kernel for Xiaomi 17`、`do.devicecheck=0`。从已校验的模板、BusyBox 和 MagiskBoot 组装，不提交预制 ZIP。Manager 必须来自匹配 KernelSU 的官方 main CI，验证提交、run/artifact、归档与 APK 摘要、版本、UAPI、实际签名证书；纳入 `.build-artifacts` 与 `release.tsv`，历史包按当时清单验证。KernelSU 维持 built-in；切换 LKM 须另行审计安装入口、模块交付、闭包及真机加载。

## 6. 真机验证

1. **版本识别**：用[交付清单](BUILDING.md#交付与身份)核对项目提交和 Image SHA-256，记录完整 OTA 版本、启动槽位、`uname -a` 和 `/proc/version`。
2. **功能检查**：核对启动、模块加载、关键硬件、Binder、KernelSU/SUSFS/BBG、SELinux/LSM、BPF 和 IPSet。结合 bootconfig、cmdline、verified boot 与 dmesg、logcat、pstore 排查 panic、Oops、watchdog 及持续严重错误。隐藏环境的 green/locked 属性不能单独证明启动状态。
3. **结果记录**：仅在对应的项目提交、Image SHA-256 和 OTA 组合明确通过实机验收后，才在[验证记录](VALIDATION.md)中标记 `accepted`。专项结果注明测试范围和测量条件，例如 USB 协商速率取自实际外设节点。

### 运行时性能

保留 Rust Binder 九项 AutoFDO 映射。按[性能判据](PERFORMANCE.md)离线分析候选改动，以可比版本为对照，评估组合后的累计成本和回归。改动应可独立回退，不按组合结果分摊单项收益。预筛不得自动改变构建输入，不放宽来源、启动、模块、安全或交付门禁。

## 7. 提交规范

提交按可回退的逻辑单元拆分；标题、来源和验证要求见[贡献说明](CONTRIBUTING.md)。放宽目标 OTA 闭包、关闭安全或调试能力、扩大来源范围或改变仅替换 Image 的交付方式，须事先说明影响并取得维护者批准。
