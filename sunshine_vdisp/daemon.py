"""Root systemd 守护进程：管理 debugfs 虚拟显示器与意外退出/关机自动清理。"""

from __future__ import annotations

import argparse
import grp
import json
import logging
import os
import select
import signal
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import drm, edid, protocol

LOG = logging.getLogger("sunshine-vdisp-daemon")


@dataclass
class ActiveDisplay:
    connector: str
    pci_addr: str | None
    debugfs_dir: Path
    width: int
    height: int
    fps: float
    watch_pid: int | None
    watch_starttime: str | None
    connected_at: float


@dataclass
class DaemonConfig:
    socket_path: Path = Path(protocol.DEFAULT_SOCKET_PATH)
    socket_group: str | None = None
    connector: str = "DP-1"
    pci_addr: str | None = None
    allow_override: bool = False
    monitor_name: str = "SunshineVDisp"
    sysfs_drm: Path = drm.DEFAULT_SYSFS_DRM
    debugfs_dri: Path = drm.DEFAULT_DEBUGFS_DRI


def sd_notify(state: str, notify_socket: str | None = None) -> bool:
    """纯标准库实现 systemd sd_notify，消除 Type=simple 启动竞态。"""
    addr = notify_socket if notify_socket is not None else os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    target = "\0" + addr[1:] if addr.startswith("@") else addr
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode("ascii"), target)
        return True
    except OSError:
        return False


def load_daemon_config(config_path: str | Path = protocol.DEFAULT_CONFIG_PATH) -> DaemonConfig:
    kv = protocol.load_kv_config(config_path)
    cfg = DaemonConfig()
    if kv.get("SOCKET_PATH"):
        cfg.socket_path = Path(kv["SOCKET_PATH"])
    if kv.get("SOCKET_GROUP"):
        cfg.socket_group = kv["SOCKET_GROUP"]
    if kv.get("CONNECTOR"):
        cfg.connector = protocol.validate_connector_name(kv["CONNECTOR"])
    if kv.get("PCI_ADDR"):
        cfg.pci_addr = protocol.validate_pci_addr(kv["PCI_ADDR"])
    if kv.get("ALLOW_OVERRIDE", "").lower() in ("1", "true", "yes"):
        cfg.allow_override = True
    if kv.get("MONITOR_NAME"):
        cfg.monitor_name = kv["MONITOR_NAME"]
    return cfg


