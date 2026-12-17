#!/bin/bash

# ================================================================
# 🐝 Alpha Hive 自动化编排脚本（Orchestrator）
# 唯一的 Cron 入口点，协调所有自动化流程
# 版本：2.0 | 作者：Claude Code | 激活日期：2026-02-24
# ================================================================

set -uo pipefail
# 注意：不使用 set -e，因为各 Step 失败时应继续执行后续步骤

# ================================================================
# 进程锁（防止 LaunchAgent 或手动重复执行）
# mkdir 是原子操作，比 flock 更跨平台（macOS 无 flock 命令）
# ================================================================
LOCKDIR="/tmp/alpha_hive_orchestrator.lock"
_cleanup_lock() { rm -rf "$LOCKDIR" 2>/dev/null; }  # rm -rf：锁目录含 pid 文件，rmdir 无法删非空目录
if ! mkdir "$LOCKDIR" 2>/dev/null; then
    # 检查持有锁的进程是否还活着（防止僵尸锁）
    if [ -f "$LOCKDIR/pid" ]; then
        OLD_PID=$(cat "$LOCKDIR/pid" 2>/dev/null)
        if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
            echo "[$(date '+%Y-%m-%d %H:%M:%S')] [WARN] 🔒 另一个编排实例正在运行 (PID $OLD_PID)，退出" >&2
            exit 0
        fi
        # 旧进程已死，清理僵尸锁
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] [WARN] 🔓 清理僵尸锁 (PID $OLD_PID 已退出)" >&2
        _cleanup_lock
        mkdir "$LOCKDIR" 2>/dev/null || { echo "无法获取锁" >&2; exit 0; }
    else
        # 无 PID 文件但锁目录存在（异常情况），清理后重试
        _cleanup_lock
        mkdir "$LOCKDIR" 2>/dev/null || { echo "无法获取锁" >&2; exit 0; }
    fi
fi
echo $$ > "$LOCKDIR/pid"
trap '_cleanup_lock' EXIT

# ================================================================
# 配置
# ================================================================
SCRIPTDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 数据根迁移阶段 8（v0.45.431）：生产代码是**独立克隆** ~/alpha-hive-prod，不再是开发检出 ~/Desktop/Alpha Hive
# （开发会话在那里直接提交 main ⇒ production_sync 永久 diverged，10-04 / 10-06 / 10-08 三次）。克隆只由下方
# production_sync 快进；它的钩子拒绝一切让 main 偏离 origin/main 的写入，见 production_clone.py。
# 回退 = 在 main 上 revert 本版（PROJECT_DIR 回开发检出，同时去掉 production_sync 的 ALPHA_HIVE_PRODUCTION_CLONE=1）。
PROJECT_DIR="/Users/igg/alpha-hive-prod"   # Python 源码目录（生产独立克隆，git 仓库）
# 数据根迁移阶段 5（v0.45.322 起）：生产数据在 DATA_DIR，不在代码检出里。
# export 给本脚本拉起的每个 Python 步骤——hive_logger.PATHS.home 读它；git 仓库根
# (PATHS.git_repo_root) 不读它，仍按 __file__ 落在 PROJECT_DIR。回退 = 把下面这行改成
# DATA_DIR="$PROJECT_DIR"（export 保留：v0.45.422 起不设 ALPHA_HIVE_HOME 时缺省就是 ~/alpha-hive-data，
# 删掉 export 回不到检出），并把下面 8 处 $DATA_DIR 改回 $PROJECT_DIR（先跑 migrate_data_root.py unretire）。
# ⚠️ v0.45.414 起 Step 14 的备份仓也跟 ALPHA_HIVE_HOME 走：回退时给 Step 14 补
# --backup-dir "$HOME/alpha-hive-data/_git_backup"，否则备份仓解析进代码检出、被 run_backup 拒绝（init 失败）。
DATA_DIR="/Users/igg/alpha-hive-data"
export ALPHA_HIVE_HOME="$DATA_DIR"
LOGDIR="/Users/igg/.claude/logs"
REPORTDIR="/Users/igg/.claude/reports"         # 状态/输出文件目录
TIMESTAMP=$(date +"%Y-%m-%d_%H%M%S")
DATE_STR=$(date +"%Y-%m-%d")
LOGFILE="$LOGDIR/orchestrator-$DATE_STR.log"

# 提升文件描述符上限（防止 Too many open files 导致 save_report/gh-pages 部署失败）
ulimit -n 4096 2>/dev/null || ulimit -n 2048 2>/dev/null || true

# 显式 Python 路径（避免 cron 环境使用 CommandLineTools python3 无 FDA）
PYTHON3="/usr/local/bin/python3"
if [ ! -x "$PYTHON3" ]; then
    PYTHON3="$(which python3 2>/dev/null || echo /usr/bin/python3)"
fi

# 默认标的（可通过 $1 参数覆盖）
# v0.42.9 扩池：10 → 30 只。原 10 只全是高相关科技股（平均两两相关 0.230），
# 有效独立标的数 N_eff 仅 3.25 —— 这是横截面 IC 统计功效的真正瓶颈。
# 新增 20 只按"最大化 N_eff"贪心选出，优先低相关行业（Energy/Communication/
# Consumer 与核心池相关分别为 −0.180 / −0.007 / +0.048），N_eff → 13.8。
# 成本（v0.45.89 更新）：上面 v0.42.9 那条「71 + 4.9×标的数 秒，30 只约 219s，
# 占 STEP2_TIMEOUT 12%」已作废——那是限流时代的数，429 秒回拒绝所以显得快。
# 2026-08-31 实测：规则模式 20 只跑满 1800s = **90s/只**（CBOE 全链 OI 主导），
# 30 只需 ≈2700s。STEP2_TIMEOUT 已改为按只数算（见下方 Step 2 处），不再是常数。
# 注意 Step 2 的 ML 报告已限流到前 12 名（ALPHA_HIVE_ML_REPORT_MAX），
# 故取价调用量不随标的数线性增长。
# v0.45.6：名单真相源移到 config.WATCHLIST，这里只读不存。
# 此前两边各维护一份、内容早已漂移——config 里 24 只、这里 30 只、重合仅 13 只，
# 且 config 里有 11 只从未被扫过。改 config 以为生效，扫描其实纹丝不动。
# 兜底：config 读不出来（语法错/import 失败）时退回下面硬编码的 30 只，
# 扫描绝不能因为配置问题起不来。
DEFAULT_TICKERS_FALLBACK=(
    "NVDA" "TSLA" "MSFT" "QCOM" "VKTX" "META" "BILI" "AMZN" "RKLB" "CRCL"
    "CVX" "VZ" "JNJ" "XOM" "COST" "BRK-B" "AMC" "ABBV" "T" "DELL"
    "DE" "CRM" "MU" "WMT" "TMO" "TMUS" "ENPH" "NFLX" "NEE" "SNOW"
)
_WL_RAW="$(cd "$PROJECT_DIR" && "$PYTHON3" -c 'from config import WATCHLIST; print(" ".join(WATCHLIST))' 2>/dev/null)"
# 只认"非空 且 全部是合法 ticker 形状"的结果，否则视同读取失败。
# 半截输出（例如 import 时打了日志）比读不出来更危险——会静默缩小扫描池。
if [ -n "$_WL_RAW" ] && [ -z "$(printf '%s' "$_WL_RAW" | tr ' ' '\n' | grep -vE '^[A-Z][A-Z0-9.-]{0,6}$')" ]; then
    IFS=' ' read -ra DEFAULT_TICKERS <<< "$_WL_RAW"
else
    DEFAULT_TICKERS=("${DEFAULT_TICKERS_FALLBACK[@]}")
    echo "[WARN] 无法从 config.WATCHLIST 读取标的名单，退回内置 ${#DEFAULT_TICKERS[@]} 只" >&2
fi
unset _WL_RAW
TICKERS_INPUT="${1:-}"

# ================================================================
# 初始化
# ================================================================
mkdir -p "$LOGDIR" "$REPORTDIR"

# ================================================================
# 全局超时看门狗（90 分钟硬限制 — 防止 launchd 永远不触发下一次）
# ================================================================
# 25h 是历史值：曾为兼容 pre_scan_notify 最长等 24h 用户确认；v0.45.510 起已无扫描前确认，数值**未动**——
# 要不要收紧是单独的决定，须把 Step 2 输入闸最多 3 次重跑 + 每次等 600s 一起算进去。
ORCHESTRATOR_TIMEOUT=90000  # 25h
(
    sleep $ORCHESTRATOR_TIMEOUT
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [ERROR] 🔴 全局超时！编排器运行超过 ${ORCHESTRATOR_TIMEOUT}s，强制退出（PID $$）" >> "$LOGDIR/orchestrator-$(date +%Y-%m-%d).log"
    kill -TERM $$ 2>/dev/null
    sleep 15
    kill -9 $$ 2>/dev/null
) &
_GLOBAL_WATCHDOG_PID=$!

# 日志函数
log() {
    local level=$1
    shift
    local message="$@"
    local log_time=$(date '+%Y-%m-%d %H:%M:%S')
    echo "[$log_time] [$level] $message" | tee -a "$LOGFILE"
}

# 整体状态：**只升不降**（v0.45.66）
# 此前是 9 处直接赋值，谁最后跑谁说了算 —— 而「最后跑」和「最严重」没有关系。
# 实证 2026-08-28：Step 2 超时导致零产出（failed），**随后 Step 3 也超时
# 把它盖成 partial** —— 于是 alert_manager 的 CRITICAL P0 永远不会响。
# 这个 bug 是 v0.45.66 二次检查时发现的：failed 是本版新引入的更高档位，
# 而旧代码里所有 partial 赋值都是无条件的，两者相遇必然出事。
_status_rank() {
    case "$1" in
        success) echo 0 ;;
        partial) echo 1 ;;
        failed)  echo 2 ;;
        *)       echo 1 ;;   # 未知值按 partial 计，宁可高估不低估
    esac
}
set_status() {
    # 先归一化：未知值原样存进去会让 status.json 出现 alert_manager 不认识的
    # 字符串（它只判 'failed'），等于把一次告警悄悄丢掉。
    # 注释说「按 partial 计」，那就真的要存 partial —— 二次检查时发现
    # 这里存的是原值，注释与行为不符，是同一类标签谎报。
    local _new="$1"
    case "$_new" in
        success|partial|failed) ;;
        *) log "WARN" "set_status 收到未知状态「${_new}」，按 partial 计"; _new="partial" ;;
    esac
    if [ "$(_status_rank "$_new")" -gt "$(_status_rank "$OVERALL_STATUS")" ]; then
        OVERALL_STATUS="$_new"
    fi
}

# 运行脚本（带超时 + 存在性检查 + TCC 权限检测）
# 用法：run_step [--timeout SECONDS] script [args...]
# 返回码：0=成功 | 1=失败 | 2=跳过（脚本不存在）| 124=超时
run_step() {
    local timeout=0
    if [ "$1" = "--timeout" ]; then
        timeout="$2"
        shift 2
    fi
    local script="$1"
    shift
    if [ ! -f "$script" ]; then
        log "WARN" "⏭️  脚本不存在，跳过：$script"
        return 2  # 返回 2 = 跳过（区别于 0=成功 / 1=失败）
    fi

    local rc=0
    if [ "$timeout" -gt 0 ]; then
        # 后台运行 Python，设置超时看门狗
        "$PYTHON3" "$script" "$@" &
        local child_pid=$!
        (
            sleep "$timeout"
            if kill -0 "$child_pid" 2>/dev/null; then
                echo "[$(date '+%Y-%m-%d %H:%M:%S')] [ERROR] ⏰ 超时！$(basename "$script") 超过 ${timeout}s，正在终止 (PID $child_pid)..." >> "$LOGFILE"
                # 先温柔 TERM，等 10s，再暴力 KILL
                kill -TERM "$child_pid" 2>/dev/null
                sleep 10
                kill -9 "$child_pid" 2>/dev/null
            fi
        ) &
        local watchdog_pid=$!
        wait "$child_pid" 2>/dev/null
        rc=$?
        # 清理看门狗（Python 正常退出时取消计时器）
        kill "$watchdog_pid" 2>/dev/null
        wait "$watchdog_pid" 2>/dev/null
        # SIGTERM(143) / SIGKILL(137) → 视为超时，返回 124（与 GNU timeout 一致）
        if [ $rc -eq 143 ] || [ $rc -eq 137 ]; then
            return 124
        fi
    else
        "$PYTHON3" "$script" "$@"
        rc=$?
    fi

    # 检测 macOS TCC 权限拒绝（Operation not permitted）
    if [ $rc -ne 0 ] && [ $rc -ne 124 ]; then
        "$PYTHON3" -c "open('$script').close()" 2>/dev/null
        if [ $? -ne 0 ]; then
            log "ERROR" "❌ macOS 权限被拒绝！请授予 Full Disk Access："
            log "ERROR" "   系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 添加 cron 和 $PYTHON3"
            log "ERROR" "   或将项目移出 Desktop 文件夹"
            return 1
        fi
    fi
    return $rc
}

# ================================================================
# 步骤产出后置条件（v0.45.543）：退出码 0 ≠ 干成了
# ================================================================
# 墓碑：v0.45.534 删掉的 Step 8 没有 __main__，每天 0 秒退出 0、记 success——run_step 只看退出码，
# 「脚本根本没干活」与「干成了」同为 0。Step 2/4/10–15 经步骤解释器核对本轮 --out JSON（stale_json /
# missing_json 早已会红）；其余只看退出码的步骤（Step 3 / 6）在这里声明产出：
#   · 跑之前 `_STEPn_MARK="$(_step_marker)"`（建一个空文件，mtime = 本步开始）
#   · 退出码 0 之后 `_no_output <key> <rc> <duration> <marker> <产出路径>...`：
#     任一产出不存在、或比标记旧（不是本步写的）⇒ 记 {"status":"failed","reason":"no_output","missing":[…]}
#     + ERROR 日志，返回 0（= 「是，没产出」），调用方随后按该步 rc≠0 支的口径处理整体状态。
#   · 新鲜度只用 bash 内建 `-ot`（不用 stat -f：Linux CI 上语义不同）；同一秒写出不算旧。
#   · 标记建不了 ⇒ 退到只核「存在」，日志 WARN 说明未核新鲜度（文件根本不在照样判 no_output）。
# 每个 run_step 调用归哪一类（解释器 / 后置条件 / 回读记录 / 豁免）登记在
# tests/test_orchestrator_step_postconditions.py::STEP_OUTPUTS，新增 run_step 不登记即红。
_step_marker() {
    local _m=""
    _m="$(mktemp "${TMPDIR:-/tmp}/alpha_hive_stepmark.XXXXXX" 2>/dev/null)" \
        || _m="$(mktemp "${LOGDIR:-/tmp}/alpha_hive_stepmark.XXXXXX" 2>/dev/null)" \
        || _m=""
    printf '%s' "${_m}"
}

# 用法：_postcondition <marker|""> <path>...；设 _PC_MISSING（换行分隔的缺失 / 陈旧文件名）与 _PC_FRESHNESS（checked|unchecked）
# 返回 0 = 全部在且是本步写的；1 = 有缺
_postcondition() {
    local _mark="$1" _p=""
    shift
    _PC_MISSING=""
    _PC_FRESHNESS="checked"
    if [ -z "${_mark}" ] || [ ! -f "${_mark}" ]; then
        _PC_FRESHNESS="unchecked"
    fi
    for _p in "$@"; do
        if [ ! -f "${_p}" ]; then
            _PC_MISSING="${_PC_MISSING}$(basename "${_p}")
"
        elif [ "${_PC_FRESHNESS}" = "checked" ] && [ "${_p}" -ot "${_mark}" ]; then
            _PC_MISSING="${_PC_MISSING}$(basename "${_p}")（旧文件，不是本步写的）
"
        fi
    done
    [ -z "${_PC_MISSING}" ]
}

# 用法：_no_output <key> <rc> <duration> <marker|""> <path>...
# 返回 0 = rc 为 0 但产出缺失，已写 STEPS_RESULT[key] 与 ERROR 日志；返回 1 = 不归它管（rc≠0 或产出齐全）。
# 用完删标记文件。
_no_output() {
    local _key="$1" _rc="$2" _dur="$3" _mark="$4" _miss_json=""
    shift 4
    if [ "${_rc}" != "0" ]; then
        [ -n "${_mark}" ] && rm -f "${_mark}"
        return 1
    fi
    if _postcondition "${_mark}" "$@"; then
        if [ "${_PC_FRESHNESS}" = "unchecked" ]; then
            log "WARN" "⚠️ ${_key}：建不了步骤标记文件，只核了产出存在、未核是不是本步写的"
        fi
        [ -n "${_mark}" ] && rm -f "${_mark}"
        return 1
    fi
    [ -n "${_mark}" ] && rm -f "${_mark}"
    _miss_json="$(printf '%s' "${_PC_MISSING}" | jq -R . | jq -sc .)"
    case "${_dur}" in ''|*[!0-9]*) _dur=0 ;; esac
    log "ERROR" "🚨 ${_key}：退出码 0 但没有本轮产出——$(printf '%s' "${_PC_MISSING}" | tr '\n' ' ')（记 failed:no_output）"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --arg k "${_key}" --argjson m "${_miss_json:-[]}" --argjson d "${_dur}" \
        '. + {($k): {"status": "failed", "reason": "no_output", "missing": $m, "duration_seconds": $d}}')
    return 0
}

