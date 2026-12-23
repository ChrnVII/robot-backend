#!/usr/bin/env bash
# dev_up.sh —— 一键启动/停止「后端 7 个进程 + 前端 vite dev」，并打印访问地址。
#
# 组合的是两件事：
#   1. 后端：调用同目录的 quick_start_up.sh（按依赖顺序起、按相反顺序停，自带 IPC/healthz 探活）；
#   2. 前端：在 robot-frontend 下 `pnpm dev`（Vite，端口 5173，host: true 可供局域网访问）。
#
# 用法:
#   ./dev_up.sh                     # 等同 start：先停一次，再启动前后端，打印访问地址
#   ./dev_up.sh start               # 先停（自己托管的实例）再启动，保证加载的是新代码
#   ./dev_up.sh start --all         # 停的时候连「未受管残留进程」一起收，再启动
#   ./dev_up.sh start --no-backend  # 只重启前端（后端保持现状）
#   ./dev_up.sh start --no-frontend # 只重启后端
#   ./dev_up.sh stop                # 停前端 + 停后端（只停本脚本/quick_start_up 托管的实例）
#   ./dev_up.sh stop --all          # 连同「进程在跑但没有 pidfile」的残留一起停
#   ./dev_up.sh status              # 前端进程/端口 + 后端各组件状态
#   ./dev_up.sh logs                # 跟随前端日志（后端日志在 robot-backend/logs/）
#
# 兼容旧写法：up = start，down = stop，restart = start。
#
# 环境变量:
#   BACKEND_DIR         后端仓库（默认：本脚本上一级目录）
#   FRONTEND_DIR        前端仓库（默认：<BACKEND_DIR>/../robot-frontend）
#   BACKEND_PORT        后端端口（默认 8100，透传给 quick_start_up.sh）
#   FRONTEND_PORT       前端端口（默认 5173，需与 vite.config.js 的 server.port 一致）
#   FRONTEND_PM         包管理器（默认 pnpm；没装 pnpm 时回退 npm）
#   DB_PORT             数据库端口，仅用于启动前的连通性提示（默认 5432）
#
# 运行期文件（都不进仓库）:
#   run/frontend.pid    前端进程组 ID（setsid，pgid = pid）
#   logs/frontend.log   前端 stdout/stderr（超过 5MB 自动轮转为 .1）
#
# 说明：脚本只操作本项目的进程，不写 /etc、不用 systemd、不 sudo 启服务。
# 从 Windows 拷过来若报 "$'\r': command not found"，先执行: sed -i 's/\r$//' dev_up.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="${BACKEND_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"

# 前端仓库默认取后端仓库的同级目录。两边的目录名并不统一：
# 本机是 robot-backend / robot-frontend，机器人上是 ~/workspace/robot/backend + frontend，
# 所以按候选名依次探测，找不到再退回 robot-frontend 让后面的检查给出明确报错。
if [ -z "${FRONTEND_DIR:-}" ]; then
  for _candidate in robot-frontend frontend frontend-re; do
    if [ -d "$BACKEND_DIR/../$_candidate" ]; then
      FRONTEND_DIR="$(cd "$BACKEND_DIR/../$_candidate" && pwd)"
      break
    fi
  done
  FRONTEND_DIR="${FRONTEND_DIR:-$(cd "$BACKEND_DIR/.." && pwd)/robot-frontend}"
fi

BACKEND_PORT="${BACKEND_PORT:-8100}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
DB_PORT="${DB_PORT:-5432}"

RUN_DIR="$BACKEND_DIR/run"
LOG_DIR="$BACKEND_DIR/logs"
FRONTEND_PID_FILE="$RUN_DIR/frontend.pid"
FRONTEND_LOG="$LOG_DIR/frontend.log"
QUICK_START="$BACKEND_DIR/deploy/quick_start_up.sh"

DO_BACKEND=true
DO_FRONTEND=true
#: 只对 stop/start 有意义：连「进程在跑但没有 pidfile」的残留一起收。
FORCE_ALL=false

# quick_start_up.sh 以环境变量读端口；显式 export，子 shell/函数里都不会丢。
export BACKEND_PORT

log()  { printf '[dev-up] %s\n' "$*"; }
warn() { printf '[dev-up] 警告: %s\n' "$*"; }
die()  { printf '[dev-up] 错误: %s\n' "$*" >&2; exit 1; }

usage() {
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"
}

case "$(uname -s)" in
  Linux*) ;;
  *) die "此脚本面向 Linux 机器人（依赖 ss / setsid）；当前平台 $(uname -s)。" ;;
esac

# ------------------------------------------------------------------ 基础工具

port_open() {
  ss -ltn "sport = :$1" 2>/dev/null | grep -q LISTEN
}

