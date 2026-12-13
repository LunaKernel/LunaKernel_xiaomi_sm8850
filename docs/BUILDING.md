# CI 构建 Luna Kernel

## GitHub Actions

- **本地检查**：在仓库根目录运行 `bash tools/ci/check.sh`，检查差异、脚本语法、单元测试、输入 pin 与工作流。推送到 `main` 或向 `main` 提 PR 时，[轻量检查](../.github/workflows/check.yml)自动运行，不编译内核。
- **完整构建**：在 Actions 选择 [Build Luna Kernel](../.github/workflows/build.yml) → **Run workflow** → `main`。`build` 在 Linux runner 上从干净提交构建、校验并上传产物，不在主仓打 tag 或创建 GitHub Release。任务摘要列出提交、构建身份、各阶段耗时、缓存命中及参考差异。
- **仅验证**：离线复核候选时可勾选 `verify_only`，只跳过 `notify`，不改变构建、校验和归档。此类运行不算 Telegram 交付；正式交付保持默认不勾选。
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
- 增量输出在 `work/cache/kernel/`，ccache 在 `work/cache/ccache/`。源码、工具链等依赖按组件校验和保存。后续打包工具下载失败，不影响已验组件在重跑中复用；未完成校验的组件不保存。精确命中仅跳过再次保存所需的扫描，不跳过输入校验：例如工具链仍须核对原始来源凭据及安装树。ccache 在 init 成功后、进入编译前才恢复。排查慢构建时对照各阶段耗时与 ccache 统计，不只看是否恢复缓存。
- Image 内嵌配置与版本检查、目标 OTA 符号/CRC/提供者与同名冲突检查均为硬门禁。STG 只作参考：提取最多 300 秒，CI 另为强制终止留 5 秒、为归档和打包留 180 秒。不足以启动或提取超时记 `WARN`，不据残缺输出判断差异。

**Rust Binder AutoFDO 已纳入基线。** [固定参数](../.env) `RUST_BINDER_REMAP=1`，校验[九项映射](../patches/rust-binder-autofdo.map)摘要，仅向 `rust_binder_main.o` 的 rustc 传参。[命令审计](../tools/audit_compile_commands.py)核对生产与消费阶段、当次 remarks、bitcode 和原始 Profile，生成 `binder-autofdo.current.tsv`。缺项、重复应用或参数外溢即失败，不静默降级。

**Binder 线程复用。** `RUST_BINDER_THREAD_COLD=1` 在上述 rustc 阶段仅将 `Thread::new` 的完整符号标为 `cold`，不改映射，不给合并后的 bitcode 重加参数。最终审计用 `llvm-objdump -tdr` 核对冷段中的局部符号和 `Process::get_current_thread` 的一次直接调用，按节内偏移区分同段的其他函数。回退只需设为 `0`。

**MLGO 寄存器分配。** 在 `5fb453e3` 的 `mm/slub.o`、`fs/dcache.o`（`SM8850_SLUB_DCACHE_MLGO=1`）及 `kernel/sched/fair.o`（`SM8850_FAIR_MLGO=1`）上，`SM8850_PAGE_ALLOC_MLGO=1` 仅追加 `mm/page_alloc.o`，必须同时分离下述 PCP 回吐。`SM8850_F2FS_NAMEI_MLGO=0` 仅保留实验入口，显式开启时只追加 `fs/f2fs/namei.o`，不含通用 `fs/namei.o`。预编译和最终审计都要求每个启用对象恰好一次 release advisor。

**arm64 系统调用分发。** `SM8850_SYSCALL_IR_PROFILE=1` 仅对 `arch/arm64/kernel/syscall.o` 在 IR 阶段重匹配原始样本（`-salvage-stale-profile=true`）。LLVM 22 在寄存器分配、块布局、冷热拆分前会重载机器级样本；前两处分别用 `-disable-ra-fsprofile-loader=true`、`-disable-layout-fsprofile-loader=true`，最后一处用 `-fno-split-machine-functions` 取消该对象的拆分。保留原始 `kernel.afdo`、Profi、ExtTSP 和 Kbuild 安全选项，不给它加 MLGO。