# ================================================================
# 步骤解释器接线（B）：Step 2/4/10/11/12/13/15 的「退出码 + --out JSON → 日志 + steps_result 片段」
# 唯一真相在 orchestrator_steps.py（有测试）。bash 只做三件事：调用、校验形状、合并。
#   · 恒不中断扫描、恒不调 set_status：OVERALL_STATUS 只由 Step 2 调用点按 STEP2_RC 定（与 B 之前逐支相同）
#   · 解释器缺失 / 超时 / 输出不是「恰好一个期望键、status 为字符串」/ render_error /
#     Step 2、4 给出 B 之前不存在的判定（rc=1 的 success_with_warning、skipped_builtin 除外）
#     ⇒ 退回 _step_rc_fallback：Step 2/4 按退出码逐字复现 B 之前的 status（alert_manager 读它们），
#       10–15 记 interpreter_unavailable + rc（无程序读者）；片段带 interp_fallback、日志多一行 ERROR ⇒ 谁会红：这两处
#   · 经 run_step --timeout 跑、stdout 重定向到文件：放进命令替换会白等满超时（看门狗的 sleep 握着 stdout）
#   · 合并失败 ⇒ STEPS_RESULT 原样保留（write_status 原样嵌入它，变空 = status.json 非法）
# 调用后 _SI_STATUS = 实际并进片段的 status（Step 5 降级支读 Step 2 的这个值）。
# bash 3.2 + set -u：数组只追加、恒非空；非 ASCII 旁一律 ${VAR}。
# 守卫：tests/test_orchestrator_step_interp.py
# ================================================================
STEP_INTERP_TIMEOUT=30
_SI_STATUS=""

_step_rc_fallback() {
    # 用法：_step_rc_fallback <sid> <rc> <duration|"">；设 _FB_LVL / _FB_FRAG。不读 JSON。
    # Step 2/4 的 status 与 B 之前的分支链逐字相同（对照：tests/fixtures/orchestrator_pre_b.sh.frozen）。
    local _sid="$1" _rc="$2" _dur="${3:-}"
    local _d=""
    case "${_dur}" in ''|*[!0-9]*) _d="" ;; *) _d=", \"duration_seconds\": ${_dur}" ;; esac
    case "${_sid}:${_rc}" in
        2:0)   _FB_LVL="info";  _FB_FRAG="{\"status\": \"success\"${_d}}" ;;
        2:124) _FB_LVL="error"; _FB_FRAG="{\"status\": \"timeout\"${_d}}" ;;
        2:2)   _FB_LVL="warn";  _FB_FRAG='{"status": "skipped"}' ;;
        2:*)   _FB_LVL="warn";  _FB_FRAG="{\"status\": \"failed\"${_d}}" ;;
        4:0)   _FB_LVL="info";  _FB_FRAG='{"status": "skipped_builtin"}' ;;
        4:*)   _FB_LVL="error"; _FB_FRAG="{\"status\": \"failed\", \"reason\": \"step2_did_not_complete\", \"step2_rc\": ${_rc}}" ;;
        *)     _FB_LVL="warn";  _FB_FRAG="{\"status\": \"interpreter_unavailable\", \"rc\": ${_rc}}" ;;
    esac
}

_apply_step_interp() {
    # 用法：_apply_step_interp <sid> <key> <rc> <duration|""> <tool_script|""> [传给解释器的其余参数...]
    local _sid="$1" _key="$2" _rc="$3" _dur="$4" _script="$5"
    shift 5
    local _out="" _line="" _frag="" _lvl="" _msg="" _new="" _why="" _irc=0 _st="" _fbst=""
    _SI_STATUS=""
    case "${_rc}" in ''|*[!0-9]*) _rc=1 ;; esac      # 退出码恒为整数；防御：非数字按「失败」记
    # 退出码 2 而脚本在：run_step 的「脚本不存在」之外，2 只可能是 argparse 用法错（step_contract.run_tool 放行 SystemExit）
    if [ "${_rc}" = "2" ] && [ -n "${_script}" ] && [ -f "${_script}" ]; then
        log "WARN" "⚠️ Step ${_sid}：退出码 2 但 $(basename "${_script}") 存在——多半是参数错误（日期参数不被识别？），下面的「跳过」不可信"
    fi
    # TMPDIR 坏了（不存在 / 不可写）退到 LOGDIR；两处都建不了 ⇒ 不跑解释器、原因照实写（不冒充「输出不合法」）
    _out="$(mktemp "${TMPDIR:-/tmp}/alpha_hive_stepinterp.XXXXXX" 2>/dev/null)" \
        || _out="$(mktemp "${LOGDIR:-/tmp}/alpha_hive_stepinterp.XXXXXX" 2>/dev/null)" \
        || _out=""
    if [ -n "${_out}" ]; then
        run_step --timeout "${STEP_INTERP_TIMEOUT}" "${PROJECT_DIR}/orchestrator_steps.py" \
            --step "${_sid}" --rc "${_rc}" --date "${DATE_STR}" ${_dur:+--duration "${_dur}"} "$@" > "${_out}" 2>> "${LOGFILE}"
        _irc=$?
        _line="$(tail -n 1 "${_out}" 2>/dev/null)"
        rm -f "${_out}"
    else
        _why="建不了临时文件（TMPDIR 与 LOGDIR 都不可写）"
    fi
    if [ -n "${_why}" ]; then
        :
    elif printf '%s' "${_line}" | jq -e --arg k "${_key}" '
            type == "object"
            and (.level == "info" or .level == "warn" or .level == "error")
            and (.message | type) == "string"
            and (.steps_fragment | type) == "object"
            and (.steps_fragment | keys) == [$k]
            and (.steps_fragment[$k] | type) == "object"
            and (.steps_fragment[$k].status | type) == "string"' >/dev/null 2>&1; then
        _lvl="$(printf '%s' "${_line}" | jq -r '.level' 2>/dev/null)"
        _msg="$(printf '%s' "${_line}" | jq -r '.message' 2>/dev/null)"
        _frag="$(printf '%s' "${_line}" | jq -c --arg k "${_key}" '.steps_fragment[$k]' 2>/dev/null)"
        _st="$(printf '%s' "${_frag}" | jq -r '.status' 2>/dev/null)"
        if [ "${_st}" = "render_error" ]; then
            _why="解释器内部出错：$(printf '%s' "${_line}" | jq -r '.message | .[0:300]' 2>/dev/null)"
        fi
    elif [ "${_irc}" -eq 124 ]; then
        _why="解释器超时（>${STEP_INTERP_TIMEOUT}s）"
    elif [ "${_irc}" -eq 2 ]; then
        _why="orchestrator_steps.py 不存在"
    else
        _why="解释器输出不是合法的一行（exit=${_irc}）"
    fi
    # Step 2 / 4 的键 alert_manager 读（'failed' / 'success'）：只放行 B 之前就有的判定 + rc=1 的那一处刻意改动
    case "${_sid}" in
        2|4)
            if [ -z "${_why}" ]; then
                _step_rc_fallback "${_sid}" "${_rc}" "${_dur}"
                _fbst="$(printf '%s' "${_FB_FRAG}" | jq -r '.status' 2>/dev/null)"
                if [ "${_st}" != "${_fbst}" ] \
                   && ! { [ "${_rc}" = "1" ] && { [ "${_sid}:${_st}" = "2:success_with_warning" ] || [ "${_sid}:${_st}" = "4:skipped_builtin" ]; }; }; then
                    _why="解释器判定「${_st}」不在允许集合里（按退出码应为「${_fbst}」）"
                fi
            fi
            ;;
    esac
    if [ -n "${_why}" ]; then
        _step_rc_fallback "${_sid}" "${_rc}" "${_dur}"
        log "ERROR" "🚨 Step ${_sid}：步骤解释器不可用（${_why}）——退回只按退出码记（rc=${_rc}），摘要缺失；不影响主流程"
        _lvl="${_FB_LVL}"
        _frag="$(printf '%s' "${_FB_FRAG}" | jq -c --arg w "${_why}" '. + {interp_fallback: $w}' 2>/dev/null)"
        [ -n "${_frag}" ] || _frag="${_FB_FRAG}"
        _st="$(printf '%s' "${_frag}" | jq -r '.status' 2>/dev/null)"
        _msg="Step ${_sid}：按退出码记 ${_st}（rc=${_rc}）"
    fi
    _SI_STATUS="${_st}"
    case "${_lvl}" in
        info)  log "INFO" "${_msg}" ;;
        error) log "ERROR" "${_msg}" ;;
        *)     log "WARN" "${_msg}" ;;
    esac
    _new="$(printf '%s' "${STEPS_RESULT}" | jq -c --arg k "${_key}" --argjson f "${_frag}" '. + {($k): $f}' 2>/dev/null)"
    if [ -n "${_new}" ]; then
        STEPS_RESULT="${_new}"
    else
        log "WARN" "⚠️ Step ${_sid}：结果没并进 steps_result（jq 合并失败），status=${_SI_STATUS}，STEPS_RESULT 保持原样"
    fi
    return 0
}

# ================================================================
# 主流程
# ================================================================
log "INFO" "🐝 Alpha Hive 自动编排启动"
log "INFO" "📅 日期：$DATE_STR"
log "INFO" "⏰ 时间：$TIMESTAMP"
log "INFO" "📂 项目目录：$PROJECT_DIR"

