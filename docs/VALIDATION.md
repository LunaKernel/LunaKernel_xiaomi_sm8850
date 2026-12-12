# 验收记录

本文按产物记录状态，不把 CI 成功、Telegram 送达或静态 OTA 核验写成真机验收。`accepted` 只表示用户已在对应设备和 OTA 上确认该 **同一 Image**；其余均为 `awaiting-device`。

[性能对照](PERFORMANCE.md)中的基线、实验镜像和单项性能结论不改变此表状态。性能比较也须绑定实际版本与 OTA，不以功能验收推断加速。

## 已验收基准

- 项目提交：`1d3c30f1945ad2c70bbf084886339649b3017123`；Image SHA-256：`2bdae1def07346f10da42449130fa00f26a660eabf2415198a9c671464b9f124`；产物目录：`kernel_out/luna-xiaomi17-g1d3c30f1-20261031-0332/`，审计目录：`work/audit/luna-xiaomi17-g1d3c30f1-20261031-0332/`。
- 原构建审计针对 `OS4.0.0.9.XPCCNXM` OTA；之后复用**完全相同的 Image** 对 `OS4.0.6.0.XPCCNXM` 的四镜像、payload、AVB/EROFS 和模块闭包做了静态核验，记录在 `evidence/os4.0.6.0/`。该静态核验没有重新编译内核，也没有改变 Image 配置或优化参数。
- 复用 Image 的静态结果：4090 项 vmlinux 依赖无缺符号、CRC 或 provider 错误；namespace、GPL 导入和依赖图通过；677 个普通模块严格闭包，stock Rust Binder 按内置替代审计。2026-11-08，用户确认该 Image 在小米 17 `pudding` / Android 17 / `OS4.0.6.0.XPCCNXM` 上通过真机验收，状态为 `accepted`。详细设备身份在 `evidence/device/luna-xiaomi17-g1d3c30f1-20261031-0332/`。

## r20 交付（2026-12-08）

- 项目提交：`8470594a207ee3308b24f6f68421d71f14cdcb43`；交付 CI：[47987395748](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/runs/47987395748)，build 与 notify 成功；原始 Image SHA-256：`1d9047c64cf3ef77b7d79556c441f8ea00845e4b85519b7b70b269b593ff808d`。
- 构建 `luna-xiaomi17-g8470594a-20261208-1233` 通过 4090 项固定 OTA 依赖核对。AK3 ZIP 与官方 Manager 已送达 Telegram，状态为 `awaiting-device`。

## 其他已交付但未验收的候选

下表只保留能定位源码、CI 和 Image 的身份；各自 `release.tsv` 均为 `awaiting-device`，不能继承已验收基准的结论。

| 项目提交 | CI run | Image SHA-256 | 审计目录 |
|---|---:|---|---|
| `d004b436eb09726443dcaf9e2f81a1f4bb0ee2e7` | [43029955349](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/runs/43029955349) | `a2471f75abd23d52c47389b036889fdb4f696414f767bbda637d5e77ebe35938` | `work/audit/luna-xiaomi17-gd004b436-20261111-2132/` |
| `17e768beb96781321725ab50c46bb48ea9d54aa0` | [42980392805](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/runs/42980392805) | `02d86d96aeac84d93b4d8541e3f297b9fff6dfa285e0bded0c6888a67dc4b4c4` | `work/audit/luna-xiaomi17-g17e768be-20261111-1533/` |
| `92d26a486b9a2696b96c6db14b7fda3b2626b92a` | [42964371049](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/runs/42964371049) | `7d5c72c0d2eba66b78137f64dad60a2d6f1d8d51a2239073148c1b88429c070a` | `work/audit/luna-xiaomi17-g92d26a48-20261111-1313/` |
| `7b083693b7957f8036f94d804ca3ddd418c8f2f6` | [42498495826](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/runs/42498495826) | `941c8d42ee9b3660e40bc2375663aca0aa05ebb7606752c4aa41565f859a990e` | `work/audit/luna-xiaomi17-g7b083693-20261109-0010/` |

新记录按[真机验证规则](PROJECT_RULES.md#6-真机验证)补充，不覆盖既有产物的结论。