复核时用 `llvm-profdata show --sample --function=do_el0_svc "$AUTOFDO_PROFILE"` 对照内联调用链。用同一 Kbuild 命令另加 `-fbasic-block-address-map -mllvm -pgo-analysis-map=all` 生成诊断对象，确认 `llvm-objdump -dr` 的指令和重定位与普通对象一致，再以 `llvm-readobj --bb-addr-map` 对照各范围的块频率、调用点和跳转。不要把两版各自推断的热度当成相同工作量。成品用下方比较器加 `--symbols do_el0_svc do_el0_svc_compat invoke_syscall`，基线另核 `do_el0_svc.cold` 里的调用，不能把块移入主段算成新增调用。

**慢路径独立编译。** `SM8850_NOINLINE` 只接受[构建脚本](../patches/build.sh)列出的函数名，以单空格分隔。每项仅给指定对象添加 `-mllvm -force-attribute=函数名:noinline`，不修改上游源码。LLVM 对未命中的名字可静默忽略，因此预编译和最终审计还检查调用者的 `R_AARCH64_CALL26`，不能只看参数或同名符号。复验时对照 `-Rpass=sample-profile-inline -Rpass-missed=inline`、成品调用点及栈操作。

| 对象 | 必须保留的直接调用 | 核算边界 |
|---|---|---|
| `kernel/rcu/tree.o` | `__rcu_read_unlock` → `rcu_read_unlock_special` | 区分嵌套、最外层及延后上报，特殊退出计入两层栈帧。 |
| `mm/page_alloc.o` | `free_unref_folios` → `free_pcppages_bulk` | 区分本来就独立的回吐与原内联副本。按实际块数、合并层数和空列表数计算，单列持锁区间；不拆补库。 |

**目录项引用释放。** `SM8850_DPUT_COMPACT=1` 只在 `fs/dcache.o` 的 release advisor 后加 `dput:minsize`、`-mno-global-merge` 和 `__preempt_count_dec_and_test:alwaysinline`。后两项避免合并每 CPU 计数器地址影响其他函数、避免把抢占检查拆入冷段。预编译和最终审计检查 `dput` 的 48 B 帧及 `lockref_put_return`、`lockref_mark_dead` 调用。复核时与仅开原 advisor 对照，特别检查 `shrink_dentry_list`、`d_lru_add` 和 `dentry_lru_isolate`，不能只查 `dput`。

**恢复任务迁移。** `SM8850_MIGRATE_COMPACT=1` 只给 `kernel/sched/core.o` 加 `migrate_enable:optsize`，不对整个调度核心做尺寸优化。两阶段都核对 64 B 帧以及到 `__set_cpus_allowed_ptr`、`preempt_schedule` 的直接调用。复核时计入亲和性恢复包装器，比较其他亲和性设置入口和 vendor hook；不把整个被调函数标为 `noinline`。

**锁的 LSE 布局。** `SM8850_LSE_LAYOUT='mutex rwsem lockref spinlock'` 按对象名独立启停，跳过寄存器分配和块布局前的机器样本重载，不重匹配 IR，不加 MLGO。单项回退移除对象名，全部关闭写 `0`。

- `kernel/locking/` 下的 `mutex.o`、`rwsem.o` 保留冷热拆分。拆分前仍会重载，最终块权重不能倒推布局时的权重。检查 `mutex_lock`、`mutex_unlock`、`down_read_trylock`、`down_write`、`up_read`、`up_write`。
- `lib/lockref.o` 另加 `-fno-split-machine-functions`，否则成功取引用仍会绕到冷段。检查 `lockref_get`、`lockref_get_not_dead`、`lockref_get_not_zero`、`lockref_put_return`，保持 relaxed 比较交换。
- `kernel/locking/spinlock.o` 保留冷热拆分，不含 `qspinlock.o`。检查 `_raw_spin_trylock`、`_raw_spin_lock`、`_raw_spin_lock_irqsave` 和 `_raw_read_lock_irqsave`、`_raw_read_unlock_irqrestore`，另对照普通中断屏蔽与优先级屏蔽两种路径。

两阶段均检查实际参数、上述入口的 LSE 顺序及跳转目标中的 LL/SC 指令。复核成品时，按 `__alt_instructions` 中指向 `alt_cb_patch_nops` 的 LSE 记录把对应的 `b` 视作 `nop`，并保留未替换对照；另查 vendor 静态键、竞争慢路径和引用重试上界。

