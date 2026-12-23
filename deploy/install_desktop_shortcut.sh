#!/usr/bin/env bash
# install_desktop_shortcut.sh —— 在桌面生成一个可双击的启动图标（指向 start_robot.sh）。
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER="$SCRIPT_DIR/start_robot.sh"

DESKTOP_DIR="${XDG_DESKTOP_DIR:-$HOME/Desktop}"
[ -d "$DESKTOP_DIR" ] || DESKTOP_DIR="$HOME/桌面"
mkdir -p "$DESKTOP_DIR"
TARGET="$DESKTOP_DIR/启动巡检机器人.desktop"

chmod +x "$LAUNCHER" "$0" "$SCRIPT_DIR/dev_up.sh" 2>/dev/null || true

cat > "$TARGET" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=启动巡检机器人
Comment=启动后端服务与前端界面并打开浏览器
Exec=bash "$LAUNCHER"
Icon=utilities-terminal
Terminal=true
Categories=Utility;
StartupNotify=false
EOF
chmod +x "$TARGET"

# GNOME 需要 trusted 标记才允许双击运行
if command -v gio >/dev/null 2>&1; then
  gio set "$TARGET" metadata::trusted true 2>/dev/null || true
fi

echo "已生成桌面快捷方式: $TARGET"
echo "如果双击提示「不受信任」，右键图标 → 允许启动（Allow Launching）即可。"