# ================================================================
# 出站代理（v0.45.65，2026-08-29）
# ================================================================
# 为什么需要：**launchd 不继承登录 shell 的环境变量**，plist 的
# EnvironmentVariables 此前只有 PATH。于是定时扫描一直走直连，
# 而用户交互环境走本机代理 —— 两条完全不同的链路，此前一直没人发现。
#
# 实测 2026-08-29 同一台机器同一时刻：
#     带代理：CBOE 200  /  yfinance 200
#     直连  ：CBOE 200  /  yfinance **403 Forbidden**
# 这也解释了 8/25~8/27 每天 364 → 487 → 690 次 429 递增：
# 直连出口被 Yahoo 按 IP 掐，而手工排查时走代理，怎么测都是好的。
#
# 为什么探活、而不是写死进 plist：写死会把故障模式变成
# 「代理没开 → 整轮全灭」，比现在「有时直连能过」更集中。
# 探活失败就退回直连，且**必须写进日志**——这条链路的存在与否
# 会直接改变 429 计数的含义，不能静默。
PROXY_URL="${ALPHA_HIVE_PROXY:-http://127.0.0.1:7897}"
# v0.45.504：探活失败后间隔重探，不再「一次失败整轮放弃代理」。
# 10-12（全源 TLS EOF、整天作废）与 10-14（真直连、yfinance 0/30）两次都是 14:00 那**一次**探活失败就定了整轮；
# 代理 / 节点常是几分钟内自己恢复。默认 4 次、间隔 60s（最多多等 3 分钟）；两个值都可用环境变量覆盖（测试设 0）。
PROXY_PROBE_ATTEMPTS="${ALPHA_HIVE_PROXY_PROBE_ATTEMPTS:-4}"
PROXY_PROBE_INTERVAL="${ALPHA_HIVE_PROXY_PROBE_INTERVAL:-60}"
# v0.45.848：失败时把原因放进全局 _PROBE_WHY（端口连不上 / HTTPS 隧道不可用 + 异常名），由调用方写进日志。
# 2026-12-01 四连败，日志只有「探活失败」，事后分不出断在哪一层。用全局变量而不是让调用方 $(…) 包本函数：
# 包了就在子 shell 里跑，函数体内的其它赋值会丢。退出码语义不变：0 = 通，非 0 = 不通。
_PROBE_WHY=""
_probe_proxy_once() {
    local _rc
    # 只探端口不够——端口开着但代理转发是坏的，会把整轮拖死。
    # 这里连一次真实 HTTPS（CBOE 根域，几百字节），8 秒超时。
    _PROBE_WHY=$("$PYTHON3" -c '
import os, sys, socket, urllib.request
def fail(stage, e):
    print("%s（%s: %s）" % (stage, type(e).__name__, " ".join(str(e).split())[:200]))
    sys.exit(1)
url = sys.argv[1]
host = url.split("//")[-1].split("/")[0]
h, _, prt = host.partition(":")
s = socket.socket(); s.settimeout(3)
try:
    s.connect((h, int(prt or 80)))
except Exception as e:
    fail("端口连不上", e)
finally:
    s.close()
op = urllib.request.build_opener(urllib.request.ProxyHandler({"http": url, "https": url}))
try:
    op.open(urllib.request.Request("https://cdn.cboe.com/",
            headers={"User-Agent": "alpha-hive/1.0"}), timeout=8)
except urllib.error.HTTPError:
    sys.exit(0)          # 4xx/5xx 说明隧道通了，目标站怎么答不重要
except Exception as e:
    fail("HTTPS 隧道不可用", e)
sys.exit(0)
' "$PROXY_URL" 2>&1)
    _rc=$?
    _PROBE_WHY="${_PROBE_WHY##*$'\n'}"   # 解释器自己崩了会是多行 traceback，最后一行才是原因
    return $_rc
}
# v0.45.878：探活失败后**快速重探**的间隔（秒，空格分隔；设成空串 = 关掉，回到只有长间隔重探）。
# 只治「偶发一下」：12-10、12-15 都是第一下超时、60 秒后第二下就通 ⇒ 几秒后再探就能省下这 60 秒。
# ⚠️ 它**不是** 12 月那 6 天全败的修法：12-08、12-14 三轮重探（共 12 下）相位各不相同、40 分钟一下没通，
# 不是撞某个周期卡顿（曾疑似与「本机回环每 63 秒卡一次」锁相，按日志时间戳对 63 取模已否定）。那种日子靠下面的取证查。
# 两个间隔互不整除、加起来小于长间隔。用 `-` 不用 `:-`：显式设成空串要能关掉。
PROXY_PROBE_QUICK_DELAYS="${ALPHA_HIVE_PROXY_PROBE_QUICK_DELAYS-2 7}"
# v0.45.878：探活失败那一刻的取证，一行写进日志（只观测，绝不改变探活结论）。
# 12-04 ~ 12-14 每次都是「端口连不上（TimeoutError」，且一连 40 分钟（12-08、12-14 三轮重探相位各不相同 ⇒
# 不是撞某个周期卡顿），可那时代理进程在跑、别的程序也在用它。日志里没有任何东西能分清是谁连不上谁。这里记：
# ① 代理端口 × 对照端口（本脚本临时开的回环监听）× 两个程序（本解释器 / `/usr/bin/nc`）四格连通与耗时——
#    对照也不通 ⇒ 回环整体坏；对照通而代理端口不通 ⇒ 代理或只针对这个端口的拦截；nc 通而解释器不通 ⇒ 按程序拦
#    （本机装着 LuLu 与 VPN，待验证）② 该端口的监听队列（macOS `netstat -L`：已排队/未完成/上限）
# ③ 谁在监听（`netstat -anv` 的 process:pid）、进程状态 / 运行时长 / CPU ④ 距上次唤醒几秒 ⑤ 电源（交流 / 电池、电量）。
# 每个外部命令都有超时（最坏约 50 秒，正常约 0.6 秒）；读不到的项如实写「读不到」，认不出的写「认不出」，不写成「没有」。
# 命令按 PATH 找（launchd 的 PATH 含 /usr/sbin；找不到再退回系统路径），测试才能换成假的 netstat 核对认不出时怎么写。
_probe_forensics() {
    local _f
    _f=$("$PYTHON3" -c '
import ipaddress, os, re, shutil, socket, subprocess, sys, time
url = sys.argv[1]
host = url.split("//")[-1].split("/")[0]
h, _, prt = host.partition(":")
prt = prt or "80"
def sh(cmd, t):
    exe = shutil.which(cmd[0], path=os.environ.get("PATH", "") + ":/usr/sbin:/usr/bin:/bin:/sbin")
    if not exe:
        return None, "找不到 " + cmd[0]
    cmd = [exe] + cmd[1:]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=t)
        return r.returncode, r.stdout
    except Exception as e:
        return None, type(e).__name__
def conn(hh, pp):
    s = socket.socket(); s.settimeout(3); t0 = time.monotonic()
    try:
        s.connect((hh, int(pp)))
        return "通 %dms" % ((time.monotonic() - t0) * 1000)
    except Exception as e:
        return "%s %.1fs" % (type(e).__name__, time.monotonic() - t0)
    finally:
        s.close()
def nc(hh, pp):
    t0 = time.monotonic()
    rc, out = sh(["nc", "-z", "-G", "3", "-w", "3", hh, str(pp)], 6)
    el = time.monotonic() - t0
    if rc == 0:
        return "通 %dms" % (el * 1000)
    return "%s %.1fs" % ("不通 rc=%s" % rc if rc is not None else out, el)
bits = []
# 先连代理端口：离探活失败那一刻越近越好
p1 = conn(h, prt)
ctl = socket.socket()
try:
    ctl.bind(("127.0.0.1", 0)); ctl.listen(8); cp = ctl.getsockname()[1]
    c1 = conn("127.0.0.1", cp)
    n1, n2 = nc(h, prt), nc("127.0.0.1", cp)
finally:
    ctl.close()
time.sleep(0.5)
p2 = conn(h, prt)
bits.append("解释器连代理端口 %s（0.5s 后再连 %s）、连对照端口 %s；nc 连代理端口 %s、连对照端口 %s" % (p1, p2, c1, n1, n2))
try:
    local = h == "localhost" or ipaddress.ip_address(h).is_loopback
except ValueError:
    local = False
rc, out = sh(["netstat", "-Lan", "-p", "tcp"], 4)
if not local:
    bits.append("代理不在本机回环地址，不查监听队列与监听进程")
elif rc == 0:
    rows = [ln.split()[0] for ln in out.splitlines() if ln.split() and ln.split()[-1].endswith("." + prt)]
    bits.append("监听队列 " + (" ".join(rows) if rows else "无此端口"))
else:
    bits.append("监听队列读不到（%s）" % (out if rc is None else "rc=%s" % rc))
# 谁在监听：`netstat -anv` 带 process:pid 列，看得见 root 的进程（lsof 以普通用户跑看不见 Clash 内核的监听）
rc, out = sh(["netstat", "-anv", "-p", "tcp"], 4)
procs, listen_rows = [], 0
for ln in (out.splitlines() if rc == 0 and local else []):
    tk = ln.split()
    if len(tk) > 3 and tk[3].endswith("." + prt) and "LISTEN" in tk:
        listen_rows += 1
        # LISTEN 之后第一个「名字:数字」的格子就是 process:pid（不按固定列号取：别的 macOS 版本列数可能不同）
        for t in tk[tk.index("LISTEN") + 1:]:
            m = re.fullmatch(r"(.+):(\d+)", t)
            if m:
                procs.append((m.group(1), m.group(2)))
                break
if not local:
    pass
elif procs:
    for name, p in procs[:3]:
        prc, pout = sh(["ps", "-o", "stat=,etime=,%cpu=", "-p", p], 4)
        f = pout.split()
        st = "状态 %s 已运行 %s CPU %s%%" % tuple(f) if prc == 0 and len(f) == 3 else "状态读不到"
        bits.append("监听进程 %s(%s) %s" % (name, p, st))
elif rc == 0 and listen_rows:
    bits.append("有 %d 个监听但认不出进程（netstat -anv 没有 process:pid 格）" % listen_rows)
elif rc == 0:
    bits.append("无进程监听")
else:
    bits.append("监听进程读不到（%s）" % (out if rc is None else "rc=%s" % rc))
rc, out = sh(["sysctl", "-n", "kern.waketime"], 4)
m = re.search(r"sec = (\d+)", out) if rc == 0 else None
if m and int(m.group(1)) > 0:
    bits.append("距上次唤醒 %ds" % (time.time() - int(m.group(1))))
elif m:
    bits.append("唤醒时刻为 0（开机后可能没睡过）")
else:
    bits.append("唤醒时刻读不到")
# 电源：12-11、12-16 15:00 前机器在用电池（12-16 电量 1% 睡过去）；12-14 接着电源照样全败 ⇒ 不像主因，记下来好排除
rc, out = sh(["pmset", "-g", "batt"], 4)
src = re.search(r"drawing from .(AC Power|Battery Power|UPS Power).", out) if rc == 0 else None
pct = re.search(r"(\d+)%", out) if rc == 0 else None
bits.append("电源 %s%s" % (src.group(1) if src else "读不到", " %s%%" % pct.group(1) if pct else ""))
print("；".join(bits))
' "$PROXY_URL" 2>&1)
    log "WARN" "   ↳ 取证：${_f##*$'\n'}"
}
# 定出站方式（代理 / 直连）并导出相应环境变量。Step 2 被输入闸拒绝后重试前会再调一次——代理恢复了就切回代理。
_configure_outbound() {
_proxy_ok=0
if [ "$PROXY_URL" != "none" ]; then
    _probe_i=1
    while :; do
        if _probe_proxy_once; then
            _proxy_ok=1
            [ "$_probe_i" -gt 1 ] && log "INFO" "🌐 代理第 ${_probe_i} 次探活通过（前 $((_probe_i - 1)) 次失败）"
            break
        fi
        # v0.45.878：每次探活失败先取证，再按 PROXY_PROBE_QUICK_DELAYS 快速重探；快速重探通过就算这次通过
        _probe_forensics
        _probe_k=0
        for _probe_d in ${PROXY_PROBE_QUICK_DELAYS-}; do
            _probe_k=$((_probe_k + 1))
            log "WARN" "   ↳ 第 ${_probe_i} 次探活没通（${_PROBE_WHY:-原因未知}），${_probe_d}s 后快速重探（第 ${_probe_k} 下）"
            sleep "$_probe_d"
            if _probe_proxy_once; then
                _proxy_ok=1
                log "INFO" "🌐 代理快速重探通过（第 ${_probe_i} 次探活的快速重探第 ${_probe_k} 下）"
                break
            fi
        done
        unset _probe_k _probe_d
        [ "$_proxy_ok" = "1" ] && break
        [ "$_probe_i" -ge "$PROXY_PROBE_ATTEMPTS" ] && break
        log "WARN" "⚠️ 代理 $PROXY_URL 探活失败（第 ${_probe_i}/${PROXY_PROBE_ATTEMPTS} 次）：${_PROBE_WHY:-原因未知}，${PROXY_PROBE_INTERVAL}s 后重探"
        sleep "$PROXY_PROBE_INTERVAL"
        _probe_i=$((_probe_i + 1))
    done
    unset _probe_i
fi
if [ "$_proxy_ok" = "1" ]; then
    export HTTP_PROXY="$PROXY_URL"  HTTPS_PROXY="$PROXY_URL"
    export http_proxy="$PROXY_URL"  https_proxy="$PROXY_URL"
    export NO_PROXY="localhost,127.0.0.1,::1,.local"
    export no_proxy="$NO_PROXY"
    log "INFO" "🌐 出站走代理 ${PROXY_URL}（探活通过：端口可连 + HTTPS 隧道可用）"
else
    # ⚠️ 必须真的清掉，不能只打日志。
    # launchd 下本来就没有这些变量，但**手工从终端跑**时 shell 里是有的 ——
    # 那样日志会写「退回直连」而实际仍在走代理，两者不一致。
    # 这正是本项目反复出现的「标签宣称的事没发生」，不能在治它的代码里再犯一次。
    unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
    # v0.45.496：只 unset 还不是直连。macOS 上 Python 的 urllib.request.getproxies() 在环境变量
    # **为空**时会经 _scproxy 读系统代理（Clash Verge 开着「系统代理」⇒ 仍是 127.0.0.1:7897），
    # requests 同源。2026-10-12 实测：探活失败、日志写「退回直连」，扫描实际仍走那个坏掉的代理
    # ⇒ 一小时内所有 HTTPS 主机 SSLEOFError、期权快照 0 份。no_proxy='*' 让环境变量非空
    # （getproxies 不再查系统配置）且对一切主机 bypass；libcurl（curl_cffi）同样认它。
    export NO_PROXY='*' no_proxy='*'
    # 「直连」这句标签要能被执行验证：用扫描同一个解释器问一遍，还解析得出代理就报错，不许只写日志。
    # 只看 http/https/all：getproxies 把任何 *_proxy 变量都收成「协议」（ALPHA_HIVE_PROXY ⇒ alpha_hive），无害、不该误报。
    if ! _direct_check="$("$PYTHON3" -c '
import sys, urllib.request
p = {k: v for k, v in urllib.request.getproxies().items() if k in ("http", "https", "all")}
print(p)
sys.exit(1 if p else 0)
' 2>&1)"; then
        log "ERROR" "❌ 已清代理变量并设 no_proxy=*，Python 仍解析出代理 ${_direct_check} —— 本轮并非直连"
    fi
    unset _direct_check
    if [ "$PROXY_URL" = "none" ]; then
        log "INFO" "🌐 出站直连（ALPHA_HIVE_PROXY=none，显式关闭，非故障）"
    else
        log "WARN" "⚠️ 代理 $PROXY_URL 探活 ${PROXY_PROBE_ATTEMPTS} 次全部失败 —— 本轮退回直连（no_proxy=*，系统代理也不走）。最后一次原因：${_PROBE_WHY:-原因未知}"
        log "WARN" "   直连下 yfinance 历来 403/429（rv_30d、催化剂受影响），"
        log "WARN" "   期权链走 CBOE 不受影响。若 429 计数暴涨，先查代理是否在跑。"
    fi
fi
}
_configure_outbound
unset _proxy_ok

# v0.45.432：闸前就退出的失败也要落 status.json（同下方 TCC 分支）。不写的话 status.json 停在上一次成功，
# alert_manager 本身在 PROJECT_DIR 里、跑不起来 ⇒ 整天静默丢失。阶段 8 起生产依赖新目录 ~/alpha-hive-prod，
# 被当成多余副本删掉 / 挪走就会走到这里。$2 只放本脚本写死的文案与路径（无引号 / 反斜杠），heredoc 直出即合法 JSON。
# JSON 行刻意缩进（JSON 允许前导空白）：顶格的 `}` 会被 tests/_orchestrator.extract_function 当成函数结尾。
_early_fail_status() {
    mkdir -p "$REPORTDIR"
    cat > "$REPORTDIR/status.json" << EOFJ
    {
      "last_run": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
      "status": "$1",
      "error": "$2",
      "logfile": "$LOGFILE"
    }
EOFJ
}

# 验证项目目录存在
if [ ! -d "$PROJECT_DIR" ]; then
    log "ERROR" "❌ 项目目录不存在：$PROJECT_DIR"
    log "ERROR" "   生产代码是独立克隆（阶段 8）：/usr/local/bin/python3 production_clone.py setup --dest ${PROJECT_DIR}（在任一开发 worktree 里跑）"
    _early_fail_status "failed_project_dir_missing" "PROJECT_DIR ${PROJECT_DIR} does not exist; recreate it with production_clone.py setup"
    exit 1
fi

# 验证核心脚本（Step 2 是必须的）
if [ ! -f "$PROJECT_DIR/alpha_hive_daily_report.py" ]; then
    log "ERROR" "❌ 核心脚本不存在：$PROJECT_DIR/alpha_hive_daily_report.py"
    _early_fail_status "failed_core_script_missing" "${PROJECT_DIR}/alpha_hive_daily_report.py is missing (empty or interrupted clone?)"
    exit 1
fi
log "INFO" "✅ 项目目录验证通过"
# 阶段 8（v0.45.431）：run_step 不 cd ⇒ 每个 Python 步骤继承本脚本的 cwd；launchd plist 的 WorkingDirectory
# 仍是开发检出 ⇒ 不切的话，任何按 cwd 解析的相对路径都会读到开发检出里的东西。在这里切进生产克隆，
# 不依赖仓库外、不受版本控制的 plist。
if ! cd "$PROJECT_DIR"; then
    log "ERROR" "❌ 无法进入项目目录：${PROJECT_DIR}"
    _early_fail_status "failed_project_dir_unreadable" "cannot cd into PROJECT_DIR ${PROJECT_DIR}"
    exit 1
fi
log "INFO" "🐍 Python: $PYTHON3 ($($PYTHON3 --version 2>&1))"

# ── 读权限预检：验证 python3 能打开项目目录里的文件 ──
# 历史：阶段 8 之前 PROJECT_DIR 在 ~/Desktop 下，这里拦的是 macOS TCC。生产克隆 ~/alpha-hive-prod 不在 TCC 保护范围，
# 再失败多半是文件权限；PROJECT_DIR 若被改回 ~/Desktop 下，TCC 那条修法仍适用。status 值沿用旧名，不改消费方口径。
if ! "$PYTHON3" -c "open('$PROJECT_DIR/alpha_hive_daily_report.py').close()" 2>/dev/null; then
    log "ERROR" "══════════════════════════════════════════════════════"
    log "ERROR" "❌ python3 无法读取项目目录里的文件：${PROJECT_DIR}"
    log "ERROR" ""
    log "ERROR" "排查："
    log "ERROR" "  1. ls -l ${PROJECT_DIR}/alpha_hive_daily_report.py —— 文件在不在、权限对不对"
    log "ERROR" "  2. 若 PROJECT_DIR 在 ~/Desktop 下（macOS TCC）：系统设置 → 隐私与安全性 → 完全磁盘访问权限"
    log "ERROR" "     → 添加 /bin/bash 与 ${PYTHON3}"
    log "ERROR" "══════════════════════════════════════════════════════"
    _early_fail_status "failed_tcc_permission" "python3 cannot open files under ${PROJECT_DIR} (file permissions, or macOS TCC if it is under ~/Desktop)"
    exit 1
fi
# v0.45.95：上面那条只证明了「$PYTHON3 能 open 一个已知文件名」。
# 它测不到真正出问题的那一维 —— **bash 能否枚举目录**（readdir）。
# TCC 对 ~/Desktop 恰好是允许 stat、拒绝 readdir，所以这条检查会在
# glob 全线失效的情况下照样打勾。补一条如实的探测，只告警不拦截
# （现已无消费者依赖 glob；留此告警是为了下次有人写 glob 时能看见）。
if [ "$(ls "$PROJECT_DIR"/*.py 2>/dev/null | wc -l | xargs)" -eq 0 ]; then
    log "WARN" "⚠️ bash 无法枚举 ${PROJECT_DIR}（readdir 被拒；目录在 ~/Desktop 下时多半是 TCC）——"
    log "WARN" "   本脚本中任何 glob 都会静默返回空，请一律用 [ -f 精确路径 ]"
else
    log "INFO" "✅ 项目目录访问正常（stat + readdir 均可）：${PROJECT_DIR}"
fi

# ── 交易日检测：跳过周末和美股假日 ──
TRADING_DAY_SCRIPT="$PROJECT_DIR/is_trading_day.py"
if [ -f "$TRADING_DAY_SCRIPT" ]; then
    TRADING_DAY_MSG=$("$PYTHON3" "$TRADING_DAY_SCRIPT" 2>&1)
    TRADING_DAY_RC=$?
    if [ $TRADING_DAY_RC -eq 10 ]; then
        # 退出码 10 = 非交易日，安全跳过
        log "INFO" "📅 $TRADING_DAY_MSG"
        log "INFO" "🛑 今日非交易日，跳过所有扫描任务"
        cat > "$REPORTDIR/status.json" << EOFJ
{
  "last_run": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "status": "skipped_non_trading_day",
  "reason": "$TRADING_DAY_MSG",
  "logfile": "$LOGFILE"
}
EOFJ
        exit 0
    elif [ $TRADING_DAY_RC -ne 0 ]; then
        # 其他非零 = 脚本出错，不跳过，继续执行
        log "WARN" "⚠️ is_trading_day.py 异常（exit=${TRADING_DAY_RC}），按交易日继续执行"
    else
        log "INFO" "✅ $TRADING_DAY_MSG"
    fi
else
    log "WARN" "⚠️ is_trading_day.py 不存在，跳过交易日检测"
fi

# ================================================================
# 补跑闸（v0.45.34）—— 配合 LaunchAgent 的 RunAtLoad=true
# ================================================================
# 背景：plist 原为 RunAtLoad=false，关机错过 14:00 就永久漏掉那天。
# 实测 2026 年 W29/W32/W34 三周完全无扫描，日志里零条记录 = 机器没开。
# 而 IV Rank 的 63 天阈值按**扫描日**计，日覆盖率直接决定它何时可用。
#
# 本闸对定时触发与开机触发**统一生效**，无需区分来源：
#   · 今日已有产出        → 退出 0（幂等，防止每次登录重复全量扫描）
#   · 当前早于收盘后阈值  → 退出 0（**关键**：盘中跑会把盘中价当收盘价
#                            写进 predictions，正是已知的样本污染源）
#   · 否则                → 继续（这就是补跑）
CATCHUP_AFTER_HHMM="1630"   # **美东**时间（v0.45.714）；美股 16:00 ET 收盘，留 30 分钟落定
# v0.45.714：此前是「本机 13:30」，默认本机与洛杉矶同钟。本机钟跟 America/Vancouver，2026-11-01 起常年 UTC−7、
# 不再回拨 ⇒ 冬季本机 13:30 = 美东 15:30（**收盘前**），14:00 定时 = 美东 16:00 收盘那一刻（11-03 实测 CBOE 30 只里
# 29 只拿到盘中文件）。改为直接按美东钟判，与本机时区无关；半日市（13:00 收盘）照 16:30 判，只是更保守。
SWARM_MARKER="$DATA_DIR/.swarm_results_${DATE_STR}.json"

if [ -f "$SWARM_MARKER" ]; then
    log "INFO" "✅ 今日（${DATE_STR}）已有扫描产出，跳过 —— $(basename "$SWARM_MARKER")"
    cat > "$REPORTDIR/status.json" << EOFJ
{
  "last_run": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "status": "skipped_already_scanned",
  "reason": "$(basename "$SWARM_MARKER") 已存在",
  "logfile": "$LOGFILE"
}
EOFJ
    exit 0
fi

NOW_HHMM=$(TZ=America/New_York date +"%H%M")
# 时区数据读不到时 macOS 的 date 不报错、**静默按 UTC** 算 ⇒ 先核对时区缩写。不是 EST/EDT ⇒ WARN，
# 退回 UTC−5（= EST）：夏季比真实美东慢 1 小时，只会更晚放行、不会放进盘中。
_ET_ZONE=$(TZ=America/New_York date +"%Z")
if [ "$_ET_ZONE" != "EST" ] && [ "$_ET_ZONE" != "EDT" ]; then
    log "WARN" "⚠️ 取美东时间得到时区「${_ET_ZONE}」（应为 EST/EDT），补跑闸改按 UTC−5 判"
    NOW_HHMM=$(date -u -v-5H +"%H%M")
fi
unset _ET_ZONE
# v0.45.735：读不到钟 ⇒ **不扫描**（此前放行）。两次读钟都没读出 HHMM（date 坏了 / 找不到，或平台 date 不认 -v）时
# $NOW_HHMM 是空串或乱码，下面的 [ -lt ] 报 "integer expression expected"、返回 2 ⇒ if 判假 ⇒ **照跑扫描**。
# 本闸拦的正是盘中跑：判不了几点就判不了收没收盘——漏一轮比把盘中价写成收盘价好（定时点 / 下次开机会再试）。
# 归「闸前失败」一族（failed_* + exit 1，同上面代码目录那几条），不归 skipped_*：钟坏了是环境故障，不是正常跳过。
# 只认合法的 HHMM（0000–2359）：date +%H%M 正常时恒是这个形状，[ -lt ] 也只有这样的输入才比得出对的结果。
case "$NOW_HHMM" in
    [01][0-9][0-5][0-9] | 2[0-3][0-5][0-9]) ;;
    *)
        log "ERROR" "❌ 读不到美东时间（读到「${NOW_HHMM}」，不是 0000–2359 的 HHMM）—— 补跑闸判不了是否已收盘，本轮不扫描"
        log "ERROR" "   排查：终端里各跑一次 TZ=America/New_York date +%H%M 与 date -u -v-5H +%H%M；修好后定时点或下次开机会补上"
        _early_fail_status "failed_clock_unreadable" "cannot read Eastern time (NOW_HHMM is not a valid HHMM); the catch-up gate cannot tell whether the market has closed, so this run does not scan"
        exit 1
        ;;