**回退。** 页分配先将 `SM8850_PAGE_ALLOC_MLGO=0`，再移除清单中的 `free_pcppages_bulk`；其他独立慢路径直接移除函数名，空清单写 `0`。关闭页分配扩展、`SM8850_NOINLINE`、`SM8850_SYSCALL_IR_PROFILE`、`RUST_BINDER_THREAD_COLD`、`SM8850_DPUT_COMPACT`、`SM8850_MIGRATE_COMPACT` 和 `SM8850_LSE_LAYOUT` 即回到三对象基线。要只留 Binder 映射，再逆序关闭 MLGO。

**C 对象离线复验。** 用 [预筛工具](../tools/mi17_mlgo.py)读本次命令审计，不执行 ZIP 中的命令。由同一干净输入树准备真实 Kbuild 对象，在同一输出树、工作目录和环境重放本地已核对的 Clang 阶段。两侧分开命名输出和依赖文件，确认只相差目标参数（例如 MLGO 仅多一次 `-mllvm -regalloc-enable-advisor=release`；已有属性、advisor、布局或样本重载调整均标 `mixed`，不作空白对照）；另对两侧都加 `-fsave-optimization-record '-foptimization-record-passes=regalloc|prologepilog|sample-profile-impl'`。逐对核实工具链和源码身份、配置、Profile、全部命令、依赖路径与内容（含生成头），确认有无记录时各自对象摘要一致。失配即停，不进入正式构建。

```bash
python3 tools/mi17_mlgo.py "$AUDIT_ZIP"
python3 tools/mi17_mlgo.py --remarks "$BASE_YAML" "$NEW_YAML"
```

第二条只读同一单元的两份 LLVM 22 记录，**不会代验输入**。`positive_records` 只计同名正权重 AppliedSamples 条数；没有函数级分配记录时留空，已有记录中未报告的计数项才记零。循环记录不重复相加，`Total*Cost` 不是周期。核实热块时另用 `-mllvm -filter-print-funcs=函数名`，分别用 `-mllvm` 传 `-print-machine-bfi`、`-print-bfi-func-name=函数名`、`-print-before=greedy` 和 `-print-after=virtregrewriter`，复核对象不变再查新增栈槽和依赖。

**离线核对最终布局。** 两份交付件各按 `前缀-delivery.zip` 和同目录的 `前缀-audit.zip` 命名，先独立确认来源。[比较器](../tools/mi17_layout.py)核对交付清单、AK3、Image 和配套审计摘要，解析本项目 4 KiB arm64 Image 的 kallsyms。默认检查 Binder 九项及事务链，另可用 `--symbols` 指定完整名称。

```bash
python3 tools/mi17_layout.py "$BASE_DELIVERY" "$NEW_DELIVERY" --llvm-objdump "$LLVM_OBJDUMP" --calls
```

`span_B` 是到下一地址的跨度，不是 ELF 函数长度；单列末字（可能为下一入口 KCFI 或有效指令），其余仍可含填充。`SP` / `X29` 是相应基址的静态访存数，不是 spill 数。同长才按槽位区分同目标 B/BL 位移、疑似 ADR(P) 地址变化和其他差异。调用点在 stderr，`?` 不推测目标。实际命中和耗时须另测。

## 小米 17 运行时对照

**生产机按需验证，不逐项跑全套。** `BASE` 为上次通过的组合，`NEW` 为本批组合；优先[离线重放](../tools/mi17_bench.py)。每个数组只含同模式、同次采集的整组 JSON，不跨启动拼组，不挑样。沿用同一程序与控制器；原始记录含失败项留在 `evidence/device/`，不提交。

```bash
python3 tools/mi17_bench.py --summarize "${NEW[@]}"
# 普通模式，或同版 window / condition 各自的两次不同启动
python3 tools/mi17_bench.py --compare "${BASE[@]}" --new "${NEW[@]}"
# 异版 window：只描述实测差异，同槽、不同 release、notes 与启动；温差按组检查
python3 tools/mi17_bench.py --window-contrast --compare "${BASE[@]}" --new "${NEW[@]}"
# 归档重放：指定模式，核对组内程序与控制器摘要，不执行归档脚本
python3 tools/mi17_bench.py --mode fixed --compare "$BASE_ZIP" --new "$NEW_ZIP"
```