class VDispDaemon:
    """监听 Unix Socket 并唯一持有 debugfs 写权限的服务主体。"""

    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self.active: ActiveDisplay | None = None
        self._stop_requested = False
        self._server_sock: socket.socket | None = None
        self._dead_since: float | None = None

    def _setup_socket(self) -> socket.socket:
        sock_path = self.config.socket_path
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            sock_path.unlink()

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))

        gid = -1
        if self.config.socket_group:
            try:
                gid = grp.getgrnam(self.config.socket_group).gr_gid
            except KeyError:
                LOG.warning("未找到用户组 %s，使用默认属组", self.config.socket_group)
        if gid != -1:
            os.chown(sock_path, 0, gid)
            os.chmod(sock_path, 0o660)
        else:
            os.chmod(sock_path, 0o666)

        srv.listen(8)
        srv.setblocking(False)
        self._server_sock = srv
        return srv

    def _cleanup_active(self, reason: str) -> str | None:
        if self.active is None:
            return None
        act = self.active
        LOG.info("正在清理虚拟接口 %s (%s)", act.connector, reason)
        err: str | None = None
        try:
            drm.reset_connector(act.debugfs_dir)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
            LOG.error("重置接口 %s 失败: %s", act.connector, exc)
        finally:
            self.active = None
            self._dead_since = None
        return err

    def _handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {"ok": True, "pong": True}

        if cmd == "status":
            if self.active is None:
                return {"ok": True, "active": False}
            return {
                "ok": True,
                "active": True,
                "connector": self.active.connector,
                "pci_addr": self.active.pci_addr,
                "width": self.active.width,
                "height": self.active.height,
                "fps": self.active.fps,
                "watch_pid": self.active.watch_pid,
                "connected_at": self.active.connected_at,
            }

        if cmd == "connect":
            try:
                width = int(req["width"])
                height = int(req["height"])
                fps = float(req["fps"])
                connector = protocol.validate_connector_name(
                    str(req.get("connector") or self.config.connector)
                )
                raw_pci = req.get("pci_addr") or self.config.pci_addr
                pci_addr = protocol.validate_pci_addr(str(raw_pci)) if raw_pci else None
                allow_override = bool(req.get("allow_override", self.config.allow_override))
                watch_pid = req.get("watch_pid")
                watch_starttime = req.get("watch_starttime")
                if watch_pid is not None:
                    watch_pid = int(watch_pid)
                    watch_starttime = str(watch_starttime) if watch_starttime else None
            except (KeyError, TypeError, ValueError) as exc:
                return {"ok": False, "error": f"参数错误: {exc}"}

            try:
                edid_bytes, timing = edid.generate_edid(
                    width=width,
                    height=height,
                    fps=fps,
                    monitor_name=self.config.monitor_name,
                )
                debugfs_dir, info = drm.resolve_debugfs_dir(
                    connector=connector,
                    pci_addr=pci_addr,
                    sysfs_drm=self.config.sysfs_drm,
                    debugfs_dri=self.config.debugfs_dri,
                )

                # 如果切换到了不同的接口，先还原旧接口
                if self.active and self.active.debugfs_dir != debugfs_dir:
                    self._cleanup_active("切换到新接口")

                drm.check_safe_to_inject(info, debugfs_dir, allow_override=allow_override)
                drm.inject_edid(debugfs_dir, edid_bytes)
            except Exception as exc:  # noqa: BLE001
                LOG.error("注入失败 (%s): %s", connector, exc)
                return {"ok": False, "error": str(exc)}

            self.active = ActiveDisplay(
                connector=connector,
                pci_addr=pci_addr or (info.pci_addr if info else None),
                debugfs_dir=debugfs_dir,
                width=timing.h_active,
                height=timing.v_active,
                fps=round(timing.actual_fps, 3),
                watch_pid=watch_pid,
                watch_starttime=watch_starttime,
                connected_at=time.time(),
            )
            self._dead_since = None
            LOG.info(
                "已注入 %s (%dx%d@%.3fHz, EDID=%dB)",
                connector,
                timing.h_active,
                timing.v_active,
                timing.actual_fps,
                len(edid_bytes),
            )
            return {
                "ok": True,
                "connector": connector,
                "pci_addr": self.active.pci_addr,
                "width": timing.h_active,
                "height": timing.v_active,
                "actual_fps": round(timing.actual_fps, 3),
                "edid_bytes": len(edid_bytes),
            }

        if cmd == "disconnect":
            if self.active is not None:
                err = self._cleanup_active("收到 disconnect 请求")
                if err is not None:
                    return {"ok": False, "error": err}
                return {"ok": True, "disconnected": True}
            # 若没有记录但指定了强制复位，也尝试还原目标接口
            if req.get("force_reset"):
                try:
                    connector = protocol.validate_connector_name(
                        str(req.get("connector") or self.config.connector)
                    )
                    raw_pci = req.get("pci_addr") or self.config.pci_addr
                    pci_addr = protocol.validate_pci_addr(str(raw_pci)) if raw_pci else None
                    debugfs_dir, _ = drm.resolve_debugfs_dir(
                        connector=connector,
                        pci_addr=pci_addr,
                        sysfs_drm=self.config.sysfs_drm,
                        debugfs_dri=self.config.debugfs_dri,
                    )
                    drm.reset_connector(debugfs_dir)
                    return {"ok": True, "disconnected": True}
                except Exception as exc:  # noqa: BLE001
                    LOG.error("强制重置接口失败: %s", exc)
                    return {"ok": False, "error": str(exc)}
            return {"ok": True, "disconnected": False}

        return {"ok": False, "error": f"未知命令: {cmd}"}

    def _serve_client(self, conn: socket.socket) -> None:
        conn.settimeout(2.0)
        chunks: list[bytes] = []
        total = 0
        while total < protocol.MAX_LINE_BYTES:
            data = conn.recv(4096)
            if not data:
                break
            chunks.append(data)
            total += len(data)
            if b"\n" in data:
                break

        raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not raw:
            return
        try:
            req = json.loads(raw)
            if not isinstance(req, dict):
                resp = {"ok": False, "error": "请求必须是 JSON 对象"}
            else:
                resp = self._handle_request(req)
        except json.JSONDecodeError as exc:
            resp = {"ok": False, "error": f"JSON 解析失败: {exc}"}

        conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))

    def _check_watched_process(self) -> None:
        act = self.active
        if act is None or act.watch_pid is None:
            return
        alive_start = protocol.read_proc_starttime(act.watch_pid)
        still_same = alive_start is not None and (
            act.watch_starttime is None or alive_start == act.watch_starttime
        )
        if still_same:
            self._dead_since = None
            return

        now = time.monotonic()
        if self._dead_since is None:
            self._dead_since = now
            LOG.warning("检测到被监视进程 PID=%d 已退出，1.5s 后自动清理虚拟接口", act.watch_pid)
            return
        if now - self._dead_since >= 1.5:
            self._cleanup_active(f"被监视进程 PID={act.watch_pid} 已退出")

    def request_stop(self) -> None:
        self._stop_requested = True

    def run(self) -> None:
        srv = self._setup_socket()
        sd_notify("READY=1")
        LOG.info("sunshine-vdisp 守护进程已启动: %s", self.config.socket_path)
        try:
            while not self._stop_requested:
                readable, _, _ = select.select([srv], [], [], 1.0)
                if srv in readable:
                    conn, _ = srv.accept()
                    with conn:
                        self._serve_client(conn)
                self._check_watched_process()
        finally:
            sd_notify("STOPPING=1")
            self._cleanup_active("守护进程退出")
            try:
                srv.close()
            except OSError:
                pass
            if self.config.socket_path.exists():
                try:
                    self.config.socket_path.unlink()
                except OSError:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="sunshine-vdisp root daemon")
    parser.add_argument("--config", default=protocol.DEFAULT_CONFIG_PATH, help="配置文件路径")
    parser.add_argument("--socket", help="覆盖 Unix Socket 路径")
    parser.add_argument("--group", help="覆盖 Socket 属组")
    parser.add_argument("--connector", help="覆盖默认 DRM 接口名")
    parser.add_argument("--pci", help="覆盖默认 PCI 地址")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    cfg = load_daemon_config(args.config)
    if args.socket:
        cfg.socket_path = Path(args.socket)
    if args.group:
        cfg.socket_group = args.group
    if args.connector:
        cfg.connector = protocol.validate_connector_name(args.connector)
    if args.pci:
        cfg.pci_addr = protocol.validate_pci_addr(args.pci)

    daemon = VDispDaemon(cfg)

    def _on_signal(signum: int, _frame: Any) -> None:
        LOG.info("收到信号 %d，准备停止", signum)
        daemon.request_stop()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    daemon.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