lan_ip() {
  hostname -I 2>/dev/null | awk '{
    for (i = 1; i <= NF; i++) {
      if ($i !~ /^127\./ && $i !~ /^169\.254\./) { print $i; exit }
    }
  }'
}

rotate_log() {
  local file="$1" size
  [ -f "$file" ] || return 0
  size="$(wc -c < "$file" 2>/dev/null | tr -d '[:space:]' || echo 0)"
  if [ "${size:-0}" -gt $((5 * 1024 * 1024)) ]; then
    mv -f "$file" "$file.1"
  fi
}

#: 前端默认 pnpm dev；机器上没装 pnpm 才回退 npm，避免脚本直接跑不起来。
frontend_pm() {
  if [ -n "${FRONTEND_PM:-}" ]; then printf '%s' "$FRONTEND_PM"; return 0; fi
  if command -v pnpm >/dev/null 2>&1; then
    printf 'pnpm'
  else
    printf 'npm'
  fi
}

#: pidfile 里的 PID 必须还对应一个活着的进程组，否则视为无效（防 PID 复用）。
#: setsid 启动后 npm/node/vite 同属一个进程组，pgid 就是这个 PID。
frontend_pid() {
  local pid
  [ -f "$FRONTEND_PID_FILE" ] || return 1
  pid="$(cat "$FRONTEND_PID_FILE" 2>/dev/null || true)"
  case "$pid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  kill -0 -- "-$pid" 2>/dev/null || kill -0 "$pid" 2>/dev/null || return 1
  printf '%s' "$pid"
}

port_pids() {
  ss -ltnp "sport = :$1" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u || true
}

check_prereq() {
  local tool missing="" major
  for tool in ss setsid hostname; do
    command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"
  done
  if [ -n "$missing" ]; then
    die "缺少命令:$missing（Debian/Ubuntu: sudo apt install util-linux iproute2）"
  fi
  [ -d "$BACKEND_DIR" ] || die "后端目录不存在: $BACKEND_DIR"
  if [ "$DO_BACKEND" = true ]; then
    [ -f "$QUICK_START" ] || die "找不到 $QUICK_START"
  fi

  if [ "$DO_FRONTEND" = true ]; then
    [ -d "$FRONTEND_DIR" ] || die "前端目录不存在: $FRONTEND_DIR（脚本已探测同级 robot-frontend / frontend / frontend-re；其他位置用 FRONTEND_DIR=<绝对路径> 指定）"
    command -v node >/dev/null 2>&1 || die "未找到 node（Vite 需要 Node 22.18+）"
    major="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
    if [ "${major:-0}" -lt 22 ]; then
      warn "Node $(node -v) 低于 vite 8 要求的 22.18，可能启动失败"
    fi
    if ! command -v pnpm >/dev/null 2>&1 && ! command -v npm >/dev/null 2>&1; then
      die "未找到 pnpm / npm（前端需要 pnpm dev）"
    fi
    command -v pnpm >/dev/null 2>&1 || warn "未找到 pnpm，本次回退 npm run dev"
  fi

  # 只提示，不替用户起数据库：脚本不碰系统服务。
  if [ "$DO_BACKEND" = true ] && ! port_open "$DB_PORT"; then
    warn "PostgreSQL($DB_PORT) 未监听，后端 prepare_database 会失败；先 sudo systemctl start postgresql"
  fi
}

# ---------------------------------------------------------------- 后端（7 进程）

#: 后端脚本即使没有执行位也能用 bash 调起来，避免「复制过去忘了 chmod」直接失败。
quick_start() {
  if [ -x "$QUICK_START" ]; then
    "$QUICK_START" "$@"
  else
    bash "$QUICK_START" "$@"
  fi
}

start_backend() {
  log "启动后端（robot-core → 感知进程 → cloud-agent → backend，等待 healthz）…"
  if ! ( cd "$BACKEND_DIR" && quick_start start ); then
    die "后端启动失败。日志: $BACKEND_DIR/logs/；若有未受管残留进程: ./dev_up.sh stop --all"
  fi
}

#: 参数：--all 会连「在跑但不在 pidfile」的残留一起停（透传 quick_start_up.sh）。
stop_backend() {
  local mode="${1:-}"
  if [ ! -f "$QUICK_START" ]; then
    warn "找不到 $QUICK_START，跳过后端停止"
    return 0
  fi
  log "停止后端${mode:+（$mode）}…"
  if [ "$mode" = "--all" ]; then
    ( cd "$BACKEND_DIR" && quick_start stop --all ) \
      || warn "后端 stop --all 返回非 0，用 ./deploy/quick_start_up.sh status 核对"
  else
    ( cd "$BACKEND_DIR" && quick_start stop ) \
      || warn "后端 stop 返回非 0，用 ./deploy/quick_start_up.sh status 核对"
  fi
}

