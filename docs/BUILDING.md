# CI 构建 Luna Kernel

## GitHub Actions

- **本地检查**：在仓库根目录运行 `bash tools/ci/check.sh`，检查差异、脚本语法、单元测试、输入 pin 与工作流。推送到 `main` 或向 `main` 提 PR 时，[轻量检查](../.github/workflows/check.yml)自动运行，不编译内核。
- **完整构建**：在 Actions 选择 [Build Luna Kernel](../.github/workflows/build.yml) → **Run workflow** → `main`。`build` 在 Linux runner 上从干净提交构建、校验并上传产物，不在主仓打 tag 或创建 GitHub Release。任务摘要列出提交、构建身份、各阶段耗时、缓存命中及参考差异。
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

**性能实验与正式构建分开。** 先核对实际编译命令、Profile 生效记录和目标机器码，分别对照 Binder 映射、MLGO、对齐或内联，不能让预筛结果直接改写正式参数。热点收益、慢路径代价和证据等级见[运行时优化](PERFORMANCE.md)。

**Binder 单变量候选。** [固定参数](../.env)中 `RUST_BINDER_REMAP=0` 为基线，不传映射或 remark 参数。经授权的独立实验提交才设为 `1`，以 `RUST_BINDER_REMAP_SHA256` 核对[映射](../patches/rust-binder-autofdo.map)，只给 `rust_binder_main.o` 的 rustc 传参。预检只查当次重编对象；全量[命令审计](../tools/audit_compile_commands.py)另查 Binder 生产与消费阶段、重复应用、参数外溢和 MLGO/对齐混入，结合新建的 `binder-remarks/`、本次 rustc bitcode 和原始 Profile 生成 `binder-autofdo.current.tsv`。九项有一项失效即失败，不自动改名或降级。回退时仅撤销启用提交，复核实际命令无残留。

**C 对象离线复验。** 用 [预筛工具](../tools/mi17_mlgo.py)读本次命令审计，不执行 ZIP 中的命令。由同一干净输入树准备真实 Kbuild 对象，在同一输出树、工作目录和环境重放本地已核对的 Clang 阶段。两侧分开命名输出和依赖文件，实验侧仅追加 `-mllvm -regalloc-enable-advisor=release`；另对两侧都加 `-fsave-optimization-record '-foptimization-record-passes=regalloc|prologepilog|sample-profile-impl'`。逐对核实工具链和源码身份、配置、Profile、全部命令、依赖路径与内容（含生成头），确认有无记录时各自对象摘要一致。失配即停，不进入正式构建。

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

仅在明确获准后操作指定 `pudding`（SM8850、OTA08、4 KiB、Enforcing）。先关闭第三方调度干预，系统报告启动完成后由机主确认负载稳定；屏幕常亮、供电和前台一致、无其他操作。采集与重放都不再要求开机满 5 分钟；仍记录开机时长，不能把开机早晚不同当成状态相同。用 Zig 0.14.1 编译一次，整个对照保留**同一静态程序、控制器和采集协议**。以下 `$RELEASE` 为独立确认过的完整 `uname -r`；不能用现场自动读值代替预期值。每版按相同顺序分别采集，不混入 v1 或旧调度配置。

```bash
mkdir -p work/tools
zig cc -target aarch64-linux-musl -O2 -static -s -Wall -Wextra -Werror -pthread \
  tools/mi17_bench.c -o work/tools/luna-mi17-bench-v2
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode fixed
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode dynamic
# 独立诊断，不能覆盖 v2；两版均按 fixed → dynamic → diag → peer 顺序采集
zig cc -target aarch64-linux-musl -O2 -static -s -Wall -Wextra -Werror -pthread \
  -DMI17_DIAGNOSTICS tools/mi17_bench.c -o work/tools/luna-mi17-diag-v1
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode diag
zig cc -target aarch64-linux-musl -O2 -static -s -Wall -Wextra -Werror -pthread \
  -DMI17_PEER tools/mi17_bench.c -o work/tools/luna-mi17-peer-v1
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode peer
# UI 须另获准强停系统设置、回桌面和滑动
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode ui
# 每个数组只含同一种模式本次整组的原始记录，不能择优删样
python3 tools/mi17_bench.py --summarize "${BASE[@]}"
python3 tools/mi17_bench.py --compare "${BASE[@]}" --new "${NEW[@]}"
python3 tools/mi17_bench.py --compare "$UI_BASE" --new "$UI_NEW"
# 离线：也可各给一个原始证据 ZIP，按模式读完整组；dynamic、diag、peer 同理
python3 tools/mi17_bench.py --mode fixed --compare "$BASE_ZIP" --new "$NEW_ZIP"
```

