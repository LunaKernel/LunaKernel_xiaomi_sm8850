# 贡献指南

提交前阅读[项目约束](PROJECT_RULES.md)。基线升级和组件更新按[维护流程](MAINTENANCE.md)执行；安全问题走[私密报告渠道](SECURITY.md)。

## 一个提交应说明什么

- **用途**：改了哪条小米 17 实际路径，影响哪些配置、UAPI、syscall 或目标 OTA 模块。按可独立回退的逻辑单元提交；标题用简练中文，类型限 `chore`、`feat`、`fix`、`refactor`、`docs`（如 `docs(ci): 精简构建说明`）。
- **来源**：回移在[既有清单](../patches/backports/)记录完整 commit、提交者日期（`git show -s --format=%cs`）、patch-id、路径与适配，保留上游归属。贡献者须有权按文件现有许可证分发；第三方代码单独标注来源和许可证。
- **验证**：本地运行 `git diff --check` 和相关脚本语法检查；完整轻量检查用 `bash tools/ci/check.sh`。在 PR 中写明已验证的范围与结果；需要编译时用[构建 CI](BUILDING.md#github-actions)，不以旧 Image 的验收代替。

性能变更按[运行时优化](PERFORMANCE.md)说明上一通过组合、本批增量、理论依据、热点与慢路径代价、验证范围和回退方法。区分离线推断与组合实测。文档只维护当前决策、可复用经验和操作指引；逐轮数据留在证据中，沿革查 Git，不追加实验流水账。

只提交源码、必要的 pin 和记录。不提交缓存、工具链、分区镜像、设备日志或构建产物。