**同启动复采只看漂移。** 两组 `window` 或两组 `condition` 分别用 `--summarize` 校验，核对启动身份、探针和控制器摘要，列出开机时长与温区。不要把同启动两组当作跨启动复现；温差超限时只并列描述，不更新基线。按[指标取舍](PERFORMANCE.md#指标取舍)区分主判据、保护项和诊断项。

累计成本中的 `slow` 按各组自己的批次单位成本中位数 × 1.25 统计。可比路径另列 `slow_vs_base`：用同一核、测试和指标的基线阈值统计新组超限批次，识别整组变慢但组内离群减少的情况。两者都不剔除批次，不替代累计成本或请求尾延迟。

**[离线敏感性复核](../tools/mi17_sensitivity.py)。** `window`、`paths`、`peer`、`rename` 每组五份原始 JSON，按[基线索引](PERFORMANCE.md#滚动基线)选组。先输出常规对照。追加的 `raw`、`limited`、`omit` 是**成本变化，正值为变慢**。`peer` 先看同簇和跨簇各自的变化，再看综合值。

```bash
python3 tools/mi17_sensitivity.py --base "${BASE[@]}" --sample "${NEW[@]}"
# 历史样本换算：三个数组同协议，BASE 与 OLD 为同版新旧环境，HIST 来自旧环境
python3 tools/mi17_sensitivity.py --base "${BASE[@]}" --sample "${HIST[@]}" --old-base "${OLD[@]}"
```

- 各组按核和测试分格。单位成本偏离中位数超过 `max(5% × 中位数, 4.5 × 1.4826 × MAD)` 的批次双侧标记。每格 50 或 55 批，CPU、wall 合计只标中同一个批次时，副表仅将越界值限至边界，原操作数不变；命中多个则整格不动。阈值是保守的诊断规则，不是概率检验。`trace`、请求尾延迟、双端 CPU 和原始记录均不修剪。
- `omit` 穷举两侧各去一个完整进程的 25 种原值差异，按实际操作数重算每格再等权；不是跨启动置信区间。历史换算只为便于阅读，逐指标 `estimated = HIST × BASE / OLD`，相对差仍是 `HIST / OLD − 1`；不消除未知干扰。仅对有对应锚点、且确认属于旧环境的样本使用，不外推 100 ms 到 300 ms。

**确需采集时只选相关模式。** 每组须事先获准。核对 `pudding`、SM8850、OTA08、4 KiB、Enforcing 和目标 Image 的完整 `RELEASE`，不要用设备现读值充当预期值。由机主确认无第三方调度干预、启动完成、亮屏、供电与前台稳定，采集中勿操作。记录开机时长，不设固定等待时间。

| 模式 | Zig 宏 / 输出名（位于 `work/tools/`） | 用途与影响 |
|---|---|---|
| [window](../tools/mi17_window.h) | `MI17_WINDOW` / `luna-mi17-window-v2` | 独立测 Binder；五进程，预热后十轮，每核、每载荷的 `timed` 单项 300 ms，按实际次数和时间计算。固定次数、逐笔计时和 `gettid` 不变。历史 v1（100 ms）只按原协议重放，不与 v2 混比。 |
| [condition](../tools/mi17_condition.h) | `MI17_CONDITION` / `luna-mi17-condition-v1` | 同版前序校准，五进程。匿名依赖环共 68 MiB；只读负查找、空 Binder PING、两种 `gettid`。不清缓存，不创建测试文件，不测 Futex，不代替原模式。 |
| [paths](../tools/mi17_paths.h) | `MI17_PATHS` / `luna-mi17-paths-v1` | 只读查找：每批 128 个新名字首次/重复 ENOENT，热命中作对照；VMA 拆合按一对 `mprotect`、销毁按整片 `munmap` 计。不清缓存，不能推定内核命中次数或异步回收成本。 |
| [rename](../tools/mi17_rename.h) | `MI17_RENAME` / `luna-mi17-rename-v1` | **独立授权的写入模式**，不随 `paths` 执行。要求 F2FS，每进程在 `/data/local/tmp` 新建随机私有目录和两个空文件。分测同目录移至空名、交换、目标已存在拒绝；每批 31 次 `renameat2`，两核各预热一轮再测 11 轮。 |
| [fixed / dynamic](../tools/mi17_bench.c) | 无 / `luna-mi17-bench-v2` | 定频综合负载或自然调频子集。定频含[内存与文件](../tools/mi17_memory.h)测试，对自身页换出、匿名 F2FS 临时写入每进程 3296 KiB，非持续压力或闪存吞吐。 |
| [diag](../tools/mi17_diag.h) | `MI17_DIAGNOSTICS` / `luna-mi17-diag-v1` | 前序负载、普通与强对象事务；匿名 F2FS 每进程写入 1856 KiB。配对差为左减右，正值较慢；`ref_acks=0` 不证明覆盖确认路径。 |
| [peer](../tools/mi17_peer.h) | `MI17_PEER` / `luna-mi17-peer-v1` | 分列同簇、跨簇 futex 往返 wall 和尾延迟。逐进程核对 `Σ(调用端 CPU + 对端 CPU) / Σwall`，只作诊断，不代表 Binder 服务端。 |
| [ui](../tools/mi17_ui.py) | 无需编译 | 另获强停设置、回桌面和滑动授权，恢复原策略后运行；解锁、竖屏、无通话或浮窗。只比较明确 HOT 的热启，帧完成时间不等于上屏时间。 |

```bash
# Zig 0.14.1，按表选择一个模式；示例为 window
mkdir -p work/tools
zig cc -target aarch64-linux-musl -O2 -static -s -Wall -Wextra -Werror -pthread \
  -DMI17_WINDOW tools/mi17_bench.c -o work/tools/luna-mi17-window-v2
# NOTES 为事先核实的目标 Image 内核注记 SHA-256；window、condition 和 rename 要求此参数
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode window --notes-sha256 "$NOTES"
```

- **预检。** `window`、`condition` 和 `rename` 共用[启动校验](../tools/mi17_window.py)，上传前查两段约 2 秒的非 idle 占比，均须 ≤20%，失败停止。CPU PSI 仅记录。五进程不是五次启动。`window` 和 `condition` 同版跨启动复测才加 `--repeat-of "${FIRST[@]}"`，不用于换版或同次启动。
- **重命名边界。** `rename` 使用独立入口，核对内核注记和启动身份。`NOREPLACE` 成功与 `EXCHANGE` 分开报，`EEXIST` 可能在 VFS 即返回，只作负对照。批后核验两个 inode 和空名，正常退出仅清理自建对象；强杀可能残留 `luna-rename-*`，须先核实，不批量删除。不测覆盖、跨目录、持久化或闪存吞吐，不能拿 `paths` 补缺失基线。
- **隔离与恢复。** 微基准以 UID 2000 临时上传 `/data/local/tmp/luna-mi17-bench-v2`，拒绝覆盖，验摘要、`chmod 700`、运行后复核删除。`su` 读环境；除 `dynamic` 外用[控制器](../tools/mi17_control.sh)临时设置 nice −10、policy0/6 为 2496000/2880000 kHz，退出时恢复并回读原上下限。`dynamic` 保留 WALT、nice 0。不改温控、THP、ZRAM 或清缓存。断连或控制器被强杀不能保证恢复，先核实原值，不盲目重试。
- **解释。** 环境、协议、频率或记录校验失败不拼组；温差上限 3 °C，窗口低温例外要求全部快照和控制器峰值 ≤25.5 °C。`all-valid` 含全部有效路径，`matched` 只含匹配路径；仅有意改变 THP 时用 `--thp-experiment`。`slow` / `extra` 解释慢批，不剔除也不重复计费。`fixed` 的进程重采样与留出只说明组内敏感性。取舍见[性能判据](PERFORMANCE.md)。

### 前序负载校准（condition-v1）

先留原协议对照，校准另采。每进程预热一轮、正式六轮，每核每目标分别执行以下六种组合。每种组合在每个位置各一次，同一目标块内不同组合的 30 种有向相邻关系各一次；跨块边界不作此保证。每次均重新施加前序，不在两项测试间共用一次覆盖。

1. **制造两种历史。** 依赖读取 524288 步，每个槽 64 B。4 MiB 环走八圈，首圈与后七圈分报；32 MiB 环只走一圈。首圈不保证冷，等步数不等时。
2. **干预。** `none` 不再处理（已有指定历史，并非原协议）；`compute` 纯算术至少 64/47 ms（CPU4/7）；`sweep` 遍历另一个 32 MiB 环一圈。先核对实际时长，算术只近似匹配，不宣称完全隔离用时或调频。
3. **紧接着测。** 预先触页、生成名字、查频，记录处理结束至批起表的间隔。测 128 个新名字首查与同名复查，或 128 次空 PING（首笔及后 127 笔另列 wall）。计时开销保留；缺页和切换覆盖整次试验。`sample_ms` 仅是进程前后快照，不外推到短批。另以相同算术预热交错测 `gettid` 包装器和直接 `svc`，只记用户计时函数的 SP 模 64。
4. **[重放](../tools/mi17_condition.py)。** 只接收同次采集的五进程，温差含控制器峰值，跨启动限同内核版本、同注记和同槽。先报每格原始成本与进程间标准差，再按同进程、核、轮计算两种历史的 CPU 成本差（32 减 4 MiB）。`CPU shift` 是干预本身的成本偏移；`change vs` 是平均绝对差的变化，负值表示差距缩小；`omit` 为分别留一进程或同序整轮的范围。间隔超过 5 µs 只计数，不能据此挑样。

## 小米 17 DDR 绑定验收

`OS4.0.8.0.XPCCNXM` 的 vendor 加载脚本并行启动独立的 `modprobe`，列表顺序不保证 DDR Fast Path 的注册顺序。项目只对 GNU Build ID 为 `aa3e6ac2347fa7b8796d5f2426f87f16b396ef90` 的 `sched_entity_freq` 首次初始化等待一次；不在驱动回调、模块锁或 COMING 通知链中等待。按真实绑定唤醒，预算一秒，超时仍用原厂初始化，不能保证迟到、失败或重载时的顺序。

验收时核对当次早期内核日志中的 `mi17: DDR MEMLAT bound before sched_entity_freq` 和等待时间；`timeout`、`skipping wait` 或缺少标记均不能算命中。原厂调度模块的 DDR 注册单独返回 `-22` 可以是正常结果，但模块本身、调度接口及其他预期模块须正常加载。确认 `soc:qcom,memlat:ddr` 绑定 `qcom-memlat`，DDR/LLCC/DDRQOS 三组的 4/3/4 个监视器在开机后和稳定后都可读；`memlat` 为 live 或顶层频率可读都不充分。另核对启动耗时、32 MiB 依赖访存和固定算术对照，不把驱动读数当作硬件驻留。

## 交付与身份

从该次 Actions 运行下载 `luna-delivery-<run_id>-<attempt>`：内含**只替换 Image 的 AK3 ZIP、配套官方 Manager APK 和 `delivery.json`**。清单记录提交、构建身份、两个附件的摘要，以及原始 Image 和审计 ZIP 的 SHA-256（`image_sha256`、`audit_sha256`）。从 AK3 ZIP 提取 Image 后，可用该值核对待验收的内核。审计 ZIP 单独下载，两类产物均保留 30 天。runner 对应目录为 `kernel_out/<build_id>/` 和 `work/audit/<build_id>/`。

固定 OTA 的目标闭包不兼容会阻断打包。参考 `DRIFT` 或审计 `WARN` 记录在任务摘要和审计包的 `summary.tsv`，不要求改 pin 或重跑；宿主加速取证只记日志。Manager 缓存缺失、上游临时工件已不可用时，可在手动派发的 `manager_delivery_artifact_id` 填**本仓未过期的历史 `luna-delivery-…` 工件 ID**（不是 run ID）。只有缓存未命中才下载这个确切工件，只取 APK，按当前固定摘要、签名、接口重新验证；不采信历史包自述身份，不查找 latest。若没有可用副本，仍须重新审查来源，不以本地编译件替代。构建通过仍为 `awaiting-device`；实机状态见[验证记录](VALIDATION.md)，完整边界见[项目约束](PROJECT_RULES.md)。