**离线重放。** ZIP 读取 `evidence/device/mi17-<模式>-*.json`，核对归档内程序和控制器与记录的 SHA-256，不执行归档中的脚本。另行核对归档来源和整包摘要。`all-valid` 是所有有效批次的 `Σ耗时 / Σ操作数`，`runs` 列出各进程均值；wall 和 thread 分开。分布不一致时另列 `matched`，不为混合路径的描述值计算改善率。`slow` 为批均值严格超过本组本口径批中位数 1.25 倍的批数/总批数；`extra` 是这些批次相对该中位数的超额耗时除以**全部**操作数，单位 ns/op，已计入累计成本。阈值用于解释长尾，不是剔除或放行条件。动态模式列批首频点分布与首尾频点不同的批数，不等于驻留时间。

**定频 PING 重复性。** 上述 `--summarize` / `--compare` 自动追加 `fixed` 等量 PING 报告（非 THP 实验）。只用通过原校验、同批大小、每组恰好 5 个进程的完整窗口；按 UTC 排序，首末启动间隔不超过 150 秒、组内 uptime 不倒退。其他规模不截取、不拼组，仍看原报告。单组只报成本、轨迹与环境。两组输出含义如下：

- `all:equal` 按 CPU4/7 × 空/4 KiB 四格等量合计，`thread_ns` 为主，`wall_ns` 为保护项。每个进程先合计 11 轮的原始耗时再除以对应事务数。`saving` 为两组累计均值之差，`HL` 为两组进程均值两两作差的中位数（Hodges–Lehmann 位置差）。二者均为旧减新，单位 ns/事务。`runs` 前五旧、后五新；不按序号强行配对。
- `band`：假定各自窗口内进程可独立重抽，每组有放回抽 5 个完整进程，独立枚举两侧各 `5^5` 种有序抽法。按重数计算均值差经验分布的 2.5% 和 97.5% 分位数（逆 CDF）；同一进程内各核、载荷与慢批一起进出。
- `single` 和 `adjacent`：两侧分别留出一个进程或两个相邻进程，列出 5×5 或 4×4 种差值的极值，不首尾相接。**重采样和留出都只描述本窗口的敏感性**；进程可能有时间相关性，且每版只有一次启动时无法估计启动间误差，不能当作内核效应的置信区间或显著性检验。
- `4k-empty` 是同核同轮 4 KiB 减空载荷的累计增量，`paired` 另报每进程轮差中位数再取组中位数。两者受固定先后顺序影响，不能当成纯复制成本。`context` 的 CPU PSI some 用快照间 `Δtotal` 微秒除以 `Δuptime` 微秒；按进程列范围。`DISJOINT` 提示两组范围不相交。压力可能受测试本身影响；不按它筛样或回归调平。`control` 只报对照项调用线程降幅，不扣减主值。

**定频 Binder 窗口（独立模式）。** [window](../tools/mi17_window.h) 用于观察持续吞吐和单位成本，不接在全矩阵四组之后。每组单独获准；`NOTES` 为事先按目标 Image 核实的 `/sys/kernel/notes` SHA-256。`FIRST`、`SECOND` 是同版两次启动各 5 条 JSON 的路径数组；`BASE`、`NEW` 则是不同版本各自独立采集的两组。不要把两次启动合并成一组。

```bash
zig cc -target aarch64-linux-musl -O2 -static -s -Wall -Wextra -Werror -pthread \
  -DMI17_WINDOW tools/mi17_bench.c -o work/tools/luna-mi17-window-v1
# 单组采集；换版本须更新 RELEASE、NOTES 并重新获准，不能用 --repeat-of
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode window --notes-sha256 "$NOTES"
# 仅同版复测：机主重启并确认后，先校验首组，再核对新启动、采集、比较
python3 tools/mi17_bench.py --serial "$ANDROID_SERIAL" --release "$RELEASE" --mode window --notes-sha256 "$NOTES" --repeat-of "${FIRST[@]}"
# 以下均离线：单组汇总、同版跨启动差、异版实测差（分别对每个 NEW 组执行）
python3 tools/mi17_bench.py --summarize "${FIRST[@]}"
python3 tools/mi17_bench.py --compare "${FIRST[@]}" --new "${SECOND[@]}"
python3 tools/mi17_bench.py --window-contrast --compare "${BASE[@]}" --new "${NEW[@]}"
```