esac
# ⚠️ 必须用 [ -lt ]（按十进制解析）。**不要**改成 (( ))：$NOW_HHMM 在 10 点前
# 带前导零（如 0905），算术上下文会当八进制，9 是非法八进制位 →
# bash: ((: 0905: value too great for base，闸直接失效。实测确认。
if [ "$NOW_HHMM" -lt "$CATCHUP_AFTER_HHMM" ]; then
    log "INFO" "⏳ 现在美东 ${NOW_HHMM} 早于收盘后阈值 ${CATCHUP_AFTER_HHMM}（美东），跳过"
    log "INFO" "   （盘中跑会把盘中价写成收盘价污染样本；定时任务或稍后开机会补上）"
    cat > "$REPORTDIR/status.json" << EOFJ
{
  "last_run": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "status": "skipped_before_close",
  "reason": "now_et=${NOW_HHMM} < threshold_et=${CATCHUP_AFTER_HHMM}",
  "logfile": "$LOGFILE"
}
EOFJ
    exit 0
fi

log "INFO" "🔁 今日尚无产出且已过美东 ${CATCHUP_AFTER_HHMM}（现在美东 ${NOW_HHMM}），执行扫描（定时或开机补跑）"

# v0.45.214：扫描前把生产 checkout 只快进到 origin/main（production_sync.py）。
# 必须在扫描（Step 1 起）之前——扫描本身只跑一个代码版本，code_version 记的就是真跑的那版。
# ⚠️ 不是「任何 Python 之前」：同步前已有两处用旧代码——第 80 行读 config.WATCHLIST（下面重读），
#    交易日/补跑闸（不重跑：只在当天日历改动恰好翻转「今天跑不跑」时有差别）。
# 世代边界按日期划分，默认「代码落地当天就在跑」，不同步就会把旧代码的样本记进新世代。
# 做不到快进（工作区改动撞上 / 分叉 / 不在 main / 取不到远端）就沿用现有代码照常扫描，
# 结局写进 logs/production_sync.json → scan_timing → status.json → Step 6 告警。
# 走 $PYTHON3 而不是在 bash 里直接 git：当初 PROJECT_DIR 在 ~/Desktop 下，bash 对它有 TCC 限制（阶段 8 起生产克隆
# 不受 TCC 限制，仍走 $PYTHON3：git 白名单 / 结局落盘都在 production_sync 里）。
# v0.45.370：同步结局 OK（退出码 0 ⇔ outcome ∈ production_sync.OK_OUTCOMES）才置 1；
#   下方 _orchestrator_autodeploy 只在它为 1 时部署——此时 HEAD 即 origin/main。
# 阶段 8（v0.45.431）：ALPHA_HIVE_PRODUCTION_CLONE=1 声明「这里应是生产独立克隆」⇒ production_sync 快进前补齐 / 核对
#   守卫钩子，结局进 production_sync.json 的 clone_guard ⇒ status.json ⇒ alert_manager P1。只给这一个子进程设，不 export。
#   用环境变量不用 CLI 参数：克隆若停在不认识它的旧代码上，旧 production_sync 会忽略它、照常快进，不会 argparse 退出互锁。
_PROD_SYNC_OK=0
if [ -f "$PROJECT_DIR/production_sync.py" ]; then
    if ! ALPHA_HIVE_PRODUCTION_CLONE=1 "$PYTHON3" "$PROJECT_DIR/production_sync.py" --date "$DATE_STR" >> "$LOGFILE" 2>&1; then
        log "WARN" "⚠️ 生产代码未快进到 origin/main，本轮沿用现有代码（结局见 status.json 的 scan_timing.production_sync）"
    else
        _PROD_SYNC_OK=1
    fi
    # 第 80 行在同步之前用旧代码读过 config.WATCHLIST ⇒ 按同步后的代码重读（同一校验）。
    # 读不出来就保留第 80 行的结果（它已兜过底），只打 WARN——新代码连 config 都 import 不了，扫描大概率也会失败。
    _WL_RAW="$(cd "$PROJECT_DIR" && "$PYTHON3" -c 'from config import WATCHLIST; print(" ".join(WATCHLIST))' 2>/dev/null)"
    if [ -n "$_WL_RAW" ] && [ -z "$(printf '%s' "$_WL_RAW" | tr ' ' '\n' | grep -vE '^[A-Z][A-Z0-9.-]{0,6}$')" ]; then
        IFS=' ' read -ra DEFAULT_TICKERS <<< "$_WL_RAW"
    else
        log "WARN" "⚠️ 同步后重读 config.WATCHLIST 失败，沿用同步前读到的 ${#DEFAULT_TICKERS[@]} 只"
    fi
    unset _WL_RAW
else
    log "WARN" "⚠️ 生产 checkout 里没有 production_sync.py（v0.45.214 尚未进生产），跳过扫描前快进"
fi


log "INFO" "=" >> "$LOGFILE" && echo "=" >> "$LOGFILE"

# 解析标的列表
if [ -z "$TICKERS_INPUT" ]; then
    TICKERS=("${DEFAULT_TICKERS[@]}")
    log "INFO" "📌 使用默认标的：${TICKERS[*]}"
else
    # 将输入字符串转换为数组
    IFS=' ' read -ra TICKERS <<< "$TICKERS_INPUT"
    log "INFO" "📌 使用自定义标的：${TICKERS[*]}"
fi

# 初始化步骤结果
STEPS_RESULT='{}'
OVERALL_STATUS="success"

# ================================================================
# 编排器自动部署（v0.45.370，编排器纳入版本控制·阶段 3）
# ================================================================
# 把生产 checkout 本轮 HEAD 里的 scripts/alpha-hive-orchestrator.sh 部署到 launchd 执行的位置
# （deploy_orchestrator.py 默认目标 ~/.claude/scripts/，这里**不传** --dest）。**下一轮扫描才生效**：
#   本轮 bash 握着旧 inode，os.replace 换新 inode。不 exec 自己（锁 PID 不变 ⇒ 被判另一实例）；
#   不许 cp / ln 覆盖（原地写会打乱运行中的 bash）。Desktop 下的 git 全由 "$PYTHON3" 读（TCC）。
# 只在上面 production_sync 结局 OK 时部署（_PROD_SYNC_OK=1 ⇒ HEAD 即 origin/main）：
#   否则 HEAD 可能旧于部署副本，而工具不比先后 ⇒ 会静默降级；也防旧工具把本版盖回去。
#   跳过记 skipped（根因告警归 production_sync 自己那条 P1，不重复）。
# 关卡全在工具里（在 origin/main 历史里 / 形状 / /bin/bash -n / 裸变量 / 漂移拒绝）；**绝不**加 --accept-drift。
# 不按退出码分支：工具的 1/2/3 与未捕获异常 / argparse / --out 写失败撞码 ⇒ 只认记录里的 outcome。
# ⚠️ run_step --timeout 必须重定向到文件：放进命令替换或管道会白等满超时（看门狗里的 sleep 握着 stdout）。
# 任何结局都不升级 OVERALL_STATUS、不中断扫描（同 db_backup 先例）；failed ⇒ alert_manager 既有 P1「步骤失败」。
# 记录 ${LOGDIR}/orchestrator_deploy.json 先删后写：一致性守卫读它区分「合入后待下一轮」与「该部署没部署」。
# 位置：必须在 STEPS_RESULT / OVERALL_STATUS 初始化之后（之前写的会被冲掉）。
# 守卫：tests/test_orchestrator_autodeploy.py（抽出本函数在 /bin/bash 下真跑）。
_orchestrator_autodeploy() {
    local _rec="${LOGDIR}/orchestrator_deploy.json"
    local _t0 _status="failed" _json="" _outcome="" _rc="null" _new="" _dur=0
    _t0=$(date +%s)
    rm -f "${_rec}"
    if [ "${_PROD_SYNC_OK:-0}" != "1" ]; then
        _status="skipped"
        _json='{"outcome": "skipped", "reason": "production_sync_not_ok"}'
        log "WARN" "⏭️ 编排器自动部署跳过：生产代码本轮没快进到 origin/main（见 production_sync），HEAD 可能旧于部署副本"
    elif [ ! -f "${PROJECT_DIR}/deploy_orchestrator.py" ]; then
        _json='{"outcome": "tool_missing"}'
        log "ERROR" "🚨 生产 checkout（= origin/main）里没有 deploy_orchestrator.py——编排器自动部署停摆"
    else
        run_step --timeout 30 "${PROJECT_DIR}/deploy_orchestrator.py" --ref HEAD --out "${_rec}" >> "${LOGFILE}" 2>&1
        _rc=$?
        _json="$(jq -c 'select(type == "object" and (.outcome | type) == "string")' "${_rec}" 2>/dev/null)"
        _outcome="$(printf '%s' "${_json}" | jq -r '.outcome' 2>/dev/null)"
        case "${_outcome}" in
            deployed)
                _status="success"
                log "INFO" "🚀 编排器已部署 $(printf '%s' "${_json}" | jq -r '((.previous_blob // "无") | .[0:8]) + " → " + ((.candidate_blob // "?") | .[0:8])')（下一轮扫描生效，本轮仍是旧版）"
                ;;
            already_current)
                _status="success"
                log "INFO" "✅ 编排器部署副本已是本轮代码版本（blob $(printf '%s' "${_json}" | jq -r '(.candidate_blob // "?") | .[0:8]')）"
                ;;
            "")
                _json='{"outcome": "no_record"}'
                log "ERROR" "🚨 编排器自动部署没有结果记录（退出码 ${_rc}，124 = 超时）——部署副本状态未确认；本轮扫描照常"
                ;;
            *)
                log "ERROR" "🚨 编排器自动部署未成功（${_outcome}）：$(printf '%s' "${_json}" | jq -r '((.detail // "") | tostring) + " " + ((.gate_failures // []) | map(tostring) | join("；")) | .[0:300]')——部署副本保持原样；本轮扫描照常"
                ;;
        esac
    fi
    case "${_outcome}" in
        deployed|already_current) ;;
        *) printf '%s\n' "${_json}" > "${_rec}" 2>/dev/null || log "WARN" "⚠️ 编排器部署结局写不进 ${_rec}（一致性守卫会按无记录判红）" ;;
    esac
    _dur=$(( $(date +%s) - _t0 ))
    _new="$(printf '%s' "${STEPS_RESULT}" | jq -c --arg s "${_status}" --argjson d "${_json}" --argjson rc "${_rc}" --argjson dur "${_dur}" \
        '. + {"orchestrator_deploy": ($d + {"status": $s, "rc": $rc, "duration_seconds": $dur})}' 2>/dev/null)"
    if [ -n "${_new}" ]; then
        STEPS_RESULT="${_new}"
    else
        log "WARN" "⚠️ 编排器自动部署结局没并进 steps_result（jq 合并失败）：status=${_status}"
    fi
}
_orchestrator_autodeploy

# v0.45.546：原 Step 1（data_fetcher.py：写死的 NVDA/VKTX/TSLA 三只的 Yahoo / SEC / Google Trends / SeekingAlpha 指标
# → realtime_metrics.json + cache/）已删除。蜂群不读它；两个读者都改了源：Slack 日报的价格兜底 / 5 日涨跌改读 .swarm_results（该日报 v0.45.571 已删），
# Step 3 兜底（generate_ml_report.main）不再读 realtime_metrics.json（直接走蜂群缓存 → fetch_stock_data）。
#
# ⚠️ STEP1_START 必须保留：它是**主流程起点**——write_status 的 total_duration_seconds 与收尾的 TOTAL_DURATION 都拿它减；
# 本脚本 `set -u`，变量没定义 ⇒ 写状态时 "unbound variable" 直接退出（status.json 与其后各步全没了）。名字沿用旧的，
# 免得改动那两处与以它为位置锚点的测试。守卫 tests/test_step1_data_fetcher_retired.py::test_pipeline_start_is_defined_before_use。
STEP1_START=$(date +%s)

# ================================================================
# DB 备份：在蜂群分析前备份 pheromone.db（sqlite 在线备份 + 有下限的轮转）
# ================================================================
# v0.45.233（数据根迁移阶段 0.2）：cp → $PYTHON3 + sqlite 在线备份 API。旧写法三处毛病（2026-09-14 实测）：
#   1. launchd 下 bash 的 cp 被 TCC 拒（Operation not permitted）：09-09/10/11 连败，
#      v0.45.171 记 08-26 起 15 次仅 1 次成功。$PYTHON3 有权限——扫描本身就靠它写这个库。
#   2. pheromone.db 是 WAL 模式，cp 主文件会漏掉 -wal 里未回写的页
#      （09-14 实测：只拷主文件得到的 agent_memory 与真库内容不同，行数却相同——不对内容根本看不出来）。
#   3. `find -name "pheromone_*.db" -mtime +7 -delete` 不看备份成败；模式还会吞掉人工留存的
#      pheromone_pre_*.db（08-25/26/27 三份只剩孤儿 -wal/-shm）；而 launchd 下 bash 枚举不了本目录，
#      这条清理实际只在手工运行时生效——手工跑一次就可能把仅存的好备份清光。
# 现在：
#   - 源库只读打开：WAL 且有 -wal → mode=ro；WAL 但没有 -wal → mode=ro&immutable=1
#     （此时光 mode=ro 会在生产目录新建 -wal/-shm 且删不掉）；备份写 .partial，
#     integrity_check=ok 且逐表行数与同一读事务一致才改名为正式文件，并转 journal_mode=DELETE（单文件自洽）。
#   - 清理只在当日备份成功后才跑，只动 pheromone_YYYY-MM-DD.db（不碰 pheromone_pre_*），
#     删「超过 DB_BACKUP_KEEP_DAYS 天」的，但无论多旧都保留最新 DB_BACKUP_KEEP_MIN 份。
#   - 结局进日志 + status.json 的 steps_result.db_backup。只记录、不升级 OVERALL_STATUS、
#     不触发 Slack（CLAUDE.md「Slack 通知精简规则」：Bot 不发扫描类消息）。
#   - 整段不用 bash 碰本目录（连 [ -f ] 都交给 Python），避开 TCC。
#   - Python 走 heredoc 重定向到临时文件，**不要**改成 "$(... <<'EOF' ...)"：
#     /bin/bash 是 3.2.57，命令替换里的 heredoc 遇到括号/引号会解析错。
# >>> DB_BACKUP_BEGIN（测试按这两行标记抽取本段实跑，改动时保留标记）
DB_FILE="$DATA_DIR/pheromone.db"
BACKUP_DIR="$DATA_DIR/db_backups"
DB_BACKUP_KEEP_DAYS=7
DB_BACKUP_KEEP_MIN=7
_bk_tmp="$(mktemp -t alpha_hive_dbbackup.XXXXXX 2>/dev/null || echo "/tmp/alpha_hive_dbbackup.$$")"
"$PYTHON3" - "$DB_FILE" "$BACKUP_DIR" "$DATE_STR" "$DB_BACKUP_KEEP_DAYS" "$DB_BACKUP_KEEP_MIN" > "$_bk_tmp" 2>&1 <<'PY_DB_BACKUP'
import datetime as dt, os, re, sqlite3, sys, time
from pathlib import Path
from urllib.parse import quote

src, bdir, date_str = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
keep_days, keep_min = int(sys.argv[4]), int(sys.argv[5])


def fail(msg):
    print("FAIL|" + msg.replace("\n", " "))
    sys.exit(1)


t0 = time.time()
try:
    with open(src, "rb") as f:
        hdr = f.read(100)
except FileNotFoundError:
    fail("源库不存在：%s" % src)
except OSError as e:
    fail("读源库失败（TCC？）：%r" % e)
if hdr[:16] != b"SQLite format 3\x00":
    fail("源文件不是 SQLite：%s" % src)
if os.path.exists(src + "-journal"):
    fail("源库存在 hot journal（-journal），只读连接无法回滚，未备份")
if hdr[18] == 2 and not os.path.exists(src + "-wal"):
    uri, how = "file:%s?mode=ro&immutable=1" % quote(src), "immutable"
else:
    uri, how = "file:%s?mode=ro" % quote(src), "ro"
st0 = os.stat(src)

try:
    bdir.mkdir(parents=True, exist_ok=True)
except OSError as e:
    fail("建备份目录失败：%r" % e)
dst = bdir / ("pheromone_%s.db" % date_str)
tmp = bdir / (".pheromone_%s.db.partial" % date_str)


def table_counts(conn):
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {n: conn.execute('SELECT COUNT(*) FROM "%s"' % n.replace('"', '""')).fetchone()[0] for n in names}


try:
    if tmp.exists():
        tmp.unlink()
    s = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=60)
    try:
        s.execute("BEGIN")                       # 计数与备份看同一个读快照
        src_counts = table_counts(s)
        d = sqlite3.connect(str(tmp), isolation_level=None)
        try:
            s.backup(d)
            s.execute("COMMIT")
            d.execute("PRAGMA journal_mode=DELETE")
            integrity = [r[0] for r in d.execute("PRAGMA integrity_check").fetchall()]
            dst_counts = table_counts(d)
        finally:
            d.close()
    finally:
        s.close()
    if integrity != ["ok"]:
        raise RuntimeError("备份库 integrity_check 不是 ok：%s" % integrity[:3])
    if src_counts != dst_counts:
        raise RuntimeError("逐表行数不一致：%s" % {k: (src_counts.get(k), dst_counts.get(k))
                                                  for k in set(src_counts) | set(dst_counts)
                                                  if src_counts.get(k) != dst_counts.get(k)})
    if how == "immutable":
        st1 = os.stat(src)
        if (st1.st_size, st1.st_mtime_ns) != (st0.st_size, st0.st_mtime_ns) or os.path.exists(src + "-wal"):
            raise RuntimeError("immutable 读期间源库被写（有并发写者），备份作废")
    os.replace(tmp, dst)
