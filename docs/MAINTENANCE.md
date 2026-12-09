# 常规维护流程

适用于 GKI 基线、回移、外部组件和固定依赖更新。先读[项目约束](PROJECT_RULES.md)、[构建说明](BUILDING.md)和[贡献说明](CONTRIBUTING.md)。主仓消费固定输入；[ci-dependencies](https://github.com/LunaKernel/ci-dependencies)制作依赖包；[extra-modules](https://github.com/LunaKernel/extra-modules)独立构建用户态 IPSet 与 KernelSU 模块。

## 1. 准备目标

检查相关仓库的工作区、分支、远端提交和上次验收产物，确定本轮目标与授权范围。常规基线升级必须实际切换 common；遇阻时按证据排查，数次尝试仍无果就报告原因和未完成目标，不以旧基线上的挑选回移代替升级。

## 2. 选择最新已发布 GKI

1. 从[官方发布页](https://source.android.com/docs/core/architecture/kernel/gki-android16-6_12-release-builds)筛选已发布、未取消、符合 `android16-6.12` / KMI 6 / 4 KiB 的条目，先按 Linux 版本、再按 `rXX` 数值选最新。正式版所含补丁视为可信上游内容。
2. 核对构建编号、`Makefile` 和 `build.config.constants`；以 `git rev-parse '<tag>^{commit}'` 固定 `COMMON_COMMIT`，以 `git show -s --format=%ci <commit>` 更新 `KERNEL_BUILD_TIMESTAMP`。同步脚本默认值、版本断言、缓存路径和 AutoFDO 身份。

## 3. 清理回移与补丁

先比较新旧 common 的提交和源码，再枚举 `patches/patch.sh`、`patches/patch_external.sh`、`patches/backports/` 及依赖仓 AK3 模板中的全部改动。按上游设计、完整调用链、实际编译对象和目标 OTA 影响判定：

| 结论 | 操作 |
| --- | --- |
| 已被基线完整吸收 | 删除重复补丁、pin、适配和检查分支。 |
| 部分吸收 | 只保留尚缺的逻辑，核对前置关系和顺序。 |
| 被上游新实现替代 | 使用新实现，移除旧适配。 |
| 仍需要 | 保留来源、目标路径和适用依据。 |
| 不适用或已无实际作用 | 删除；在既有清单留简短理由。 |

性能改动先看实际调用路径和操作量：能显著减少锁或遍历、且无明确回归，即使暂无整机实测也可保留；仅有常数级收益时优先做配对测试。CI 耗时不代表实机性能。小米 vendor hooks 按既定官方清单和 ABI 目的核对，不把接口存在说成策略已启用。

将来源、判定、common 提交、配置/UAPI/ABI 影响和验证结果写入既有回移清单。独立回移使用各自的固定清单和摘要，完成单项应用、撤销、有序重放及最终差异核对。

## 4. 更新外部组件

从已采用的官方渠道选择与现有 pin 配套的候选：

| 组件 | 上游 | 重点 |
| --- | --- | --- |
| KernelSU | `tiann/KernelSU` `main` | 版本、UAPI、签名、preinit、官方 Manager。 |
| SUSFS | `simonpunk/susfs4ksu` 的 `gki-android16-6.12` | common 与 KernelSU 补丁来自同一提交。 |
| Baseband Guard | `vc-teahouse/Baseband-guard` `main` | common 接口、KSU 凭据标记、LSM 接入。 |

在隔离环境先原样应用官方补丁，再叠加[项目产品策略](PROJECT_RULES.md#2-来源与改动边界)。只有出现明确集成冲突时才做不改变上游语义的最小适配；组件内部问题交由上游处理，严重缺陷或无法局部兼容时放弃候选。更新 KernelSU 时同时核对官方 Manager 的提交、run/artifact、摘要、版本、UAPI 和证书。

r21 暂留 SUSFS `ae15e0fb`。与[候选 `13815a70`](https://gitlab.com/simonpunk/susfs4ksu/-/commit/13815a70fb2f25e01783d4dccf5aa031e9facdbc)的两套官方配对补丁在 r21 common / KernelSU `fcd6978b` 上均通过 `git apply --check`，不是应用冲突。候选同时修复 `ksu_handle_execveat_init()` 的凭据引用泄漏并改变符号过滤策略；本轮不改变该策略。旧版仍有引用泄漏及合法符号误过滤，发布前复核上游配对修复，不混用两版补丁。

## 5. 制作并冻结依赖

1. 在主仓提交新来源 pin、补丁清单和适配，作为依赖制作输入。
2. 按[依赖仓 README](https://github.com/LunaKernel/ci-dependencies#readme)用 Linux LF 检出完成官方来源审计、组装和摘要校验；只变回移包时复用未变的工具链、AK3 和 OTA 资产。
3. 用完整 `patches/patch.sh` 和 `patches/patch_external.sh` 在干净消费者环境验证包摘要、manifest 与 `COMMON_COMMIT` 绑定、应用幂等、撤销、重放和最终差异。
4. 发布新依赖后，将真实 URL、归档摘要、安装树摘要以及包内原始 `provenance.json` 的 `CI_TOOLCHAIN_PROVENANCE_SHA256` 回填主仓 `.env`；运行 `patches/init.sh` 验证固定输入能完成初始化。旧本地工具链若缺凭据，可从已核验摘要的原归档取出 `provenance.json` 放在安装目录旁，命名为 `<工具链目录名>.provenance.json` 后重试；不必重装，不以本机生成的清单代替。common 改变时必须重新制作绑定包。合入前回填 `BACKPORT_BUNDLE_URL`、`BACKPORT_BUNDLE_SHA256`、`BACKPORT_BUNDLE_MANIFEST_SHA256`，在无该包下载及解包缓存的检出中跑通 `init`；预置本地包只算候选验证。
5. 更新 OTA 时，先用同包四镜像重建两份绑定的模块清单，与候选 Image 对照必要 tuple、内置替代及模块同名导出。`OS4.0.8.0.XPCCNXM` 的[候选参数](../abi/os4.0.8.0-admission.json)仅供提取器 `--ota os4.0.8.0` 使用，重建时写到新目录，不覆盖当前清单。候选验证不改变默认基线；只有固定镜像已发布且干净 runner 可按 URL 和摘要取得后，才一并切换镜像、清单、构建及下载端 pin 和交付通知里的 OTA 身份。
6. 完成文档与清单后运行 `git diff --check` 和 `bash tools/ci/check.sh`；制作工具变化时再运行依赖仓的轻量检查。

## 6. CI、交付与验收

1. 在 `main` 手动派发 [`build.yml`](../.github/workflows/build.yml)，记录 run、attempt、完整项目 SHA 和关键阶段耗时。CI 通过构建、模块闭包和交付检查后，`notify` 发送 AK3 ZIP 与官方 Manager。
2. 固定 OTA 消费者缺符号、CRC/provider/namespace/vermagic 或其他加载条件不兼容时，修复后重新构建；不能用新参考值替代修复。全量快照的 `DRIFT` 与审计 `WARN` 仅记录，不自动更新 pin，也不要求为此重跑 CI。
3. 记录精确 artifact、原始 Image SHA-256、Telegram 结果和 `release.tsv` 的 `awaiting-device`。通知失败时，先核对是否已送达，再在有效期内复用同次构建产物重跑 notify。
4. Telegram 交付后由用户按[真机验证规则](PROJECT_RULES.md#6-真机验证)验收，绑定 run/attempt、项目提交、Image 摘要和目标 OTA；通过后在[验证记录](VALIDATION.md)记为 `accepted`。

## 7. 收尾

按逻辑单元检查相关仓库状态、提交和产物身份；清理本轮自建且无用途的临时文件，保留来源缓存与验收资料。制作命令留在依赖仓 README，补丁结论留在既有清单，运行证据留在 CI；不要重复创建说明性报告。
