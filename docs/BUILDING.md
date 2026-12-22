# Luna Kernel 构建与验证指南

已有构建产物时，直接查看[下载与校验](#交付与身份)。设备专项检查见 [DDR 绑定](#小米-17-ddr-绑定验收)、[USB OTG](#usb-otg-主机验收)和[运行时对照](#小米-17-运行时对照)。

## GitHub Actions

- **本地检查**：在仓库根目录运行 `bash tools/ci/check.sh`，检查差异、脚本语法、单元测试、输入 pin 与工作流。推送到 `main`、`experimental/*` 或向 `main` 提 PR 时，[轻量检查](../.github/workflows/check.yml)自动运行，不编译内核。
- **完整构建**：在 Actions 选择 [Build Luna Kernel](https://github.com/LunaKernel/LunaKernel_xiaomi_sm8850/actions/workflows/build.yml) → **Run workflow** → `main`。[构建任务](../.github/workflows/build.yml)在 Linux runner 上从干净提交构建、校验并上传产物，不在主仓打 tag 或创建 GitHub Release。任务摘要列出提交、构建身份、各阶段耗时、缓存命中及参考差异。
- **实验性构建**：从 `main` 创建 `experimental/<短名>`（如 `experimental/page-cache-v2`），推送后在 **Run workflow** 选择该分支，不需要改工作流。短名只用小写英文字母和数字，词间可用单个连字符，不可嵌套。构建与通知按[原始分支名](../tools/ci/build_ref.py)共同判定，拒绝标签和其他分支。实验构建沿用主线全部校验；发送时两份附件首行均加粗标明 **实验性构建**。合并后从 `main` 重新构建才是正式交付。
- **仅验证**：离线复核候选时可勾选 `verify_only`，只跳过 `notify`，不改变构建、校验和归档。此类运行不算 Telegram 交付；正式交付保持默认不勾选。
- **通知**：`notify` 用仓库 secrets `TG_BOT_TOKEN`、`CHAT_ID` 将同次构建的 AK3 ZIP 和官方 Manager APK 发到 Telegram。50 MB 是单个 Telegram 附件的发送上限，不限制 Actions 归档。若只在通知阶段失败，可直接下载同次交付件；若是临时网络错误，先核对是否已部分送达，再在产物有效期内单独重跑通知，无需重新编译。

## 输入与流程

固定来源、版本、URL 和摘要见 [`.env`](../.env)。[CI 调度脚本](../tools/ci/run_build.sh)按以下顺序执行：

| 阶段 | 输入与输出 |
| --- | --- |
| `metadata` | 在准备宿主机、恢复大缓存前，固定构建身份，核对两份仓内 OTA 清单、四分区摘要绑定和必要符号数量；不下载镜像。 |
| [init](../patches/init.sh) | 校验或下载源码、回移包、工具链、AK3 模板、固定 OTA 的 `system_dlkm.img` 和官方 Manager APK。`INIT_FETCH_JOBS` 只控制准备依赖的并发。 |
| [patch](../patches/patch.sh) → [patch_external](../patches/patch_external.sh) | 在固定 common 上应用项目适配和官方回移，再接入外部组件，执行[源码校验](../patches/source_checks.sh)。 |
| [build](../patches/build.sh) | 独立复核补丁、组件和最终差异，生成配置、编译 4 KiB Image，核对目标模块、关键配置和交付件，归档审计并打包。 |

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

**MLGO 寄存器分配。** `SM8850_SLUB_DCACHE_MLGO=1` 用于 `mm/slub.o` 和 `fs/dcache.o`，`SM8850_FAIR_MLGO=1` 用于 `kernel/sched/fair.o`。`SM8850_PAGE_ALLOC_MLGO=1` 仅追加 `mm/page_alloc.o`，必须同时分离下述 PCP 回吐。`SM8850_F2FS_NAMEI_MLGO=0` 仅保留实验入口，显式开启时只追加 `fs/f2fs/namei.o`，不含通用 `fs/namei.o`。预编译和最终审计都要求每个启用对象恰好一次 release advisor。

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

**回退。** 先将 `SM8850_PAGE_ALLOC_MLGO=0`，再从 `SM8850_NOINLINE` 移除 `free_pcppages_bulk`，空清单写 `0`。关闭 fair MLGO 前须先关闭 F2FS namei MLGO、独立慢路径、syscall、dput、migrate 和 LSE 布局扩展；最后才可关闭 SLUB/dcache MLGO。回退编译开关只改变本版参数，不能复原旧版源码、Image 或性能基线。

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

**离线重放。** 使用[性能工具](../tools/mi17_bench.py)比较两组样本。`BASE` 和 `NEW` 分别为对照与候选的整组 JSON，使用相同协议、程序、控制器和工作量口径。每组限一次采集、一次启动；原始记录含失败项留在 `evidence/device/`。缺少[可比基线](PERFORMANCE.md#滚动基线)时只汇总本组。

```bash
python3 tools/mi17_bench.py --summarize "${NEW[@]}"
# 普通模式，或同版 window / condition 各自的两次不同启动
python3 tools/mi17_bench.py --compare "${BASE[@]}" --new "${NEW[@]}"
# 异版 window：只描述实测差异，同槽、不同 release、notes 与启动；温差按组检查
python3 tools/mi17_bench.py --window-contrast --compare "${BASE[@]}" --new "${NEW[@]}"
# 归档重放：指定模式，核对组内程序与控制器摘要，不执行归档脚本
python3 tools/mi17_bench.py --mode fixed --compare "$BASE_ZIP" --new "$NEW_ZIP"
```

**身份与复采。** 同次启动的多组 `window` 或 `condition` 分别用 `--summarize`，只看漂移。新采的 `paths`、`peer` 记录槽位、内核注记和启动摘要、采集起点，不增加窗口预检。旧组有身份就逐条核对，完全缺失只作描述；不以相同 release 认定同一 Image。

**[离线敏感性复核](../tools/mi17_sensitivity.py)。** `window`、`paths`、`peer`、`rename` 每组五份 JSON。常规对照之后的 `raw`、`limited`、`omit` 表示**成本变化，正值为变慢**。

```bash
python3 tools/mi17_sensitivity.py --base "${BASE[@]}" --sample "${NEW[@]}"
# 历史换算：BASE 和 OLD 须核实版本、槽位和内核注记一致，HIST 来自旧环境
python3 tools/mi17_sensitivity.py --base "${BASE[@]}" --sample "${HIST[@]}" --old-base "${OLD[@]}"
```

`limited` 仅在同核、同测试中限幅单个孤立批次；`omit` 每侧各留出一个完整进程重算，不是跨启动置信区间。历史换算 `estimated = HIST × BASE / OLD` 只换量纲，不消除环境干扰。不删慢批、不修剪尾延迟，按[指标取舍](PERFORMANCE.md#指标取舍)判断。

**实机采集条件。** 仅在有测试权限的设备上采集，运行前确认所选模式的操作范围。核对 `pudding`、SM8850、`OS4.0.8.0.XPCCNXM`、4 KiB、Enforcing 和目标 Image 的完整 `RELEASE`。预期版本取自构建记录，不使用设备现读值。启动完成后确认无第三方调度干预，保持亮屏、供电和前台状态稳定，采集中勿操作设备。记录开机时长。

| 模式 | Zig 宏 / 输出名（位于 `work/tools/`） | 用途与影响 |
|---|---|---|
| [window](../tools/mi17_window.h) | `MI17_WINDOW` / `luna-mi17-window-v2` | 独立测 Binder；五进程，预热后十轮，每核、每载荷的 `timed` 单项 300 ms，按实际次数和时间计算。固定次数、逐笔计时和 `gettid` 不变。历史 v1（100 ms）只按原协议重放，不与 v2 混比。 |
| [condition](../tools/mi17_condition.h) | `MI17_CONDITION` / `luna-mi17-condition-v1` | 同版前序校准，五进程。匿名依赖环共 68 MiB；只读负查找、空 Binder PING、两种 `gettid`。不清缓存，不创建测试文件，不测 Futex，不代替原模式。 |
| [paths](../tools/mi17_paths.h) | `MI17_PATHS` / `luna-mi17-paths-v1` | 只读查找：每批 128 个新名字首次/重复 ENOENT，热命中作对照；VMA 拆合按一对 `mprotect`、销毁按整片 `munmap` 计。不清缓存，不能推定内核命中次数或异步回收成本。 |
| [rename](../tools/mi17_rename.h) | `MI17_RENAME` / `luna-mi17-rename-v1` | **独立授权的写入模式**，不随 `paths` 执行。要求 F2FS，每进程在 `/data/local/tmp` 新建随机私有目录和两个空文件。分测同目录移至空名、交换、目标已存在拒绝；每批 31 次 `renameat2`，两核各预热一轮再测 11 轮。 |
| [fixed / dynamic](../tools/mi17_bench.c) | 无 / `luna-mi17-bench-v2` | 定频综合负载或自然调频子集。定频含[内存与文件](../tools/mi17_memory.h)测试，对自身页换出、匿名 F2FS 临时写入每进程 3296 KiB，非持续压力或闪存吞吐。 |
| [diag](../tools/mi17_diag.h) | `MI17_DIAGNOSTICS` / `luna-mi17-diag-v1` | 前序负载、普通与强对象事务；匿名 F2FS 每进程写入 1856 KiB。配对差为左减右，正值较慢；`ref_acks=0` 不证明覆盖确认路径。 |
| [peer](../tools/mi17_peer.h) | `MI17_PEER` / `luna-mi17-peer-v1` | 分列同簇、跨簇 futex 往返 wall 和尾延迟。逐进程核对 `Σ(调用端 CPU + 对端 CPU) / Σwall`，只作诊断，不代表 Binder 服务端。 |
| [ui](../tools/mi17_ui.py) | 无需编译 | 会强停“设置”、返回桌面并模拟滑动，须单独授权。恢复原调度策略后运行，保持解锁、竖屏、无通话或浮窗。只比较明确 HOT 的热启，帧完成时间不等于上屏时间。 |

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

校准另采，保留原协议对照。4 MiB 环走八圈、32 MiB 环走一圈，步数相同但耗时未必相同。各自再分为不处理（`none`）、纯算术（`compute`）和遍历独立工作集（`sweep`），随后测负查找或空 Binder PING。`none` 也有指定历史，不能替代原协议。`sample_ms` 是进程前后读数，不证明短批内的硬件状态。

[重放](../tools/mi17_condition.py)只用同次采集的五进程。按进程、核、轮配对计算 32 与 4 MiB 历史后的 CPU 成本差。`CPU shift` 是**后续测试**相对 `none` 的成本偏移，不是预处理本身的耗时；`|gap| change` 为平均绝对差的变化，负值只表示差距缩小。`omit` 分别留出一进程或同序整轮，不据此挑样。

## 小米 17 DDR 绑定验收

`OS4.0.8.0.XPCCNXM` 的 vendor 加载脚本并行启动独立的 `modprobe`，列表顺序不保证 DDR Fast Path 的注册顺序。项目只对 GNU Build ID 为 `aa3e6ac2347fa7b8796d5f2426f87f16b396ef90` 的 `sched_entity_freq` 首次初始化等待一次；不在驱动回调、模块锁或 COMING 通知链中等待。按真实绑定唤醒，预算一秒，超时仍用原厂初始化，不能保证迟到、失败或重载时的顺序。

1. 核对当次早期日志中的 `mi17: DDR MEMLAT bound before sched_entity_freq` 和等待时间。环形缓冲区若已覆盖早期日志，先按启动时间线核对归档；缺少标记只能记为未证实。`timeout`、`skipping wait` 均不是绑定成功。
2. 确认 `soc:qcom,memlat:ddr` 绑定 `qcom-memlat`，DDR、LLCC、DDRQOS 三组的 4、3、4 个监视器在开机后和稳定后均可读。`memlat` 为 live、顶层频率或 `sample_ms` 可读都不充分。调度模块的 DDR voter 返回 `-22` 不能单独判成败，须同时核对绑定、模块初始化与调度接口。
3. 等待时间不等于整机启动延迟。另核对启动耗时；性能专项再对照依赖访存与固定算术。不把驱动读数当作硬件驻留。

## USB OTG 主机验收

[内置适配](../patches/sm8850-usb-host.patch)在默认平台设备创建前检查唯一启用的 `qcom,dwc-usb3-msm` 及其唯一启用的 `snps,dwc3` 子节点。以子节点的 `dr_mode=otg`、`maximum-speed=super-speed-plus` 和 `usb-phy` 的第二个引用为准，不改父节点的 `maximum_speed`。要求 QMP SS PHY 路径可用、有眼图调校标志及两种角色的非空寄存器/值对。缺少布尔 `host-force-gen1`、存在 `qcom,force-gen1`、控制器声明 `ssusb_redriver` 或树中有启用的已知 5 Gbps redriver 时跳过。

1. 禁用外置 USB 解锁模块后启动。核对早期 `dwc3-msm: …: removed host-force-gen1` 和 `/sys/firmware/devicetree/base` 中对应的运行时节点。日志只证明移除了属性，原始 FDT 不变；属性原本不存在也会跳过，不能仅凭属性缺失判定命中。移除失败仅告警，原厂驱动继续初始化。
2. 核对原厂模块加载与主机切换；用已知支持 Gen2 的线材和外设，读取**实际外设**的 `/sys/bus/usb/devices/<端口>/speed`（不是根集线器）。`10000` 才证明该次协商为 10 Gbps；移除属性不主动清除既有寄存器位。
3. 复测热插拔、休眠恢复及持续传输，检查重置、断连和数据完整性；确认 5 Gbps、USB 2.0 外设与手机作为 USB 设备时的行为正常。异常时切回上一版 Image 对照。

## 交付与身份

1. 在对应 Actions 运行的 **Artifacts** 中下载 `luna-delivery-<run_id>-<attempt>` 并解压，得到 AnyKernel3 ZIP、配套官方 Manager APK 和 `delivery.json`。审计 ZIP 单独下载。两类产物均保留 30 天。
2. 核对清单中的项目提交和构建身份。计算 AnyKernel3 ZIP 和 APK 的 SHA-256，分别与 `sha256` 中相应文件名的值比对。
3. 核对内核时，从 AnyKernel3 ZIP 提取 `Image`，将其 SHA-256 与 `image_sha256` 比对。`audit_sha256` 对应同次构建的审计 ZIP。

`validation_status` 的值 `awaiting-device` 表示生成清单时的状态。实机结果按 Image 和 OTA 查阅[验证记录](VALIDATION.md)。

### 构建审计与故障排查

runner 将交付件和审计文件分别放在 `kernel_out/<build_id>/` 和 `work/audit/<build_id>/`。固定 OTA 的目标闭包不兼容会阻断打包。参考 `DRIFT` 或审计 `WARN` 记录在任务摘要和审计包的 `summary.tsv`，不要求改 pin 或重跑；宿主加速取证只记日志。

Manager 缓存缺失、上游临时工件已不可用时，可在手动派发的 `manager_delivery_artifact_id` 填**本仓未过期的历史 `luna-delivery-…` 工件 ID**（不是 run ID）。只有缓存未命中才下载这个确切工件，只取 APK，按当前固定摘要、签名、接口重新验证；不采信历史包自述身份，不查找 latest。若没有可用副本，仍须重新审查来源，不以本地编译件替代。