except Exception as e:  # noqa: BLE001 —— 任何失败都要带原因出去，且不许轮转
    try:
        tmp.unlink()
    except OSError:
        pass
    fail("%s: %s" % (type(e).__name__, e))

print("OK|%s|%d bytes|%d tables|%d rows|open=%s|%.1fs" % (
    dst.name, dst.stat().st_size, len(dst_counts), sum(dst_counts.values()), how, time.time() - t0))

# 轮转：只到这里（当日备份已成功落盘）才会执行
try:
    today = dt.date.fromisoformat(date_str)
    daily = []
    for p in bdir.iterdir():
        m = re.fullmatch(r"pheromone_(\d{4}-\d{2}-\d{2})\.db", p.name)
        if m:
            try:
                daily.append((dt.date.fromisoformat(m.group(1)), p))
            except ValueError:
                pass
    daily.sort(reverse=True)
    pruned = 0
    for day, p in daily[keep_min:]:
        if (today - day).days > keep_days:
            for q in (p, Path(str(p) + "-wal"), Path(str(p) + "-shm")):
                if q.exists():
                    q.unlink()
            pruned += 1
            print("PRUNED|%s" % p.name)
    print("KEPT|%d" % (len(daily) - pruned))
except Exception as e:  # noqa: BLE001
    print("PRUNE_FAIL|%s: %s" % (type(e).__name__, e))
PY_DB_BACKUP
_bk_rc=$?
_bk_out="$(cat "$_bk_tmp" 2>/dev/null)"
rm -f "$_bk_tmp"
_bk_ok="$(printf '%s\n' "$_bk_out" | grep '^OK|' | head -1)"
if [ "$_bk_rc" -eq 0 ] && [ -n "$_bk_ok" ]; then
    _bk_pruned="$(printf '%s\n' "$_bk_out" | grep '^PRUNED|' | cut -d'|' -f2 | tr '\n' ' ')"
    _bk_kept="$(printf '%s\n' "$_bk_out" | grep '^KEPT|' | cut -d'|' -f2)"
    log "INFO" "💾 数据库已备份（sqlite 在线备份）→ db_backups/$(printf '%s' "${_bk_ok#OK|}" | tr '|' ' ')"
    log "INFO" "   轮转：保留 ${_bk_kept:-?} 份日备份；清理 ${_bk_pruned:-无}"
    _bk_prune_fail="$(printf '%s\n' "$_bk_out" | grep '^PRUNE_FAIL|' | cut -d'|' -f2-)"
    [ -n "$_bk_prune_fail" ] && log "WARN" "   旧备份清理失败（当日备份不受影响）：$_bk_prune_fail"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --arg detail "${_bk_ok#OK|}" --arg pruned "$_bk_pruned" --arg prune_fail "$_bk_prune_fail" \
        '. + {"db_backup": {"status": "success", "detail": $detail, "pruned": $pruned, "prune_error": $prune_fail}}')
else
    _bk_reason="$(printf '%s\n' "$_bk_out" | grep '^FAIL|' | head -1 | cut -d'|' -f2-)"
    [ -z "$_bk_reason" ] && _bk_reason="$(printf '%s\n' "$_bk_out" | tail -3 | tr '\n' ' ')"
    log "WARN" "数据库备份失败（退出码 ${_bk_rc}），本轮未清理任何旧备份：${_bk_reason:-无输出}"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --arg reason "${_bk_reason:-无输出}" --argjson rc "$_bk_rc" \
        '. + {"db_backup": {"status": "failed", "rc": $rc, "reason": $reason}}')
fi
unset _bk_tmp _bk_rc _bk_out _bk_ok _bk_pruned _bk_kept _bk_prune_fail _bk_reason
# <<< DB_BACKUP_END

# ================================================================
# 数据迁移（v0.45.419，数据根迁移阶段 7「单一写入方」）
# ================================================================
# 生产数据的修复 = 编号、幂等的迁移脚本（data_migrations/versions/NNNN_*.py），在**代码同步之后、扫描之前**
# 执行（本段在 production_sync 与 DB 备份之后、Step 2 之前）。运行器自己再做一次在线备份（有待办才做）、
# 校验已应用文件未被改、逐个应用并在 $ALPHA_HIVE_HOME/migrations_state/applied.jsonl 追加记录。
# 结局进 steps_result.data_migrations；任何非 ok ⇒ status=failed ⇒ alert_manager 既有 P1「步骤失败」。
# 不升级 OVERALL_STATUS、不中断扫描（同 db_backup / orchestrator_deploy 先例）——但红是看得见的。
# ⚠️ 记录文件先删后写：旧记录不能被当成本轮结果。run_step --timeout 同样要重定向到文件，不放命令替换里。
# 守卫：tests/test_data_migrations.py（抽出本函数在 /bin/bash 下真跑）。
_data_migrations_step() {
    local _rec="${LOGDIR}/data_migrations.json" _rc=0 _json="" _outcome="" _status="failed" _new="" _t0 _dur=0
    _t0=$(date +%s)
    rm -f "${_rec}"
    # 「脚本在不在」按文件判，不按退出码：run_step 的哨兵 2 与 argparse 错误 / 工具自己的 2 撞码
    # （同 _orchestrator_autodeploy 的纪律）。文件在而没有记录 ⇒ no_record ⇒ 红。
    if [ ! -f "${PROJECT_DIR}/run_data_migrations.py" ]; then
        _rc=2
    else
        run_step --timeout 120 "${PROJECT_DIR}/run_data_migrations.py" --out "${_rec}" >> "${LOGFILE}" 2>&1
        _rc=$?
    fi
    _json="$(jq -c 'select(type == "object" and (.status | type) == "string")' "${_rec}" 2>/dev/null)"
    _outcome="$(printf '%s' "${_json}" | jq -r '.status' 2>/dev/null)"
    case "${_outcome}" in
        ok)
            _status="success"
            log "INFO" "✅ 数据迁移：已应用 $(printf '%s' "${_json}" | jq -r '(.applied | length)') 个，待办 $(printf '%s' "${_json}" | jq -r '.n_pending') 个"
            ;;
        "")
            if [ ! -f "${PROJECT_DIR}/run_data_migrations.py" ]; then
                _status="skipped"
                _json='{"status": "tool_missing"}'
                log "WARN" "⏭️ 数据迁移跳过：生产 checkout 里没有 run_data_migrations.py（本版尚未进生产）"
            else
                _json='{"status": "no_record"}'
                log "ERROR" "🚨 数据迁移没有结果记录（退出码 ${_rc}，124 = 超时）——迁移状态未确认；本轮扫描照常"
            fi
            ;;
        *)
            log "ERROR" "🚨 数据迁移未成功（${_outcome}）：$(printf '%s' "${_json}" | jq -r '.error // ""') —— 本轮扫描照常，见 ${_rec}"
            ;;
    esac
    _dur=$(( $(date +%s) - _t0 ))
    _new="$(printf '%s' "${STEPS_RESULT}" | jq -c --arg s "${_status}" --argjson d "${_json}" --argjson dur "${_dur}" \
        '. + {"data_migrations": ($d + {"status": $s, "outcome": ($d.status // "unknown"), "duration_seconds": $dur})}' 2>/dev/null)"
    if [ -n "${_new}" ]; then
        STEPS_RESULT="${_new}"
    else
        log "WARN" "⚠️ 数据迁移结局没并进 steps_result（jq 合并失败）：status=${_status}"
    fi
}
_data_migrations_step

# ================================================================
# Step 2: Alpha Hive 蜂群分析（规则引擎，永远 --no-llm）
# ================================================================
log "INFO" ""
log "INFO" "【Step 2/5】蜂群分析 - 启动"

TICKERS_ARG="${TICKERS[*]}"
log "INFO" "   标的列表：${TICKERS_ARG}"

# ── LLM 模式：编排器永远 --no-llm ──
# v0.45.510：去掉扫描前 Slack 确认（pre_scan_notify.py）。每天由 launchd 自己跑，Slack Webhook 早已 404、
# 没人在回复，这一步只是每天空等 10 分钟再退回 --no-llm（09-23 / 10-15 日志可见）。
# ⚠️ 这不是「默认关闭 LLM」，是**编排器里不再有任何路径能打开它**：要跑 LLM 扫描只能由人在终端显式
# `--use-llm`，并先按用户级约定说明费用、等明确批准（~/.claude/CLAUDE.md「花钱前必须先问」）。
# ⚠️ 去掉它**不会**让 Step 2 的 3600s 预算变宽：STEP2_START / run_step --timeout 都在原先那 10 分钟之后才开始，
# 预算从来不含这段等待；它只是让扫描提前 10 分钟开始（14:10 → 14:00）。
LLM_FLAG="--no-llm"

log "INFO" "   LLM 模式：$LLM_FLAG"
STEP2_START=$(date +%s)

# ── Step 2 超时预算：按标的数计算，不写死 ──
# v0.45.89：原来规则模式写死 1800s（30min），2026-08-31 实测 30 只跑到
# 20/30 就被杀（RC=124）。根因不是网络故障而是节拍变了：v0.45.56/61/66
# 把 429 限流治好之后，每只票**真的会等 CBOE 全链 OI 回来**（15~19 个
# 到期日），实测 20 只 / 1800s = 90s/只；而在限流时代，429 是秒回的拒绝，
# 同样 30 只只要 26 分钟——「修好之后反而变慢」。
# 写死的常数还有第二个问题：WATCHLIST 是会变的（config.WATCHLIST 是唯一
# 真相），名单一加票，常数就再次悄悄过期。故改为按只数算。
# 取 120s/只（实测 90s 上留 33% 余量）；下限沿用原值，保证小名单不缩水。
#
# v0.45.518：120 → 180s/只（30 只 3600 → 5400s）。依据（2026-10-16 取 22 个扫描日）：正常日中位 ≈2080s（并行段 564 + 顺序段 1268 +
# 收尾 249），但 09-21 / 09-23 两天撞线被杀、**整天丢失**（超时 = 全有或全无，且没有同日重试；T+7 观测永久缺口），
# 10-12 余量仅 13%。09-23 是 CBOE 陈旧级联：顺序段 ≈127s/只（正常 ≈42），外推 30 只需 ≈4900s——5400s 刚好放得下；
# 正常日余量仍 ≈60%。代价：真卡死的运行晚 30 分钟才被判超时。
# ⚠️ v0.45.569 起**余量会触发告警**：alert_manager 读 status.json 的 step2_budget，Step 2 用掉预算的比例 ≥ `alert_manager.STEP2_BUDGET_USED_P1` ⇒ P1
# 「性能异常」。告警线是预算的比例 ⇒ 改这里的系数，告警线跟着动；调低到让告警线贴近正常日会让
# tests/test_alert_step2_budget.py 红（要求正常日离告警线 ≥1.25 倍），届时连同 STEP2_BUDGET_USED_P1 一起重新标定。
# ⚠️ **预算不可超过信息素板的墙钟过期线** `PheromoneBoard.ENTRY_MAX_AGE_S`（v0.45.518 同版放宽到 10800s）：
# 超过它，后半段标的的 Guard / Bear 会静默读不到前面蜂的结论。两者的关系由 tests/test_pheromone_expiry_exceeds_scan_budget.py 焊住。
TICKER_COUNT=$(echo "$TICKERS_ARG" | wc -w | tr -d ' ')
[ "${TICKER_COUNT:-0}" -gt 0 ] 2>/dev/null || TICKER_COUNT=30   # 兜底：算不出就按满编
STEP2_TIMEOUT=$(( TICKER_COUNT * 180 ))
[ "$STEP2_TIMEOUT" -lt 1800 ] && STEP2_TIMEOUT=1800
log "INFO" "   超时限制：${STEP2_TIMEOUT}s（${TICKER_COUNT} 只 × 180s/只，下限 1800s）"

# v0.45.504：输入闸。扫描预取后多数标的取不到可用现价 ⇒ Python 侧什么都不写（预测 / 归档 / 快照 / 账本 / 日报 / 网站）、
# 退出码 4（`alpha_hive_daily_report.PRICE_GATE_EXIT`）。这里等一会儿、重新定出站方式（代理可能已恢复）再试；
# 仍被拒 ⇒ 不写 .swarm_results ⇒ 下面的完整性闸判「零产出」⇒ status=failed ⇒ alert_manager CRITICAL，补跑闸照样放行。
# 2026-10-12：30/30 现价 0 照样落库、发布、status=success——这一段就是为它加的。
STEP2_GATE_RC=4
STEP2_GATE_RETRIES="${ALPHA_HIVE_STEP2_GATE_RETRIES:-2}"
STEP2_GATE_WAIT="${ALPHA_HIVE_STEP2_GATE_WAIT:-600}"
STEP2_ATTEMPT=1
while :; do
    run_step --timeout $STEP2_TIMEOUT "$PROJECT_DIR/alpha_hive_daily_report.py" --swarm $LLM_FLAG --tickers $TICKERS_ARG >> "$LOGFILE" 2>&1
    STEP2_RC=$?
    [ "$STEP2_RC" -ne "$STEP2_GATE_RC" ] && break
    _gate_detail=$("$PYTHON3" -c '
import json, sys
try:
    g = (json.load(open(sys.argv[1])).get("extra") or {}).get("price_gate") or {}
    print("%s/%s 只取不到现价（阈值 %s）" % (g.get("unavailable", "?"), g.get("total", "?"), g.get("max_unavailable_ratio", "?")))
except Exception as e:
    print("明细读不出（%s）" % type(e).__name__)
' "${DATA_DIR}/logs/scan_timing.json" 2>/dev/null)
    log "ERROR" "🛑 Step 2 输入闸拒绝（第 ${STEP2_ATTEMPT} 次）：${_gate_detail} —— 未写任何预测 / 归档 / 快照 / 账本，未发布"
    if [ "$STEP2_ATTEMPT" -gt "$STEP2_GATE_RETRIES" ]; then
        log "ERROR" "   已重试 ${STEP2_GATE_RETRIES} 次仍被拒 ⇒ 本轮按零产出处理（补跑闸放行：下次开机 / 下一个定时点会再跑）"
        break
    fi
    log "WARN" "   ${STEP2_GATE_WAIT}s 后重新探活代理并重跑 Step 2（第 $((STEP2_ATTEMPT + 1)) 次）"
    sleep "$STEP2_GATE_WAIT"
    _configure_outbound
    unset _proxy_ok
    STEP2_ATTEMPT=$((STEP2_ATTEMPT + 1))
    STEP2_START=$(date +%s)   # 解释器按最后一次的开跑时刻认 scan_timing
done
unset _gate_detail
STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step2_price_gate\": {\"attempts\": ${STEP2_ATTEMPT}, \"refused\": $([ "$STEP2_RC" -eq "$STEP2_GATE_RC" ] && echo true || echo false)}}")
STEP2_END=$(date +%s)
STEP2_DURATION=$((STEP2_END - STEP2_START))
# B：日志与 step2_hive_analysis 片段由 orchestrator_steps.py 判（rc=1 且主流程确实跑完 ⇒ success_with_warning）。
# OVERALL_STATUS 仍只看退出码，与 B 之前逐支相同（124 / 2 / 其余含 1 ⇒ partial）；解释器的 status/level 不参与。
# --data-dir 必须是 DATA_DIR（日报 / .swarm_results / logs/scan_timing.json 都在那），不是 REPORTDIR。
_apply_step_interp 2 step2_hive_analysis "${STEP2_RC}" "${STEP2_DURATION}" "" \
    --run-start "${STEP2_START}" --timeout-seconds "${STEP2_TIMEOUT}" --data-dir "${DATA_DIR}"
STEP2_STATUS="${_SI_STATUS:-}"   # 立刻取：下一次 _apply_step_interp（Step 4）会覆盖 _SI_STATUS
                                 # `:-`：B1（helper + _SI_STATUS）被单独撤掉时这里不因 set -u 中断扫描（回滚顺序仍是先撤 B2）
if [ "${STEP2_RC}" -ne 0 ]; then
    set_status partial
fi
# ── v0.45.118 预算余量可见化（v0.45.569 起由 alert_manager 判定：用掉比例 ≥ STEP2_BUDGET_USED_P1 ⇒ P1，读 status.json 的 step2_budget）──
# 08-26→09-04 Step 2 从 749s 涨到 3342s、中间被杀两次，全程没有一行日志
# 说"离预算还剩多少"。09-04 实际余量 258s（7%），而没人知道。
if [ "${STEP2_TIMEOUT:-0}" -gt 0 ]; then
    STEP2_HEADROOM=$(( STEP2_TIMEOUT - STEP2_DURATION ))
    STEP2_HEADROOM_PCT=$(( STEP2_HEADROOM * 100 / STEP2_TIMEOUT ))
    log "INFO" "   Step 2 预算余量：${STEP2_HEADROOM}s / ${STEP2_TIMEOUT}s（${STEP2_HEADROOM_PCT}%）"
