#!/usr/bin/env bash
# start_robot.sh —— 桌面双击入口：启动后端与前端，并打开浏览器。
# 等价于 ./deploy/dev_up.sh start，额外做三件事：
#   1) 已在运行时不重启，直接打开页面；
#   2) 启动完成后用默认浏览器打开前端地址；
#   3) 结束时停在终端里，出错时能看清信息（双击打开的窗口不会一闪而过）。
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKEND_PORT="${BACKEND_PORT:-8100}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
URL="http://127.0.0.1:${FRONTEND_PORT}"

pause() {
  if [ -t 0 ]; then
    echo
    read -r -p "按回车关闭窗口…" _ || true
  fi
}

port_open() {
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && { exec 3>&- 3<&-; return 0; }
  return 1
}

open_browser() {
  local url="$1"
  if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$url" >/dev/null 2>&1 &
  elif command -v gio >/dev/null 2>&1; then
    gio open "$url" >/dev/null 2>&1 &
  else
    echo "未找到 xdg-open，请手动打开: $url"
  fi
}

cd "$BACKEND_DIR" || { echo "找不到后端目录: $BACKEND_DIR"; pause; exit 1; }

if port_open "$BACKEND_PORT" && port_open "$FRONTEND_PORT"; then
  echo "服务已在运行（后端 $BACKEND_PORT / 前端 $FRONTEND_PORT），直接打开页面。"
else
  echo "正在启动后端与前端…"
  if ! bash ./deploy/dev_up.sh start; then
    echo
    echo "启动失败，查看日志: $BACKEND_DIR/logs/ 与 $BACKEND_DIR/logs/frontend.log"
    pause
    exit 1
  fi
fi

# dev_up.sh 已等过端口，这里只做兜底。
for _ in $(seq 1 20); do
  port_open "$FRONTEND_PORT" && break
  sleep 0.5
done

open_browser "$URL"
echo
echo "前端: $URL"
echo "停止全部: cd $BACKEND_DIR && ./deploy/dev_up.sh stop --all"
pause
