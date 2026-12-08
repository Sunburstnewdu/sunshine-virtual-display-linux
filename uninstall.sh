#!/usr/bin/env bash
set -euo pipefail

LIB_DIR="/usr/local/lib/sunshine-vdisp"
BIN_PATH="/usr/local/bin/sunshine-vdisp-ctl"
CONF_PATH="/etc/sunshine-vdisp.conf"
UNIT_PATH="/etc/systemd/system/sunshine-vdisp.service"
SLEEP_PATH="/usr/lib/systemd/system-sleep/sunshine-vdisp"

DRY_RUN=0
PURGE_CONFIG=0

usage() {
  cat <<'EOF'
用法: sudo ./uninstall.sh [选项]

选项:
  --dry-run        仅打印将执行的操作，不改动系统
  --purge-config   同时删除 /etc/sunshine-vdisp.conf
  -h, --help       显示帮助
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --purge-config)
      PURGE_CONFIG=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ "$DRY_RUN" -eq 0 ] && [ "$EUID" -ne 0 ]; then
  echo "错误: 卸载需要 root 权限（请使用 sudo ./uninstall.sh，或加 --dry-run 预览）" >&2
  exit 1
fi

run_cmd() {
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

if command -v systemctl >/dev/null 2>&1; then
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] systemctl stop sunshine-vdisp.service"
    echo "[dry-run] systemctl disable sunshine-vdisp.service"
  else
    systemctl stop sunshine-vdisp.service 2>/dev/null || true
    systemctl disable sunshine-vdisp.service 2>/dev/null || true
  fi
fi

run_cmd rm -f "$BIN_PATH" "$UNIT_PATH" "$SLEEP_PATH"
run_cmd rm -rf "$LIB_DIR" "/run/sunshine-vdisp"

if [ "$PURGE_CONFIG" -eq 1 ]; then
  run_cmd rm -f "$CONF_PATH"
elif [ -f "$CONF_PATH" ]; then
  echo "保留配置文件: $CONF_PATH（如需一并删除请加 --purge-config）"
fi

if command -v systemctl >/dev/null 2>&1; then
  run_cmd systemctl daemon-reload
fi

echo "卸载完成。"