fi
# ── v0.45.4 标的完整性闸：「一只都不能丢」──
# 此前唯一的数量提示是 Step 3 那行 "扫描 ${#TICKERS[@]} 只"，取自**配置数组长度**，
# 从不与实际产出比对。于是 2026-08-12 丢 7 只、08-13 丢 4 只、08-25 丢 2 只
# （COST/DE 撞 AST SystemError 被 except 吞掉），全程打印「✅ 所有步骤成功」。
SWARM_JSON="$DATA_DIR/.swarm_results_${DATE_STR}.json"
if [ -f "$SWARM_JSON" ]; then
    # v0.45.15: 读失败返回 -1 而不是 0——0 会被下面当成「30 只全丢」误报，
    # 把「无法判定」渲染成一个具体且极端的结论，正是本项目要根除的形状。
    ACTUAL_COUNT=$("$PYTHON3" -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "$SWARM_JSON" 2>/dev/null || echo -1)
    INTENDED_COUNT=${#TICKERS[@]}
    if [ "$ACTUAL_COUNT" -lt 0 ]; then
        log "ERROR" "🚨 标的完整性无法判定：$SWARM_JSON 读取/解析失败（非空文件但 JSON 损坏？）"
        set_status partial
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"ticker_completeness\": {\"status\": \"unknown\", \"reason\": \"unreadable\"}}")
    elif [ "$ACTUAL_COUNT" -eq 0 ]; then
        # v0.45.66：文件在、JSON 合法、但一只标的都没有。
        # 这不是「部分丢失」，是零产出 —— 与文件不存在同级，故 failed 而非 partial。
        # 必须排在 `-lt INTENDED_COUNT` 之前：0 也满足那个条件，会被吞成「丢失」。
        log "ERROR" "🚨 本轮零产出：$SWARM_JSON 存在但含 0 只标的"
        log "ERROR" "   ⇒ 网站不会更新、日报不会生成、T+7 观测永久缺这一天"
        set_status failed
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"ticker_completeness\": {\"status\": \"failed\", \"count\": 0}}")
    elif [ "$ACTUAL_COUNT" -lt "$INTENDED_COUNT" ]; then
        DROPPED=$("$PYTHON3" -c "
import json,sys
have=set(json.load(open(sys.argv[1])))
print(' '.join(t for t in sys.argv[2:] if t not in have))
" "$SWARM_JSON" "${TICKERS[@]}" 2>/dev/null)
        log "ERROR" "🚨 标的丢失：打算扫 ${INTENDED_COUNT} 只，实际产出 ${ACTUAL_COUNT} 只，缺：${DROPPED}"
        log "ERROR" "   Python 侧已重试 3 轮仍未补齐。查日志里带调用栈的『并行分析失败』定位。"
        set_status partial
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"ticker_completeness\": {\"status\": \"incomplete\", \"intended\": $INTENDED_COUNT, \"actual\": $ACTUAL_COUNT}}")
    else
        log "INFO" "✅ 标的完整性：${ACTUAL_COUNT}/${INTENDED_COUNT} 全部产出"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"ticker_completeness\": {\"status\": \"complete\", \"count\": $ACTUAL_COUNT}}")
    fi
else
    # v0.45.66：原为 partial。文件根本不存在 = 本轮什么都没产出，
    # 与"丢了几只"不是一个量级 —— 升级为 failed，接上 alert_manager 的
    # CRITICAL P0 路径（该分支入库以来从未触发过，因为编排器只写 success/partial）。
    log "ERROR" "🚨 本轮零产出：$SWARM_JSON 不存在"
    log "ERROR" "   ⇒ 网站不会更新、日报不会生成、T+7 观测永久缺这一天"
    set_status failed
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"ticker_completeness\": {\"status\": \"failed\", \"reason\": \"file_missing\"}}")
fi

# ================================================================
# Step 3: ML 增强报告生成
# v0.41.9: 只补跑 Step 2 内部（_generate_ml_reports）未能生成的标的。
# generate_ml_report.py 对同一批标的做的是完全相同的 CBOE/yfinance 抓取，
# 全量重跑等于把当天的调用量直接翻倍——2026-07-23 深夜限流连锁崩溃
# （10/10 标的 ML 报告在 Step 2 和 Step 3 里同时失败）即因此触发。
# ================================================================
log "INFO" ""
log "INFO" "【Step 3/5】ML 增强报告 - 启动"
STEP3_START=$(date +%s)

# v0.42.9: Step 2 的 _generate_ml_reports 已限流到分数最高的 N 只
# （ALPHA_HIVE_ML_REPORT_MAX，默认 12）。标的池扩到 30 后，若这里仍按
# **全部 30 只**判"缺失"，会把剩下 18 只在 Step 3 补跑一遍，
# 限流被完全抵消、调用量反而更高。
# 正确语义：Step 3 只补跑"Step 2 本该生成却失败"的，即上限之内的那些。
# 判据改为：已生成数 < 上限 且 该标的排在上限之内。
# 由于无法在 shell 里知道分数排序，这里改用「已生成数是否达到上限」来判断：
# 达到上限即视为 Step 2 正常完成，不补跑。
ML_CAP="${ALPHA_HIVE_ML_REPORT_MAX:-12}"
# v0.45.95：原来这里是 `ls "$PROJECT_DIR"/alpha-hive-*-...html | wc -l`，
# 在 launchd 下**恒为 0** —— 8/27 起每一次运行都打「已生成 0 / 预期 12」，
# 于是 Step 3 天天为另外 12 只补跑一遍，把上面注释里那个 ML_CAP 限流
# 直接翻倍（正是 line 594 记的 2026-07-23 限流连锁崩溃的成因）。
# 根因不是日期也不是路径：macOS TCC 对 ~/Desktop 允许 stat、拒绝 readdir。
# bash 展开 glob 需要 readdir → 无匹配 → ls 收到字面量而报错 →
# `2>/dev/null` 吞掉 → wc 数 0。**报错被静默，计数看起来像个合法的 0。**
# 而同一段里 line 619 的 `[ -f 精确路径 ]` 只需 stat，一直是准的
# （它每次都正确跳过了 Step 2 已生成的那些标的）。故统一改用该机制。
GENERATED_COUNT=0
for _t in "${TICKERS[@]}"; do
    if [ -f "$DATA_DIR/alpha-hive-${_t}-ml-enhanced-${DATE_STR}.html" ]; then
        GENERATED_COUNT=$(( GENERATED_COUNT + 1 ))
    fi
done
EXPECTED_ML=$(( ${#TICKERS[@]} < ML_CAP ? ${#TICKERS[@]} : ML_CAP ))

MISSING_TICKERS=""
if [ "$GENERATED_COUNT" -lt "$EXPECTED_ML" ]; then
    # 确实少生成了——只补跑没有 HTML 的，且总数不超过上限
    NEED=$(( EXPECTED_ML - GENERATED_COUNT ))
    for t in "${TICKERS[@]}"; do
        if [ "$NEED" -le 0 ]; then break; fi
        if [ ! -f "$DATA_DIR/alpha-hive-${t}-ml-enhanced-${DATE_STR}.html" ]; then
            MISSING_TICKERS="$MISSING_TICKERS $t"
            NEED=$(( NEED - 1 ))
        fi
    done
fi
MISSING_TICKERS=$(echo "$MISSING_TICKERS" | xargs)
log "INFO" "   ML 报告：已生成 ${GENERATED_COUNT} / 预期 ${EXPECTED_ML}（扫描 ${#TICKERS[@]} 只，上限 ${ML_CAP}）"

if [ -z "$MISSING_TICKERS" ]; then
    log "INFO" "⏭️  Step 3 跳过（ML 报告已达上限，无需补跑）"
    STEP3_END=$(date +%s)
    STEP3_DURATION=$((STEP3_END - STEP3_START))
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step3_ml_report\": {\"status\": \"skipped\", \"reason\": \"already_generated_by_step2\"}}")
else
    log "INFO" "   Step 2 缺失以下标的的 ML 报告，仅为这些补跑：$MISSING_TICKERS"
    # v0.45.95：日期翻篇就别补了。
    # generate_ml_report.py 用 pdt_today() 取日期、不接受 --date，产出的
    # 文件名是**此刻**的日期而不是本轮的 DATE_STR。当天跑两者相同；但
    # 2026-09-02 那次机器中途没电休眠 9 小时，Step 3 跑到了次日 00:04，
    # 于是补出 12 份标着 2026-09-03 的报告 —— 一个市场还没开盘的日期，
    # 而且 swarm_results 全空（按 9/3 找扫描结果，自然找不到）。
    # 错标日期的报告比缺报告更坏：它会让读者以为那天已有数据。
    _NOW_DATE=$(date +%Y-%m-%d)
    if [ "$_NOW_DATE" != "$DATE_STR" ]; then
        log "WARN" "⏭️  Step 3 跳过：本轮口径 ${DATE_STR}，但现在已是 $_NOW_DATE"
        log "WARN" "   generate_ml_report.py 按当前日期命名，此时补跑会产出错标日期的报告"
        # 用专属退出码 3 交给下面统一处理。**不要在这里设 RC=0** ——
        # 下面 `if [ $STEP3_RC -eq 0 ]` 会打「✅ Step 3 成功」并把这里写的
        # skipped 覆盖成 success，又是一个假标签。
        STEP3_RC=3
    else
    _STEP3_MARK="$(_step_marker)"
    run_step --timeout 600 "$PROJECT_DIR/generate_ml_report.py" --tickers $MISSING_TICKERS >> "$LOGFILE" 2>&1
    STEP3_RC=$?
    fi
    STEP3_END=$(date +%s)
    STEP3_DURATION=$((STEP3_END - STEP3_START))
    # 后置条件（v0.45.543）：要它补的每一只都得有本轮写出的 ML HTML（文件名同上面的「已生成」判据）。
    # no_output 同 rc≠0 支：整体 partial。跨日跳过（rc=3）不归它管。bash 3.2 + set -u：空数组展开会报未定义，用 ${A[@]+…} 写法。
    _STEP3_OUTPUTS=()
    for _t in $MISSING_TICKERS; do
        _STEP3_OUTPUTS+=("$DATA_DIR/alpha-hive-${_t}-ml-enhanced-${DATE_STR}.html")
    done
    if _no_output step3_ml_report "$STEP3_RC" "$STEP3_DURATION" "${_STEP3_MARK:-}" ${_STEP3_OUTPUTS[@]+"${_STEP3_OUTPUTS[@]}"}; then
        set_status partial
    elif [ $STEP3_RC -eq 3 ]; then
        # v0.45.95：跨日跳过。不计入 OVERALL_STATUS —— 这是主动的正确选择，
        # 不是失败；但也绝不能标成 success。
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step3_ml_report\": {\"status\": \"skipped\", \"reason\": \"date_rolled_over\", \"run_date\": \"$DATE_STR\", \"now\": \"$_NOW_DATE\"}}")
    elif [ $STEP3_RC -eq 0 ]; then
        log "INFO" "✅ Step 3 成功（耗时 ${STEP3_DURATION}s）"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step3_ml_report\": {\"status\": \"success\", \"duration_seconds\": $STEP3_DURATION}}")
    elif [ $STEP3_RC -eq 124 ]; then
        log "ERROR" "⏰ Step 3 超时（>600s），继续进行"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step3_ml_report\": {\"status\": \"timeout\", \"duration_seconds\": $STEP3_DURATION}}")
        set_status partial
    elif [ $STEP3_RC -eq 2 ]; then
        log "WARN" "⏭️  Step 3 跳过（脚本不存在）"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step3_ml_report\": {\"status\": \"skipped\"}}")
    else
        log "WARN" "⚠️ Step 3 失败，但继续进行（耗时 ${STEP3_DURATION}s）"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step3_ml_report\": {\"status\": \"failed\", \"duration_seconds\": $STEP3_DURATION}}")
        set_status partial
    fi
fi

# ================================================================
# Step 4/5: 仪表板与部署的产出确认
#
# v0.45.316：这里原先 `run_step` 两个**从未存在**的脚本（update_dashboard.py /
# auto_deploy.py），靠 run_step 的 rc=2（脚本不存在）走进下面的判断，并且每天
# 多打两行「脚本不存在，跳过」的 WARN。仪表板与部署都在 Step 2 pipeline 内完成，
# 真正有用的只有 v0.45.66 加的那层判断：Step 2 没跑完 ⇒ 本轮网站不会更新。
# 现直接判 STEP2_RC。status.json 里 step4_dashboard / step5_github_deploy 的取值
# 与原 rc=2 分支逐字相同（Step 6 告警照旧读它们）；ERROR 日志只去掉了
# 「xxx.py 不存在」那半句，其余同原文。
#
# B2（v0.45.386）：Step 4 改经 _apply_step_interp（判据在 orchestrator_steps.py，允许集合只放行
#   B 之前的取值 + rc=1 跑完那一处）；Step 5 降级支读 Step 2 调用点存下的 STEP2_STATUS：
#   success_with_warning（rc=1 但主流程跑完、部署已做）与 rc=0 同一支，不再报「本轮网站不会更新」。
#
# v0.45.351：Step 5 改判 gh-pages 部署的**实际结局**，不再只看 Step 2 退出码。
#   旧逻辑 RC=0 ⇒ skipped_builtin，从不核网站是否真更新了：推送失败（2026-09-25 断网，
#   还被重试捷径判成「部署成功」）在 RC=0 的日子里恒为零告警。RC≠0 ⇒「本轮网站不会更新」
#   也不一定对：09-24 的 RC=1 是 ML 常数闸，部署其实成功了。
#   判据在仓库里（report_deployer.gh_pages_step_status，有测试），这里只调用 + 映射：
#   读 $DATA_DIR/logs/.gh_pages_deploy_log.jsonl 里 Step 2 启动之后的最后一条。
#   不经 scan_timing → status.json 那条 jq 合并（09-14~09-25 每个扫描日都没生效）。
#   helper 不可用（生产代码早于 v0.45.351 / 输出不是合法 JSON）⇒ 退回旧逻辑并 WARN「未核实」。
#   守卫：tests/test_orchestrator_step5_gh_pages.py（抽出本函数真跑）。
#   回滚 = 用 alpha-hive-orchestrator.sh.bak-20260928_pre-v0.45.351 覆盖本文件。
# ================================================================
_step5_gh_pages_verdict() {
    local _json=""
    if [ -f "${PROJECT_DIR}/report_deployer.py" ]; then
        _json=$("$PYTHON3" "${PROJECT_DIR}/report_deployer.py" --gh-pages-step-status --since "${STEP2_START}" 2>>"$LOGFILE" | tail -n 1)
    fi
    if [ -n "$_json" ] && printf '%s' "$_json" | jq -e 'type == "object" and (.status == "success" or .status == "failed")' >/dev/null 2>&1; then
        if [ "$(printf '%s' "$_json" | jq -r '.status')" = "success" ]; then
            log "INFO" "✅ Step 5：gh-pages 部署已确认（$(printf '%s' "$_json" | jq -r '(.action // "?") + "，attempt " + ((.attempts // "?") | tostring)')）"
        else
            log "ERROR" "🚨 Step 5：gh-pages 部署未成功——**本轮网站没有更新**（$(printf '%s' "$_json" | jq -r '(.reason // "?") + "：" + ((.detail // "") | tostring | .[0:200])')）"
            set_status partial
        fi
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --argjson s "$_json" '. + {"step5_github_deploy": $s}')
    elif [ "${STEP2_RC}" -eq 0 ] || [ "${STEP2_STATUS:-}" = "success_with_warning" ]; then
        log "WARN" "⚠️ Step 5：gh-pages 部署结局不可得（report_deployer.py --gh-pages-step-status 无有效输出，生产代码可能早于 v0.45.351）——记 skipped_builtin，**未核实**网站是否更新"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq '. + {"step5_github_deploy": {"status": "skipped_builtin", "unverified": true}}')
    else
        log "ERROR" "🚨 Step 5 未部署！部署由 Step 2 pipeline 完成，"
        log "ERROR" "   而 Step 2 没跑完（RC=${STEP2_RC}）—— **本轮网站不会更新**"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step5_github_deploy\": {\"status\": \"failed\", \"reason\": \"step2_did_not_complete\", \"step2_rc\": ${STEP2_RC}}}")
    fi
}
log "INFO" ""
log "INFO" "【Step 4/5】仪表板更新 + GitHub 部署（由 Step 2 pipeline 完成）- 确认"
# B：判据在 orchestrator_steps.py（与 Step 2 共用 _step2_outcome）；rc=1 且主流程跑完 ⇒ skipped_builtin（附 step2_status）。
# 不调 set_status（B 之前这一段也不调）。
_apply_step_interp 4 step4_dashboard "${STEP2_RC}" "" "" --run-start "${STEP2_START}" --data-dir "${DATA_DIR}"
_step5_gh_pages_verdict

# ================================================================
# 写状态文件（v0.45.66 提取成函数，因为要写两次）
# ================================================================
# 为什么要写两次：Step 6（alert_manager）**读的就是这个文件**，而它此前
# 在第 675 行运行、文件在第 978 行才写 —— 相差 300 行。
# 于是告警分析每一轮读的都是**上一轮**的状态：
# `status == 'failed'` 的 P0 路径、`step.status == 'failed'` 的 P1 路径，
# 判的都是昨天。8/28 那两条 HIGH 告警之所以还对，是因为它们查的是
# "日报文件在不在"（按当天日期），跟 status.json 无关。
write_status() {
    local _end; _end=$(date +%s)
    local _dur=$((_end - STEP1_START))
    local _tmp="$REPORTDIR/.status.json.tmp"
    cat > "$_tmp" <<STATUSEOF
{
  "last_run": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "last_run_date": "$DATE_STR",
  "status": "$OVERALL_STATUS",
  "total_duration_seconds": $_dur,
  "tickers": $(echo "$TICKERS_ARG" | jq -R 'split(" ") | map(select(length > 0))' 2>/dev/null || echo '[]'),
  "steps_result": $STEPS_RESULT,
  "step2_budget": {
    "timeout_seconds": ${STEP2_TIMEOUT:-null},
    "duration_seconds": ${STEP2_DURATION:-null},
    "headroom_seconds": ${STEP2_HEADROOM:-null},
    "headroom_pct": ${STEP2_HEADROOM_PCT:-null}
  },
  "logfile": "$LOGFILE"
}
STATUSEOF
    # v0.45.118：并入 Python 侧写的耗时分解（五阶段 + 三个取数计数器）。
    # 只认**本轮日期**的文件——昨天那份留在 logs/ 里，不能冒充今天的。
    # 没有或日期不对就不加这个键：缺失 ≠ 零（读者按「没测到」处理）。
    local _timing="$DATA_DIR/logs/scan_timing.json"
    if [ -r "$_timing" ] && jq -e --arg d "$DATE_STR" '.date == $d' "$_timing" >/dev/null 2>&1; then
        local _merged
        if _merged=$(jq --slurpfile t "$_timing" '. + {scan_timing: $t[0]}' "$_tmp" 2>/dev/null) && [ -n "$_merged" ]; then
            printf '%s\n' "$_merged" > "$_tmp"
        fi
    fi
    if jq . "$_tmp" > "$REPORTDIR/status.json" 2>/dev/null; then
        rm -f "$_tmp"
    else
        mv "$_tmp" "$REPORTDIR/status.json"    # jq 不可用时原样落盘
    fi
}