- 每组上传前[检查](../tools/mi17_window.py)两段约 2 秒的空闲状态：按 `/proc/stat` 前八列增量，非 idle 占比（含 iowait）各不超过 20%。每次命令只查一次，失败停止；如另获有限次繁忙重试授权，仅在首次上传前因繁忙退出时重试，首次通过即采，不按结果择组。预检和采集中的 CPU PSI some 仅作诊断，不按高低筛样；仍校验预检计数器完整且不倒退。
- 所有窗口组均核对程序与控制器摘要、槽位、运行环境、组内内核和启动身份。单组及同版两组合并时，若快照温差超过 3 °C，所有快照和控制器峰值须不超过 25.5 °C，报告标注例外。默认两组比较要求内核一致、启动不同，输出无方向的对称差。
- `--window-contrast` 仅用于异版离线描述。两组须同槽，release、内核注记摘要和启动摘要分别不同。温差按各组独立校验，组间列出温度、开机时长与压力范围，不作匹配或校正。以 BASE 为分母报成本降幅和吞吐增幅，正值为改善；不能作为通过同版复测、单项归因或放行的证据。
- 每进程预热一轮不计，正式 10 轮。CPU4/7 × 空/4 KiB，每格 `trace` 按原方式逐笔计时 128 次、`count` 固定 128 次、`timed` 以 100 ms 为目标。后两者每 8 次读一次单调时钟，保留首次达到截止时间的整批，以实际 `wall_ns` 为准；核、载荷和方法轮换起点、成对反转顺序。另测 `gettid`；不测 PMU，只有 `trace` 提供批内 P95/P99，报告批分位数的中位数。
- 每格 `ops/s = 10⁹ × Σ次数 / Σwall_ns`，CPU 和 wall 成本各用 `Σ耗时 / Σ次数`，再按四格等量取平均。综合吞吐是等量 wall 成本的倒数，不把快核完成更多次当成更高权重。每进程 154 行原始样本，不能与旧版全矩阵拼组。判断规则见[性能判据](PERFORMANCE.md#定时窗口复测)。

**隔离与恢复。** 每次微基准以 UID 2000 临时上传 `/data/local/tmp/luna-mi17-bench-v2`，拒绝覆盖，校验 SHA-256 后 `chmod 700`，执行完复核再删除。`su` 读环境；`fixed`、`diag`、`peer` 和 `window` 另用 [控制器](../tools/mi17_control.sh) 核对暂停的子进程，对其 `renice -n -10`，把 policy0/6 的上下限临时收窄到 2496000/2880000 kHz，不提高原上限。设备端在退出、异常和 HUP/INT/TERM 时恢复并回读两簇原始 min/max，宿主复核前后快照。控制器本身遭 SIGKILL 等情形无法靠 trap 保证恢复，断连须先核实原值，异常立即停止，不盲目重试。`dynamic` 保持 WALT 和 nice 0，保留变频批次，不能解释为同频收益。两者都为普通调度，绑 CPU4/7；同簇对端 5/6，跨簇 7/4。亲和性和优先级随进程退出，不改 governor、温控、THP、ZRAM 配置或清缓存。

**负载与边界。** [主程序](../tools/mi17_bench.c)和[内存、文件负载](../tools/mi17_memory.h)定频共 48 项，动态复测其中 12 项。覆盖用户循环、系统调用、路径深浅和 4/16/64 KiB 热读、EROFS 热映射、VMA 拆并、匿名缺页与单独首次写/释放、COW、依赖读、Unix/pipe、epoll、空唤醒、同/跨簇 futex、短休眠后突发、500 μs 定时等待、Binder VERSION 与 0/4 KiB 同步 PING。PING 包含服务端，不能只归因于驱动或调用核。`MADV_HUGEPAGE` 是建议，不证明 mTHP 已分配。只对自身 256 KiB 可压缩页做 `MADV_PAGEOUT`，仅全 64 页实际非驻留的批次可用；不能代表持续内存压力。F2FS 仅匿名 `O_TMPFILE|O_EXCL` 缓存覆盖、随机读和单独 `fdatasync`，每进程 3296 KiB 逻辑写入，退出即回收；不支持时跳过，不当作闪存吞吐。

**独立诊断。** [diag](../tools/mi17_diag.h) 单独编译、按摘要互斥复用上述临时路径和定频控制器，不改变 v2 两组。每核每轮 42 格，固定种子打乱顺序，两版逐格核对。准备后先静置 12 ms，再单独施加约 2 ms 的空等、纯计算或 16 MiB 工作集流读，或匿名 4 KiB 覆写、同量覆写加 `fdatasync`、按同核最近一次同步耗时空等（初值 1 ms，上限 5 ms）。每格只测一项：stat、64 KiB 私有文件 COW、64 KiB mprotect、4 MiB 链的 4096 步依赖读、24 B 普通/强对象同步 PING。另对两种写入在 5/20/100 ms 后测 stat。记录实测前序耗时和间隔；每进程含初填逻辑写入 1856 KiB，要求匿名 F2FS 可用。不测 PMU。静置不保证硬件复位，观察到的差异不能直接指认 DDR/LLCC 或编译选项。

对象 PING 在同一 context manager、等长数据下增加一个本地强对象和偏移表，不注册服务。校验回复、归还缓冲区并处理引用通知；`ref_acks` 只计实际发出的 `BC_INCREFS_DONE` / `BC_ACQUIRE_DONE`，可为零。对象不受支持时停止该组，不用普通 PING 补位。对象减普通、同步减覆写在同核同轮内作差（COW 要求两边均为 16 次缺页/操作），每进程至少 5 对才报中位数；**配对差单位为 ns/op，正值表示左项更慢**。它包含服务端及调度，并非 Rust Binder 独占耗时。单项跨内核对比仍用下述口径。

**双端诊断。** [peer](../tools/mi17_peer.h) 单独定频测 CPU4→5、4→7、7→6、7→4，每批 384 次 futex 往返。两线程各读自身 CPU 时钟和频率端点；创建、绑核、退出、join 和排序不计入，最后一次响应唤醒计入对端。`total_cpu_ns` 在**同一批**内加 `thread_ns` 与 `peer_ns`，再算累计、典型值与慢批。两线程可并行，总 CPU 可大于 wall；P95/P99 来自调用侧逐次计时。不含其他执行上下文，不采 PMU，不测 Binder 服务端，也不用于补算历史数据。ZIP 另须包含本组的 `work/tools/luna-mi17-peer-v1`。

**证据。** 默认每组 5 次独立进程运行（`--runs` 3–9，不是 5 次重启），微基准每进程 40 秒闹钟，组内 150 秒后不再起新进程。除上述 `window` 外，每核交替跑 12 轮，丢弃第 0 轮，按每次至少 5 个可比批次先取中位数，再对独立运行等权取中位数和 MAD。记录 wall/thread、缺页、切换、频率、批均值 P90；Binder PING、双线程 futex 和定时等待另计批内逐请求 P95/P99（包含计时开销，定时等待含请求的 500 μs）。PMU cycles/instructions 仅调用线程，不可用记录 errno/空值。`evidence/device/` 保留原始批次、前后状态与不完整记录，不提交。比较拒绝混用模式、内核组内身份变化、重复或残缺记录、环境漂移；温差上限 3 °C（`window` 按上文区分组内、同版和异版）；定频另验两簇驻留增量、零切换、实际频点及批次端点。缺页路径默认匹配实际 `minflt/n`；仅在有意测试 THP 策略时显式加 `--thp-experiment`，展示策略差别，计入所有命中/回退成本。正差值指耗时下降；对照项漂移、样本不足或差值落在噪声内不下结论。

**独立 UI。** 仅机主已解锁、无通话/浮窗、原生竖屏桌面且全程勿触。恢复原策略后，[UI 采集](../tools/mi17_ui.py)每轮强停并冷启系统设置、HOME、回前台、首页短滑一次，最后停留设置。55 秒调度预算；校验进程连续性、焦点、全屏和启动状态，失败停止。仅整组都明确 `HOT` 时比较 `TotalTime`，`UNKNOWN (0)` 的零值不算热启成绩。另测回前台前设备 `Uptime` 至首个新 HWUI 完成帧，包含查询收尾与 `am` 调用开销。滚动只计设置新增帧，保留 OTA08 实测的 `Flags`（0、16、48），低位含可见性变化或跳帧等标记的帧不进入滚动分位数（[AOSP FrameInfo](https://raw.githubusercontent.com/aosp-mirror/platform_frameworks_base/main/libs/hwui/FrameInfo.h)），不清统计。进程冷启不是清缓存冷启，帧完成耗时不是屏幕实际呈现时间。均不替代实机功能、长时间功耗和稳定性验收。

## 交付与身份

从该次 Actions 运行下载 `luna-delivery-<run_id>-<attempt>`：内含**只替换 Image 的 AK3 ZIP、配套官方 Manager APK 和 `delivery.json`**。清单记录提交、构建身份、两个附件的摘要，以及原始 Image 和审计 ZIP 的 SHA-256（`image_sha256`、`audit_sha256`）。从 AK3 ZIP 提取 Image 后，可用该值核对待验收的内核。审计 ZIP 单独下载，两类产物均保留 30 天。runner 对应目录为 `kernel_out/<build_id>/` 和 `work/audit/<build_id>/`。

固定 OTA 的目标闭包不兼容会阻断打包。参考 `DRIFT` 或审计 `WARN` 记录在任务摘要和审计包的 `summary.tsv`，不要求改 pin 或重跑；宿主加速取证只记日志。Manager 缓存缺失、上游临时工件已不可用时，可在手动派发的 `manager_delivery_artifact_id` 填**本仓未过期的历史 `luna-delivery-…` 工件 ID**（不是 run ID）。只有缓存未命中才下载这个确切工件，只取 APK，按当前固定摘要、签名、接口重新验证；不采信历史包自述身份，不查找 latest。若没有可用副本，仍须重新审查来源，不以本地编译件替代。构建通过仍为 `awaiting-device`；实机状态见[验证记录](VALIDATION.md)，完整边界见[项目约束](PROJECT_RULES.md)。
