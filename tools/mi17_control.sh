#!/system/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# 由宿主通过 su -c 传入，不在手机保存脚本，不以 root 执行测试文件。
# 参数 pid、lo0/hi0、lo6/hi6 由宿主及父 shell 传入，只接受十进制值。
set -eu
exe=/data/local/tmp/luna-mi17-bench-v2
base=/sys/devices/system/cpu/cpufreq
p0=$base/policy0
p6=$base/policy6
battery=/sys/class/power_supply/battery/temp
for value in "$pid" "$lo0" "$hi0" "$lo6" "$hi6"; do
    case "$value" in ''|*[!0-9]*) exit 1;; esac
done
[ "$(id -u)" = 0 ] && [ "$pid" -gt 1 ] || exit 1
[ "$(getprop ro.product.device)" = pudding ] && [ "$(getprop ro.soc.model)" = SM8850 ] || exit 1
[ "$(getprop ro.build.version.incremental)" = OS4.0.8.0.XPCCNXM ] || exit 1
is_target() { [ "$(readlink "/proc/$pid/exe")" = "$exe" ]; }
i=0
until is_target && grep -q '^State:[[:space:]]*T' "/proc/$pid/status"; do
    i=$((i+1)); [ "$i" -lt 40 ] || exit 1
    sleep 0.05
done
grep -q '^Uid:[[:space:]]*2000[[:space:]]*2000[[:space:]]' "/proc/$pid/status"
check_policy() {
    [ "$(cat "$1/scaling_min_freq")" = "$2" ] && [ "$(cat "$1/scaling_max_freq")" = "$3" ]
}
preflight() {
    check_policy "$1" "$2" "$3" || exit 1
    [ "$2" -le "$4" ] && [ "$4" -le "$3" ] && grep -qw "$4" "$1/scaling_available_frequencies" || exit 1
    [ -r "$1/stats/time_in_state" ] && [ -r "$1/stats/total_trans" ] || exit 1
}
preflight "$p0" "$lo0" "$hi0" 2496000
preflight "$p6" "$lo6" "$hi6" 2880000
changed0=0
changed6=0
restore() {
    rc=$?
    trap - EXIT
    trap '' HUP INT TERM PIPE
    set +e
    if [ "$changed0" = 1 ]; then
        echo "$lo0" > "$p0/scaling_min_freq"
        echo "$hi0" > "$p0/scaling_max_freq"
    fi
    if [ "$changed6" = 1 ]; then
        echo "$lo6" > "$p6/scaling_min_freq"
        echo "$hi6" > "$p6/scaling_max_freq"
    fi
    check_policy "$p0" "$lo0" "$hi0" && check_policy "$p6" "$lo6" "$hi6" || rc=2
    if [ "$rc" != 0 ] && is_target; then kill -KILL "$pid"; fi
    echo "@restore=$rc"
    exit "$rc"
}
trap restore EXIT
trap 'exit 1' HUP INT TERM PIPE
# 调整范围只向内收缩，发生异常也由设备端恢复，不依赖 ADB 连接。
is_target || exit 1
renice -n -10 -p "$pid" >/dev/null
changed0=1
echo 2496000 > "$p0/scaling_max_freq"
echo 2496000 > "$p0/scaling_min_freq"
changed6=1
echo 2880000 > "$p6/scaling_max_freq"
echo 2880000 > "$p6/scaling_min_freq"
sleep 0.12
sample() {
    check_policy "$p0" 2496000 2496000 || exit 1
    check_policy "$p6" 2880000 2880000 || exit 1
    for policy in 0 6; do
        d=$base/policy$policy
        echo "@$1.$policy.transitions=$(cat "$d/stats/total_trans")"
        echo "@$1.$policy.residency=$(awk '{printf "%s:%s ", $1, $2}' "$d/stats/time_in_state")"
        # 空闲簇的 SCMI 读数可能保留此前低频；查询自身在目标核运行，不改现有任务。
        mask=10
        if [ "$policy" = 6 ]; then mask=80; fi
        echo "@$1.$policy.actual=$(taskset "$mask" cat "$d/cpuinfo_cur_freq")"
    done
}
sample start
is_target || exit 1
kill -CONT "$pid"
peak=0
i=0
while is_target; do
    i=$((i+1)); [ "$i" -le 84 ] || exit 1
    temp=$(cat "$battery")
    [ "$temp" -lt 380 ] || exit 1
    if [ "$temp" -gt "$peak" ]; then peak=$temp; fi
    sleep 0.5
done
sample end
echo "@battery_peak=$peak"
