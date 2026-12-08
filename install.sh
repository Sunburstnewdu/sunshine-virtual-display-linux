#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="/usr/local/lib/sunshine-vdisp"
BIN_PATH="/usr/local/bin/sunshine-vdisp-ctl"
CONF_PATH="/etc/sunshine-vdisp.conf"
UNIT_PATH="/etc/systemd/system/sunshine-vdisp.service"
SLEEP_PATH="/usr/lib/systemd/system-sleep/sunshine-vdisp"

DRY_RUN=0
CONNECTOR="DP-1"
PCI_ADDR=""
SOCKET_GROUP=""

usage() {
  cat <<'EOF'
用法: sudo ./install.sh [选项]

选项:
  --dry-run             仅打印将执行的操作，不改动系统
  --connector <NAME>    默认虚拟接口名（默认: DP-1）
  --pci <PCI_ADDR>      可选显卡 PCI 地址（格式 0000:00:00.0）
  --group <GROUP>       允许访问 Socket 的用户组（默认: SUDO_USER 主组）
  -h, --help            显示帮助
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --connector)
      CONNECTOR="${2:?缺少 --connector 参数}"
      shift 2
      ;;
    --pci)
      PCI_ADDR="${2:?缺少 --pci 参数}"
      shift 2
      ;;
    --group)
      SOCKET_GROUP="${2:?缺少 --group 参数}"
      shift 2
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

if ! [[ "$CONNECTOR" =~ ^[A-Za-z0-9_-]{1,32}$ ]]; then
  echo "错误: 非法接口名 '$CONNECTOR'" >&2
  exit 1
fi

if [ -n "$PCI_ADDR" ] && ! [[ "$PCI_ADDR" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$ ]]; then
  echo "错误: 非法 PCI 地址 '$PCI_ADDR'" >&2
  exit 1
fi

if [ -z "$SOCKET_GROUP" ]; then
  TARGET_USER="${SUDO_USER:-$(id -un)}"
  SOCKET_GROUP="$(id -gn "$TARGET_USER")"
fi

if [ "$DRY_RUN" -eq 0 ] && [ "$EUID" -ne 0 ]; then
  echo "错误: 安装需要 root 权限（请使用 sudo ./install.sh，或加 --dry-run 预览）" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "错误: 未找到 python3" >&2
  exit 1
fi

run_cmd() {
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

echo "安装参数:"
echo "  CONNECTOR    = $CONNECTOR"
echo "  PCI_ADDR     = ${PCI_ADDR:-<auto>}"
echo "  SOCKET_GROUP = $SOCKET_GROUP"
echo

run_cmd mkdir -p "$LIB_DIR"
run_cmd rm -rf "$LIB_DIR/sunshine_vdisp"
run_cmd cp -a "$SCRIPT_DIR/sunshine_vdisp" "$LIB_DIR/sunshine_vdisp"
if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] 清理 $LIB_DIR/sunshine_vdisp 内可能存在的 __pycache__"
else
  find "$LIB_DIR/sunshine_vdisp" -name "__pycache__" -type d -exec rm -rf {} +
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] 写入 $BIN_PATH (0755)"
else
  cat > "$BIN_PATH" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONSAFEPATH=1
export PYTHONPATH="/usr/local/lib/sunshine-vdisp${PYTHONPATH:+:$PYTHONPATH}"
exec /usr/bin/python3 -m sunshine_vdisp.ctl "$@"
EOF
  chmod 0755 "$BIN_PATH"
fi

if [ -f "$CONF_PATH" ]; then
  echo "保留已有配置: $CONF_PATH"
else
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] 生成配置 $CONF_PATH (CONNECTOR=$CONNECTOR, PCI_ADDR=${PCI_ADDR:-<auto>}, SOCKET_GROUP=$SOCKET_GROUP)"
  else
    {
      echo "# 由 sunshine-vdisp install.sh 生成"
      echo "CONNECTOR=$CONNECTOR"
      if [ -n "$PCI_ADDR" ]; then
        echo "PCI_ADDR=${PCI_ADDR,,}"
      else
        echo "# PCI_ADDR="
      fi
      echo "SOCKET_GROUP=$SOCKET_GROUP"
      echo "SOCKET_PATH=/run/sunshine-vdisp/ctl.sock"
      echo "MONITOR_NAME=SunshineVDisp"
      echo "ALLOW_OVERRIDE=false"
    } > "$CONF_PATH"
    chmod 0644 "$CONF_PATH"
  fi
fi

run_cmd install -m 0644 "$SCRIPT_DIR/systemd/sunshine-vdisp.service" "$UNIT_PATH"
run_cmd install -m 0755 "$SCRIPT_DIR/systemd/sunshine-vdisp-sleep" "$SLEEP_PATH"

run_cmd systemctl daemon-reload
run_cmd systemctl enable sunshine-vdisp.service
run_cmd systemctl restart sunshine-vdisp.service

echo
echo "安装完成。常用验证命令:"
echo "  sunshine-vdisp-ctl probe"
echo "  sunshine-vdisp-ctl status"