# ================================================================
# Step 6a：纸面组合整天跳过后补跑（v0.45.858）
# ----------------------------------------------------------------
# 2026-12-01 / 12-04：15:00 代理探活 4 次全败 ⇒ 退回直连 ⇒ Yahoo 429 ⇒ 持仓日线一次都没取到 ⇒ 纸面组合整天跳过
# （不开仓、不写净值——v0.45.535 的设计）。那两天没有净值行，补不回来；修的是「代理几分钟后恢复了却没人再试」。
# 做法（照 Step 2 输入闸重试 / Step 16 补跑）：先 `--check-only` 判当天要不要补（有净值行 / 账本已跑过更晚日期 /
# 无扫描快照 ⇒ 不动账本）；要补才 `_configure_outbound` 重探代理，在**新进程**里再跑一次（已在直连的旧进程切不回代理），
# 最多 PP_RETRY_MAX 次、两次之间等 PP_RETRY_WAIT 秒。成功 ⇒ 补跑进程把 scan_timing 里的「整天跳过」计数改掉，
# 紧随其后的 Step 6 就不会照旧计数出 P2。
# 不动 OVERALL_STATUS（同 Step 10/12/14/16）；仍没补上 ⇒ 计数没改、Step 6 的 P2 照出，另记 steps_result。
# 判「补上了」看账本里有没有当天的净值行（PP_EQUITY_FILE），不看退出码。
# ================================================================
log "INFO" ""
log "INFO" "【Step 6a】纸面组合整天跳过补跑 - 启动"
PP_EQUITY_FILE="${DATA_DIR}/paper_portfolio_state/equity_curve.jsonl"
PP_RETRY_MAX="${ALPHA_HIVE_PP_RETRY_MAX:-2}"
PP_RETRY_WAIT="${ALPHA_HIVE_PP_RETRY_WAIT:-600}"
run_step --timeout 300 "${PROJECT_DIR}/paper_portfolio.py" run --retry-skipped --check-only --require-scan-skip --date "${DATE_STR}" >> "${LOGFILE}" 2>&1
PP_CHECK_RC=$?
PP_TRIES=0
PP_RC=0
if [ "${PP_CHECK_RC}" -eq 0 ]; then
    log "INFO" "✅ Step 6a：纸面组合无需补跑（当天已有净值行）"
elif [ "${PP_CHECK_RC}" -eq 10 ]; then
    log "WARN" "⚠️ Step 6a：纸面组合 ${DATE_STR} 被整天跳过——重探出站后补跑（最多 ${PP_RETRY_MAX} 次，间隔 ${PP_RETRY_WAIT}s）"
    while [ "${PP_TRIES}" -lt "${PP_RETRY_MAX}" ]; do
        if [ "${PP_TRIES}" -gt 0 ]; then
            log "WARN" "⚠️ Step 6a：补跑第 ${PP_TRIES} 次仍没补上，${PP_RETRY_WAIT}s 后再试"
            sleep "${PP_RETRY_WAIT}"
        fi
        PP_TRIES=$((PP_TRIES + 1))
        _configure_outbound
        # 超时 900s：补跑中途被杀会留下「平仓已记、持仓 / meta 没写」的半截账本（下次再平一次）——故障日实测是快速失败
        # （12-04：冷却中直接抛、秒级跳过），900s 只是给慢网络留余量，不是预期耗时
        run_step --timeout 900 "${PROJECT_DIR}/paper_portfolio.py" run --retry-skipped --require-scan-skip --date "${DATE_STR}" >> "${LOGFILE}" 2>&1
        PP_RC=$?
        # 0 = 已补上；10 = 仍整天跳过，值得再试；其余（11 账本已跑过更晚日期 / 12 无扫描快照 / 崩溃 / 超时）再试也不会变好
        [ "${PP_RC}" -ne 10 ] && break
    done
    if [ -f "${PP_EQUITY_FILE}" ] && jq -e --arg d "${DATE_STR}" 'select(.date == $d)' "${PP_EQUITY_FILE}" >/dev/null 2>&1; then
        log "INFO" "✅ Step 6a：纸面组合 ${DATE_STR} 已补上（第 ${PP_TRIES} 次，rc=${PP_RC}）"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --argjson n "${PP_TRIES}" '. + {"step6a_paper_portfolio_retry": {"status": "success", "outcome": "recovered", "tries": $n}}')
    else
        log "ERROR" "🚨 Step 6a：纸面组合 ${DATE_STR} 补跑 ${PP_TRIES} 次仍没有净值行（最后 rc=${PP_RC}：10=仍取不到日线 / 11=账本已跑过更晚日期 / 12=无扫描快照 / 124=超时）——这一天组合没有记录"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --argjson n "${PP_TRIES}" --argjson rc "${PP_RC}" '. + {"step6a_paper_portfolio_retry": {"status": "unrecovered", "tries": $n, "last_rc": $rc}}')
    fi
else
    log "WARN" "⚠️ Step 6a：补跑检查退出码 ${PP_CHECK_RC}（11=账本已跑过更晚日期 / 12=当天无扫描快照 / 13=扫描自己没报整天跳过，Step 2 可能没跑完 / 其他=脚本异常），不补跑；账本没动"
fi

# 先写一次，让 Step 6 的告警分析看到**本轮**而不是上一轮
write_status
log "INFO" "📄 已写入本轮状态（供 Step 6 告警分析读取）：status=$OVERALL_STATUS"

# ================================================================
# Step 6: 智能告警分析 (Phase 2 新增)
# ================================================================
log "INFO" ""
log "INFO" "【Step 6/6】智能告警分析 - 启动"
STEP6_START=$(date +%s)

_STEP6_MARK="$(_step_marker)"
run_step --timeout 300 "$PROJECT_DIR/alert_manager.py" --status-json "$REPORTDIR/status.json" --output-dir "$LOGDIR" >> "$LOGFILE" 2>&1
STEP6_RC=$?
STEP6_END=$(date +%s)
STEP6_DURATION=$((STEP6_END - STEP6_START))
# 后置条件（v0.45.543）：alert_manager 无论有无告警都写 alerts-<日期>.json（v0.45.543 起；此前无告警不写）。
# 它按 datetime.now() 取日期 ⇒ 跨零点时是次日的文件：两个名字任一是本步写的就算。no_output 同 rc≠0 支：不升级整体状态。
# v0.45.549：按「哪个名字是本步写的」选，不按「DATE_STR 那个在不在」——同一天第二次扫描跨零点时，DATE_STR 名下
# 是上一轮留下的旧文件、本轮写的是次日名，543 版会挑中旧文件误判 no_output。
_STEP6_ALERTS="$LOGDIR/alerts-${DATE_STR}.json"
_STEP6_ALERTS_NOW="$LOGDIR/alerts-$(date +%Y-%m-%d).json"
if [ "${_STEP6_ALERTS_NOW}" != "${_STEP6_ALERTS}" ] && [ -f "${_STEP6_ALERTS_NOW}" ] \
        && { [ -z "${_STEP6_MARK}" ] || ! [ "${_STEP6_ALERTS_NOW}" -ot "${_STEP6_MARK}" ]; }; then
    _STEP6_ALERTS="${_STEP6_ALERTS_NOW}"
fi
if _no_output step6_alert_analysis "$STEP6_RC" "$STEP6_DURATION" "${_STEP6_MARK}" "${_STEP6_ALERTS}"; then
    :
elif [ $STEP6_RC -eq 0 ]; then
    log "INFO" "✅ Step 6 成功（耗时 ${STEP6_DURATION}s）"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step6_alert_analysis\": {\"status\": \"success\", \"duration_seconds\": $STEP6_DURATION}}")
elif [ $STEP6_RC -eq 124 ]; then
    log "ERROR" "⏰ Step 6 超时（>300s），继续进行"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step6_alert_analysis\": {\"status\": \"timeout\", \"duration_seconds\": $STEP6_DURATION}}")
elif [ $STEP6_RC -eq 2 ]; then
    log "WARN" "⏭️  Step 6 跳过（脚本不存在）"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step6_alert_analysis\": {\"status\": \"skipped\"}}")
else
    log "WARN" "⚠️ Step 6 失败，但不影响主流程（耗时 ${STEP6_DURATION}s）"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step6_alert_analysis\": {\"status\": \"failed\", \"duration_seconds\": $STEP6_DURATION}}")
fi

# ================================================================
# 写入 status.json
# ================================================================
log "INFO" ""
# v0.45.571：原 Step 7（push_report_to_slack.py）已删除——不带 --force 时脚本在推送前就 exit 2，
# 每天只为记一条 `step7_push_report: skipped_manual`（生产日志从未走到推送路径）；该键零读者
#（Step 6 alert_manager 在它之前就跑完）。脚本与它独用的 Slack 富文本日报格式化一并删除。

# v0.45.534：原 Step 8（metrics_collector.py --record --status-json）已删除——
# 该模块没有 __main__ / argparse，每天跑 0 秒、什么都不做，却记 `step8_metrics_collection: success`（假成功）。
# 真正的指标写入在 Step 2 内部（MetricsCollector → metrics.db），同版一并退役：三张表零读者 / 只喂一行日志。

# v0.45.316：原 Step 9（pheromone_recorder.py 信息素持久化 + 准确率追踪）已删除——
# 该脚本从未存在，每天只打一行「Step 9 跳过（脚本不存在）」。信息素与预测
# 在 Step 2 蜂群扫描内部落 pheromone.db。

# ================================================================
# Step 10: 扫描连续性体检 (v0.44.0 新增)
#
# 为什么放在最后：它要读今天这轮写进 pheromone.db 的记录，必须在 Step 2
# （蜂群分析，内部完成信息素持久化）之后。
#
# 为什么它**不能**影响 OVERALL_STATUS：连续性反映的是过去 30 个交易日的
# 历史事实，不是今天这轮跑得好不好。把历史空档记成"今天失败"会让 status.json
# 长期停在 failed，等于废掉那个字段。所以此处刻意不碰 OVERALL_STATUS。
#
# 为什么值得单独占一步：扩池 10→30 只把出结论所需的日历时间缩短 5.18 倍
# （实测见 experiments/ic_power_report.md），但计价单位是**有扫描的 ISO 周数**
# ——漏一周就少一个不重叠 T+7 观测，增益按比例被吃掉。连续性是唯一能兑现
# 扩池收益的东西。
#
# 不发 Slack：CLAUDE.md 禁止 Bot 发扫描失败通知。本步只写日志与 status.json。
# ================================================================
log "INFO" ""
log "INFO" "【Step 10】扫描连续性体检 - 启动"
STEP10_START=$(date +%s)
STEP10_TIMEOUT=120
CONTINUITY_JSON="${LOGDIR}/scan_continuity-${DATE_STR}.json"
# 用 --out 让脚本自己写 JSON，**不要** `> "$CONTINUITY_JSON"` 捕获 stdout：
# 本文件的 log() 用 `tee -a` 会写 stdout，而 run_step 在"脚本不存在"(return 2)
# 与 TCC 权限被拒两条路径上都会 log —— 那些行会混进 JSON 让下游解析失败。
# B：先删后跑——同一 DATE_STR 重跑 / 本步超时时，上一次留下的文件不许冒充本轮（解释器另按 --run-start 复核）；
# 日期参数显式传 DATE_STR：跨午夜时工具按时钟取的日期会与本轮错开（orchestrator_steps「B 接线须知」）
rm -f "${CONTINUITY_JSON}"
run_step --timeout "${STEP10_TIMEOUT}" "${PROJECT_DIR}/scan_continuity.py" --days 30 --quiet \
         --end "${DATE_STR}" --out "${CONTINUITY_JSON}" >> "${LOGFILE}" 2>&1
STEP10_RC=$?
STEP10_END=$(date +%s)
STEP10_DURATION=$((STEP10_END - STEP10_START))
# B：日志与 step10_scan_continuity 片段由 orchestrator_steps.py 判（不动 OVERALL_STATUS：历史覆盖率问题，非本轮失败）
_apply_step_interp 10 step10_scan_continuity "${STEP10_RC}" "${STEP10_DURATION}" "${PROJECT_DIR}/scan_continuity.py" \
    --json "${CONTINUITY_JSON}" --run-start "${STEP10_START}" --timeout-seconds "${STEP10_TIMEOUT}"

# ================================================================
# Step 11: IC 重跑就绪度 (v0.44.4 新增)
#
# 为什么放在编排器而不只放在周度任务里：周度任务是 LLM 型的，可能被跳过、
# 被改写、或某周没跑。编排器每个交易日都跑，是更可靠的心跳。两处都有，
# 谁先发现都行 —— 但**都不发 Slack**。
#
# 与 Step 10 同样：**不影响 OVERALL_STATUS**。"样本还没攒够"是正常状态，
# 不是今天这轮失败。
# ================================================================
log "INFO" ""
log "INFO" "【Step 11】IC 重跑就绪度 - 启动"

STEP11_START=$(date +%s)
READINESS_JSON="${LOGDIR}/ic_rerun_readiness-${DATE_STR}.json"
# 与 Step 10 同一模式：用 --out 写 JSON，**不用** `> FILE` 捕获 stdout
# （本文件的 log() 走 tee 会污染 stdout）。B：先删后跑 + --today 显式传 DATE_STR（同 Step 10）。
# --budget-seconds 45：F&G 子状态的时间预算由**有看门狗的调用方**给——这里的 60s run_step 超时减去它，
# 要盖得住到点后的 TERM 宽限 + 写最终 JSON（守卫 tests/test_ic_rerun_fg_budget.py::TestBudgetFitsOrchestratorTimeout）。
# 工具自己的缺省值随后改成不限时（每周任务 / 手动运行没有看门狗，不该被截断）。
rm -f "${READINESS_JSON}"
run_step --timeout 60 "${PROJECT_DIR}/ic_rerun_readiness.py" \
         --quiet --today "${DATE_STR}" --budget-seconds 45 --out "${READINESS_JSON}" >> "${LOGFILE}" 2>&1
STEP11_RC=$?
# B：就绪度一行 + 世代边界核对（v0.45.334；cohort_boundary 恒在，取不到记 null、不假装正常；alarm ⇒ WARN）
# 都由解释器给；与就绪度同理不改 OVERALL_STATUS。无 --duration：Step 11 的片段历来不带 duration_seconds。
_apply_step_interp 11 step11_ic_rerun_readiness "${STEP11_RC}" "" "${PROJECT_DIR}/ic_rerun_readiness.py" \
    --json "${READINESS_JSON}" --run-start "${STEP11_START}"


# ================================================================
# Step 12：扫描字段覆盖率闸（v0.45.36）
# ----------------------------------------------------------------
# 2026-08-26 14:10 那次扫描 yfinance 全线返回空：rv_30d 30/30→1/30、
# iv_rank 29/30→1/30、催化剂 21/30→0/30。而**退出码 0，日报照常上站**。
# 每处降级都被 except 老实接住了，没有一个是 bug —— 缺的是有人在看
# "老实降级"发生了多少次。这一步就是那个看的人。
#
# 刻意**不阻断**：数据缺失是事实，报告该出还得出，只是必须可见。
# 退出码 1 = 检出降级（写日志，不动 OVERALL_STATUS）；3 = 无法判定。
# ================================================================
log "INFO" ""
log "INFO" "【Step 12】扫描字段覆盖率 - 启动"

STEP12_START=$(date +%s)
COVERAGE_JSON="${LOGDIR}/scan_coverage-${DATE_STR}.json"
# 同 Step 10/11：用 --out 写 JSON，**不用** `> FILE` 捕获 stdout；先删后跑 + --date 显式传 DATE_STR
rm -f "${COVERAGE_JSON}"
run_step --timeout 60 "${PROJECT_DIR}/scan_coverage_gate.py" \
         --quiet --date "${DATE_STR}" --out "${COVERAGE_JSON}" >> "${LOGFILE}" 2>&1
STEP12_RC=$?
# B：退出码 1 = 检出降级或来源标签矛盾（v0.45.51，scan_coverage_gate.check_label_honesty），摘要由解释器给
_apply_step_interp 12 step12_scan_coverage "${STEP12_RC}" "" "${PROJECT_DIR}/scan_coverage_gate.py" \
    --json "${COVERAGE_JSON}" --run-start "${STEP12_START}"


# ================================================================
# Step 13：上游宏观日程发布监视（v0.45.67）
# ----------------------------------------------------------------
# economic_calendar.py 的四张表是硬编码的，只能覆盖官方**已发布**的范围。
# 2026-08-29 核对时 BLS 的 2027 CPI/NFP 日程、BEA 的 2027 GDP 日期都还没发布，
# 所以那三张表只到 2026-12。v0.45.65 的地平线告警只会说「快见底了」，
# 说不出「上游发了没」—— 这一步替人去源站看一眼。
#
# 为什么放编排器而不是做成周度 LLM 任务（与 Step 11 同一理由，外加成本）：
#   · 周度 LLM 任务可能被跳过、被改写、某周没跑；编排器每个交易日都跑，心跳更可靠
#   · 这个检查是纯机械的（抓四个页面 + 比日期），不需要 LLM，**零 API 费用**
#   · 脚本自带 7 天节流，所以"每交易日跑"实际是"每周联网一次"
#
# 刻意**不阻断**、**不动 OVERALL_STATUS**：日历还没坏，只是需要有人去抄。
# 退出码 0=健康且上游无新；1=要人动手（有新日程可抄，或本地日历将见底）；
# 3=无法判定（抓取失败/页面改版 —— 这一档绝不能被当成"没有新的"）。
# ================================================================
log "INFO" ""
log "INFO" "【Step 13】上游宏观日程监视 - 启动"

