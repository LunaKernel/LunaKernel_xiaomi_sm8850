# 验收记录

仅用户确认同一提交、Image SHA-256 与 OTA 后才标记 `accepted`。新交付默认 `awaiting-device`，以交付清单定位；CI、静态核验和[性能采纳](PERFORMANCE.md)不替代功能验收。

## 已验收基准

| 项目提交 | 验收设备与系统 | Image SHA-256 | 状态 |
|---|---|---|---|
| `1d3c30f1945ad2c70bbf084886339649b3017123` | 小米 17 `pudding` · `OS4.0.6.0.XPCCNXM` | `2bdae1def07346f10da42449130fa00f26a660eabf2415198a9c671464b9f124` | `accepted`（2026-11-08） |

不向其他 OTA 或 Image 沿用。历史交付与审计路径查 `git log -p -- docs/VALIDATION.md`。

新记录按[真机验证规则](PROJECT_RULES.md#6-真机验证)补充，不覆盖既有产物的结论。