# ---------------------------------------------------------------------- 前端

ensure_frontend_deps() {
  # 目录在不算装齐：刚 pull 过新依赖（如 unplugin-vue-components）时 node_modules
  # 还是旧的，vite 会报 UNRESOLVED_IMPORT。用 package.json / 锁文件与安装标记的
  # 时间戳比较，变了就补装。
  local stamp="$FRONTEND_DIR/node_modules/.modules.yaml"
  [ -f "$stamp" ] || stamp="$FRONTEND_DIR/node_modules/.package-lock.json"
  if [ -d "$FRONTEND_DIR/node_modules" ]; then
    if [ ! -f "$stamp" ]; then
      return 0
    fi
    if [ ! "$FRONTEND_DIR/package.json" -nt "$stamp" ] \
       && { [ ! -f "$FRONTEND_DIR/pnpm-lock.yaml" ] || [ ! "$FRONTEND_DIR/pnpm-lock.yaml" -nt "$stamp" ]; }; then
      return 0
    fi
    warn "前端依赖清单有更新，先执行 $(frontend_pm) install …"
  else
    warn "前端依赖未安装，先执行 $(frontend_pm) install …"
  fi
  ( cd "$FRONTEND_DIR" && "$(frontend_pm)" install )
}

#: 参数：--all 时，端口上即使不是本前端目录的实例也一并收掉（用户显式要求全停）。
stop_frontend() {
  local mode="${1:-}" force=false
  local pid pids p cwd
  [ "$mode" = "--all" ] && force=true

  if pid="$(frontend_pid)"; then
    log "停止前端 (pgid $pid)"
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do
      kill -0 -- "-$pid" 2>/dev/null || break
      sleep 0.5
    done
    kill -KILL -- "-$pid" 2>/dev/null || true
  fi
  rm -f "$FRONTEND_PID_FILE"

  # 兜底：pidfile 丢了但端口还被占。默认只收 cwd 就是本前端目录的进程；
  # --all 时不再挑，端口上的监听者一律收掉。
  port_open "$FRONTEND_PORT" || return 0
  pids="$(port_pids "$FRONTEND_PORT")"
  if [ -z "$pids" ]; then
    warn "端口 $FRONTEND_PORT 仍被占用（看不到 PID，可能需要 sudo ss -ltnp）"
    return 0
  fi
  for p in $pids; do
    cwd="$(readlink "/proc/$p/cwd" 2>/dev/null || true)"
    if [ "$cwd" = "$FRONTEND_DIR" ]; then
      warn "收掉残留在端口 $FRONTEND_PORT 的进程 pid=$p"
      kill -TERM "$p" 2>/dev/null || true
    elif [ "$force" = true ]; then
      warn "stop --all：收掉端口 $FRONTEND_PORT 上的进程 pid=$p（cwd=${cwd:-?}，不是本目录实例）"
      kill -TERM "$p" 2>/dev/null || true
    else
      warn "端口 $FRONTEND_PORT 被 pid=$p 占用（cwd=${cwd:-?}），不是本目录实例；要强停用 stop --all"
    fi
  done
  sleep 1   # 给上面收掉的进程一点退出时间，避免紧接着的 start 误判端口仍被占
}

start_frontend() {
  local pid pm
  if pid="$(frontend_pid)"; then
    stop_frontend
  fi
  if port_open "$FRONTEND_PORT"; then
    die "端口 $FRONTEND_PORT 已被占用（不是本脚本启动的实例）；先看: ss -ltnp 'sport = :$FRONTEND_PORT'"
  fi

  ensure_frontend_deps
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  rotate_log "$FRONTEND_LOG"
  pm="$(frontend_pm)"

  log "启动前端：$pm run dev（日志 $FRONTEND_LOG）"
  (
    cd "$FRONTEND_DIR"
    # setsid：npm 与它拉起的 vite 进入同一个新会话/进程组（pgid = 记录的 PID），
    # 停止时 kill -- -PGID 一次收干净，不会留下孤儿 node。
    # nohup 是保险：即使启动它的 shell 异常退出，也不靠 SIGHUP 带走 dev server。
    setsid nohup "$pm" run dev >>"$FRONTEND_LOG" 2>&1 &
    echo $! >"$FRONTEND_PID_FILE"
  )
}

#: 端口已监听但 pidfile 失效（setsid 在某些环境下会 fork，$! 不是最终的 pgid）：
#: 按端口反查 PID 回写，保证 status/down 后续还能识别这个实例。
sync_frontend_pid() {
  local pid
  if pid="$(frontend_pid)"; then return 0; fi
  pid="$(port_pids "$FRONTEND_PORT" | head -1)"
  [ -n "$pid" ] || return 0
  printf '%s' "$pid" > "$FRONTEND_PID_FILE"
  warn "pidfile 失效，已按端口回写 pid=$pid（停止时按单进程收）"
}