STEP13_START=$(date +%s)
CALWATCH_JSON="${LOGDIR}/economic_calendar_watch-${DATE_STR}.json"
# 同 Step 10/11/12：用 --out 写 JSON，**不用** `> FILE` 捕获 stdout；先删后跑 + --today 显式传 DATE_STR
rm -f "${CALWATCH_JSON}"
run_step --timeout 120 "${PROJECT_DIR}/economic_calendar_watch.py" \
         --quiet --timeout 15 --today "${DATE_STR}" --out "${CALWATCH_JSON}" >> "${LOGFILE}" 2>&1
STEP13_RC=$?
# B：「上游暂无新日程」只有四个源都查通了才说（v0.45.68）、抄录必须人工——这些文案都在解释器里
_apply_step_interp 13 step13_calendar_watch "${STEP13_RC}" "" "${PROJECT_DIR}/economic_calendar_watch.py" \
    --json "${CALWATCH_JSON}" --run-start "${STEP13_START}"


# ================================================================
# Step 14：数据备份上线（v0.45.264 设计，2026-09-18 用户批准接入生产）
# ----------------------------------------------------------------
# 刻意不动 OVERALL_STATUS（同 Step 10/12 的先例）：备份状态不是"今天
# 的扫描"本身，纳入会把备份的偶发抖动误报成扫描失败。
# 刻意不发 Slack：按项目 CLAUDE.md「Slack 通知精简规则」，扫描失败/
# 数据质量类事件本就不发 DM，本模块同理，失败只写 status.json。
#
# 已处理（v0.45.284）：单次 push_failed/stale_or_missing 仍然不阻断、不发
# Slack（同上——单次失败是噪音）；但 run_backup.py 现在每次调用都追加一行
# 到 backup_status_history.jsonl，Step 15（backup_continuity.py）在本 Step
# 之后读这份历史，判"连续多天卡在同一种失败/陈旧状态"，同 Step 10 的模式。
# ================================================================
log "INFO" ""
log "INFO" "【Step 14】数据备份上线 - 启动"

BACKUP_STATUS_JSON="$HOME/alpha-hive-data/logs/backup_status.json"
BACKUP_HISTORY_JSONL="$HOME/alpha-hive-data/logs/backup_status_history.jsonl"
# 备份仓位置不在这里写（v0.45.414）：不传 --backup-dir ⇒ Python 取 PATHS.data_backup_repo
# （= 上方 export 的 ALPHA_HIVE_HOME 下的 _git_backup）。此前这里写死 "$HOME/alpha-hive-data/_git_backup"，
# 生产里与之同值。新 Python 也接受显式 --backup-dir ⇒ 合入后首轮（旧编排器 + 新 Python）照常。
run_step --timeout 300 "$PROJECT_DIR/run_data_backup.py" \
         --src "$DATA_DIR" \
         --remote origin --branch main \
         --status-file "$BACKUP_STATUS_JSON" \
         --history-file "$BACKUP_HISTORY_JSONL" >> "$LOGFILE" 2>&1
STEP14_RC=$?

if [ $STEP14_RC -eq 0 ]; then
    log "INFO" "✅ Step 14：数据备份已推送"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step14_data_backup\": {\"status\": \"ok\", \"detail_json\": \"$BACKUP_STATUS_JSON\"}}")
elif [ $STEP14_RC -eq 1 ]; then
    # v0.45.307：rc==1 本该专属 secret_scan，但 run_backup.py::main() 顶层
    # try/except 覆盖不到的崩溃（比如 import 期就出错，根本没跑到 main()
    # 内部）在 Python 里同样以默认退出码 1 退出——跟这里的 1 撞车。同 rc==2
    # 分支已有的纪律：先核对 status.json 是不是"今天"写的、stage 确实是
    # secret_scan，不满足就不能说"密钥扫描命中"——那样会让人误以为真的
    # 泄密，实际可能只是脚本崩溃在写 status.json 之前（数据也许早已提交
    # 推送成功）。
    if [ -r "$BACKUP_STATUS_JSON" ] && jq -e --arg d "$DATE_STR" '.date == $d and .stage == "secret_scan"' "$BACKUP_STATUS_JSON" >/dev/null 2>&1; then
        log "ERROR" "🚨 Step 14：密钥扫描命中，已拒绝提交——见 ${BACKUP_STATUS_JSON}（不含密钥值）"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step14_data_backup\": {\"status\": \"secret_scan_blocked\", \"detail_json\": \"$BACKUP_STATUS_JSON\"}}")
    else
        log "WARN" "⚠️ Step 14：退出码 1，但 $BACKUP_STATUS_JSON 不是今天写的 secret_scan 阶段——不能确认是真的密钥扫描命中（可能是脚本崩溃在写 status.json 之前），不按密钥泄露处理"
        STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step14_data_backup\": {\"status\": \"rc1_unverified_failed\", \"detail_json\": \"$BACKUP_STATUS_JSON\"}}")
    fi
elif [ $STEP14_RC -eq 2 ]; then
    # rc==2 是 init/export/git_error/commit/push 五种失败共用的退出码
    # （run_backup.py::main() 只把 secret_scan 单独映射成 1，其余一律 2）——
    # 不能只凭 rc 猜是哪一种，
    # 唯一真相是 status.json 的 stage 字段（v0.45.269 前这里曾把 rc==2 硬解读
    # 成"已提交但推送失败"，export/commit 失败——根本没提交成功——也被误报成
    # 已提交，见项目 CLAUDE.md「这个失败，下游怎么知道？」）。
    #
    # ⚠️ v0.45.273：光读 stage 不够——run_step() 自己也把 rc=2 当"脚本不存在，
    # 跳过"的哨兵值（跟这里的 rc=2 同一个数字、不同含义）。若脚本本轮根本没被
    # 调用，status.json 会是上一轮遗留的陈旧文件——先核对它的 date 等于今天，
    # 不然会把陈旧的 stage 当成这一轮的结果汇报，原样重演这次要修的误报
    # （同上方 write_status() 里 scan_timing.json 的 `.date == $d` 校验，这里
    # 对齐同一套"只认本轮日期的文件"约定）。
    if [ -r "$BACKUP_STATUS_JSON" ] && jq -e --arg d "$DATE_STR" '.date == $d' "$BACKUP_STATUS_JSON" >/dev/null 2>&1; then
        BACKUP_STAGE=$(jq -r '.stage // "unknown"' "$BACKUP_STATUS_JSON" 2>/dev/null || echo "unknown")
    else
        BACKUP_STAGE="stale_or_missing"
    fi
    case "$BACKUP_STAGE" in
        init)
            log "ERROR" "🚨 Step 14：git 仓库初始化失败，未导出未提交——见 $BACKUP_STATUS_JSON"
            ;;
        export)
            log "ERROR" "🚨 Step 14：数据导出失败，未提交——见 $BACKUP_STATUS_JSON"
            ;;
        foreign_entries)
            # v0.45.427：备份仓里出现本轮导出之外的条目（外来文件 / 嵌套仓库）⇒ 拒绝提交，免得被 git add -A 封进永久备份历史
            log "ERROR" "🚨 Step 14：备份仓里有导出之外的条目（外来文件 / 嵌套仓库），已拒绝提交——见 ${BACKUP_STATUS_JSON}（foreign_entries）"
            ;;
        git_error)
            # v0.45.480：同一个 git_error 底下有确定没提交的（add 失败、清单路径不在索引里），也有真说不准的
            # （commit / push 抛异常）——按 run_backup 写的 git_outcome 说（取值唯一真相 run_backup.GIT_OUTCOMES）。
            # 缺字段或不认识的值才说「未确认」。
            BACKUP_GIT_OUTCOME=$(jq -r '.git_outcome // ""' "$BACKUP_STATUS_JSON" 2>/dev/null || echo "")
            case "$BACKUP_GIT_OUTCOME" in
                not_committed)
                    log "ERROR" "🚨 Step 14：git 步骤失败，本轮未提交、未推送——见 $BACKUP_STATUS_JSON"
                    ;;
                commit_unknown)
                    log "ERROR" "🚨 Step 14：git commit 调用异常（如超时），不确定是否已提交；本轮未推送——见 $BACKUP_STATUS_JSON"
                    ;;
                committed_not_pushed)
                    log "ERROR" "🚨 Step 14：本地已提交，但之后的 git 调用或检查失败，本轮未推送——见 $BACKUP_STATUS_JSON"
                    ;;
                push_unknown)
                    log "ERROR" "🚨 Step 14：git push 调用异常（如超时），不确定是否已推送；下一轮会再推——见 $BACKUP_STATUS_JSON"
                    ;;
                *)
                    log "ERROR" "🚨 Step 14：git 步骤失败，未确认是否已提交/推送——见 $BACKUP_STATUS_JSON"
                    ;;
            esac
            ;;
        commit)
            log "ERROR" "🚨 Step 14：git commit 失败，未推送——见 $BACKUP_STATUS_JSON"
            ;;
        push)
            log "WARN" "⚠️ Step 14：已提交但推送失败，下一轮会带着未推送的提交重试——见 $BACKUP_STATUS_JSON"
            ;;
        size_budget)
            log "ERROR" "🚨 Step 14：数据已推送，但备份仓体量超出预算（或量不出来）——见 ${BACKUP_STATUS_JSON}（repo_size_mb / repo_budget_mb）"
            ;;
        stale_or_missing)
            log "WARN" "⚠️ Step 14：退出码 2，但 $BACKUP_STATUS_JSON 缺失或不是今天写的——脚本本轮可能根本没真正执行（如 run_step 判定脚本不存在），不代表已提交，不能当 push_failed 处理"
            ;;
        *)
            log "WARN" "⚠️ Step 14：失败（stage=$BACKUP_STAGE 未识别，rc=2）——见 $BACKUP_STATUS_JSON"
            ;;
    esac
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq --arg stage "$BACKUP_STAGE" --arg detail "$BACKUP_STATUS_JSON" \
        '. + {"step14_data_backup": {"status": ($stage + "_failed"), "detail_json": $detail}}')
elif [ $STEP14_RC -eq 124 ]; then
    log "ERROR" "⏰ Step 14 超时（>300s）"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step14_data_backup\": {\"status\": \"timeout\"}}")
else
    log "WARN" "⚠️ Step 14 失败（rc=${STEP14_RC}），继续进行"
    STEPS_RESULT=$(echo "$STEPS_RESULT" | jq ". + {\"step14_data_backup\": {\"status\": \"error\", \"rc\": $STEP14_RC}}")
fi

# ================================================================
# Step 15：数据备份连续性体检（v0.45.284，照抄 Step 10 的模式）
# ----------------------------------------------------------------
# 回答 Step 14 自己回答不了的问题：连续多天呢？单次 push_failed/
# stale_or_missing 不阻断、不发 Slack（噪音），但连续多天卡在同一种
# 失败/陈旧状态是聚合信号，值得被看见——同 Step 10 的判断，同样
# 刻意不动 OVERALL_STATUS、不发 Slack，只写日志与 status.json。
# ================================================================
log "INFO" ""
log "INFO" "【Step 15】数据备份连续性体检 - 启动"
STEP15_START=$(date +%s)
STEP15_TIMEOUT=60
BACKUP_CONTINUITY_JSON="${LOGDIR}/backup_continuity-${DATE_STR}.json"
# 同 Step 10：先删后跑 + --end 显式传 DATE_STR；BACKUP_HISTORY_JSONL 是 Step 14 定义的
rm -f "${BACKUP_CONTINUITY_JSON}"
run_step --timeout "${STEP15_TIMEOUT}" "${PROJECT_DIR}/backup_continuity.py" --days 30 --quiet \
         --end "${DATE_STR}" --history "${BACKUP_HISTORY_JSONL}" \
         --out "${BACKUP_CONTINUITY_JSON}" >> "${LOGFILE}" 2>&1
STEP15_RC=$?
STEP15_END=$(date +%s)
STEP15_DURATION=$((STEP15_END - STEP15_START))
_apply_step_interp 15 step15_backup_continuity "${STEP15_RC}" "${STEP15_DURATION}" "${PROJECT_DIR}/backup_continuity.py" \
    --json "${BACKUP_CONTINUITY_JSON}" --run-start "${STEP15_START}" --timeout-seconds "${STEP15_TIMEOUT}"


# ================================================================
# Step 16：对冲决定补跑（v0.45.629）
# ----------------------------------------------------------------
# 2026-10-22 14:38 扫描内那次组合 Greeks 取 SPY 收盘时，CBOE 连接被断（SSL EOF，三次重试几秒内耗尽），
# Twelve Data 当晚只有临时值被丢 ⇒ 当天的对冲决定整天做不出来，直到人发现、手动补跑。
# 瞬断几分钟后通常已恢复：这一步放在所有体检之后，只在审计文件显示「决定做不出来」时才让
# portfolio_greeks.py 再跑一轮（--retry-undecided；决定已做出则零网络退出，同日重跑幂等）。
#
# 刻意**不动 OVERALL_STATUS**、不改 steps_result（同 Step 10/12/14 的先例）：补跑是对第一次的补救，
# 第一次失败本身已经在 Step 6 的告警里（P2）。本步只回读当天审计文件，把补跑结局写进日志。
# ================================================================
log "INFO" ""
log "INFO" "【Step 16】对冲决定补跑 - 启动"

PGR_AUDIT="${DATA_DIR}/hedge_state/greeks_${DATE_STR}.json"
run_step --timeout 1500 "${PROJECT_DIR}/portfolio_greeks.py" \
         --retry-undecided --date "${DATE_STR}" >> "${LOGFILE}" 2>&1
STEP16_RC=$?
# 回读当天审计文件（Python 每次跑完都按日期重写它）：退出码 0 ≠ 决定做出来了
PGR_WHY=""
PGR_AUDIT_OK=0
if [ -f "${PGR_AUDIT}" ] && jq -e '.price_check' "${PGR_AUDIT}" >/dev/null 2>&1; then
    PGR_AUDIT_OK=1
    PGR_WHY=$(jq -r '.price_check.hedge_undecided // empty' "${PGR_AUDIT}" 2>/dev/null)
fi
if [ "${PGR_AUDIT_OK}" -ne 1 ]; then
    log "WARN" "⚠️ Step 16：当天审计文件缺失或读不出来（rc=${STEP16_RC}）——对冲覆盖层今天没有可核的结果：${PGR_AUDIT}"
elif [ -n "${PGR_WHY}" ]; then
    log "WARN" "⚠️ Step 16：对冲决定仍做不出来（rc=${STEP16_RC}）：${PGR_WHY}"
elif [ "${STEP16_RC}" -ne 0 ]; then
    log "WARN" "⚠️ Step 16：补跑退出码 ${STEP16_RC}，但审计文件显示对冲决定已做出"
else
    log "INFO" "✅ Step 16：对冲决定已做出（无需补跑，或补跑后已恢复）"
fi


log "INFO" ""
log "INFO" "【Final】写入系统状态"

TOTAL_END=$(date +%s)
TOTAL_DURATION=$((TOTAL_END - STEP1_START))

# v0.45.66：复用 write_status()（Step 6 之前已写过一次，这里写最终版，
# 含 Step 6~12 的结果）。两次写的是同一个函数，格式不会漂移。
write_status
log "INFO" "✅ 状态已保存：$REPORTDIR/status.json（status=${OVERALL_STATUS}）"

# ================================================================
# 清理旧日志（保留最近 30 天）
# ================================================================
log "INFO" ""
log "INFO" "【Cleanup】清理旧日志"
DELETED_COUNT=$(find "$LOGDIR" -name "orchestrator-*.log" -mtime +30 -delete 2>/dev/null | wc -l || echo 0)
if [ "$DELETED_COUNT" -gt 0 ]; then
    log "INFO" "✅ 清理了 $DELETED_COUNT 个旧日志文件（>30天）"
else
    log "INFO" "✅ 没有需要清理的旧日志"
fi

# ================================================================
# 总结
# ================================================================
log "INFO" ""
log "INFO" "=" >> "$LOGFILE" && echo "=" >> "$LOGFILE"
if [ "$OVERALL_STATUS" = "success" ]; then
    log "INFO" "🎉 编排流程完成"
else
    log "WARN" "🏁 编排流程结束（status=${OVERALL_STATUS}，非成功——详见末尾）"
fi
log "INFO" "📊 总耗时：${TOTAL_DURATION}s"
log "INFO" "📂 日志位置：$LOGFILE"
log "INFO" ""
# v0.45.779：这里原有四行手写的「Phase 1 / Phase 2 Week N」步骤清单日志，已删。
# 它们不跟着代码走，删步骤时没人改：每天还在打印 v0.45.546 删掉的 Step 1（data_fetcher）、
# v0.45.316 删掉的 Step 9（pheromone_recorder.py，从未存在），以及早已不在仓库里的
# AdaptiveSpawner。哪些步骤真跑了，看各步自己的「【Step N】… - 启动」行与 status.json，
# 别在这里再手写一份步骤清单。

# 清理全局看门狗
kill "$_GLOBAL_WATCHDOG_PID" 2>/dev/null

# v0.45.66：横幅必须跟 OVERALL_STATUS 一致。
# 此前无论成败，末尾都先打一行「🎉 编排流程完成」（见上方 log），
# 人翻日志第一眼看到的就是它 —— 8/28 那轮零产出，读起来却像正常收工。
# 退出码本来就是对的（partial → 1），坏的一直是给人看的那句话。
if [ "$OVERALL_STATUS" = "success" ]; then
    log "INFO" "✅ 所有步骤成功"
    exit 0
elif [ "$OVERALL_STATUS" = "failed" ]; then
    log "ERROR" "🚨 本轮失败：无扫描产出 —— 网站未更新、日报未生成"
    log "ERROR" "   排查顺序：① 出站代理是否探活通过 ② Step 2 是否超时 ③ 日志里的 SSLEOFError 计数"
    exit 1
else
    log "WARN" "⚠️  部分步骤失败，但已继续完成"
    exit 1
fi