wait_frontend() {
  local i ip
  for i in $(seq 1 60); do
    if port_open "$FRONTEND_PORT"; then
      sync_frontend_pid
      ip="$(lan_ip)"
      log "前端已就绪: http://${ip:-<机器人IP>}:$FRONTEND_PORT"
      return 0
    fi
    # 前 3 秒 npm 还在启动；之后进程和端口都没有，才判定启动失败。
    if [ "$i" -gt 6 ] && ! frontend_pid >/dev/null; then
      tail -n 30 "$FRONTEND_LOG" >&2 || true
      die "前端未启动，完整日志: $FRONTEND_LOG"
    fi
    sleep 0.5
  done
  tail -n 20 "$FRONTEND_LOG" >&2 || true
  die "前端 30s 内未监听 $FRONTEND_PORT，查看 $FRONTEND_LOG"
}

# ---------------------------------------------------------------------- 入口

print_summary() {
  local ip
  ip="$(lan_ip)"
  printf '\n'
  log "后端: http://${ip:-<机器人IP>}:$BACKEND_PORT/api/v1   （healthz: /healthz）"
  log "前端: http://${ip:-<机器人IP>}:$FRONTEND_PORT"
  log "日志: 前端 $FRONTEND_LOG ／ 后端 $BACKEND_DIR/logs/"
  log "停止全部: $0 stop --all"
}

#: 参数：--all 透传给前后端的「连带残留一起停」。
do_stop() {
  local mode="${1:-}"
  if [ "$DO_FRONTEND" = true ]; then stop_frontend "$mode"; fi
  if [ "$DO_BACKEND" = true ]; then stop_backend "$mode"; fi
  rm -f "$FRONTEND_PID_FILE"
  log "已停止${mode:+（$mode）}"
}

do_start() {
  local mode=""
  if [ "$FORCE_ALL" = true ]; then mode="--all"; fi

  check_prereq
  # 每次启动都先停一次：quick_start_up.sh 的 start 遇到已在跑的组件会直接跳过，
  # 不先停就等于「跑的还是旧代码」；前端同理，先停再起才是一次干净的重启。
  log "启动前先停止现有实例…"
  do_stop "$mode"

  if [ "$DO_BACKEND" = true ]; then
    start_backend
  else
    warn "跳过启动后端（--no-backend）"
  fi
  if [ "$DO_FRONTEND" = true ]; then
    start_frontend
    wait_frontend
  else
    warn "跳过前端（--no-frontend）"
  fi
  print_summary
}

do_status() {
  local pid ip pids
  ip="$(lan_ip)"
  printf '\n== 前端 ==\n'
  if pid="$(frontend_pid)"; then
    printf '  RUNNING   pgid=%s   端口 %s: %s\n' "$pid" "$FRONTEND_PORT" \
      "$(port_open "$FRONTEND_PORT" && echo LISTEN || echo 未监听)"
  elif port_open "$FRONTEND_PORT"; then
    pids="$(port_pids "$FRONTEND_PORT")"
    printf '  LISTEN    端口 %s 有监听（pid=%s），但不是本脚本记录的实例\n' "$FRONTEND_PORT" "${pids:-?}"
  else
    printf '  STOPPED\n'
  fi
  printf '  地址 http://%s:%s\n' "${ip:-<机器人IP>}" "$FRONTEND_PORT"

  printf '\n== 后端 ==\n'
  if [ -f "$QUICK_START" ]; then
    ( cd "$BACKEND_DIR" && BACKEND_PORT="$BACKEND_PORT" quick_start status ) || true
  else
    printf '  找不到 %s\n' "$QUICK_START"
  fi
}

do_logs() {
  if [ ! -f "$FRONTEND_LOG" ]; then
    warn "还没有前端日志: $FRONTEND_LOG"
    return 0
  fi
  log "跟随前端日志（Ctrl-C 退出）：$FRONTEND_LOG"
  tail -n 50 -f "$FRONTEND_LOG"
}

COMMAND="start"
for arg in "$@"; do
  case "$arg" in
    start|stop|status|logs) COMMAND="$arg" ;;
    # 兼容旧写法
    up) COMMAND="start" ;;
    down) COMMAND="stop" ;;
    restart) COMMAND="start" ;;
    --all) FORCE_ALL=true ;;
    --no-backend) DO_BACKEND=false ;;
    --no-frontend) DO_FRONTEND=false ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $arg（./dev_up.sh -h 看用法）" ;;
  esac
done

case "$COMMAND" in
  start)  do_start ;;
  stop)   if [ "$FORCE_ALL" = true ]; then do_stop --all; else do_stop; fi ;;
  status) do_status ;;
  logs)   do_logs ;;
esac
