"""DRM debugfs 解析、Unix Socket 守护进程协议与 ctl 编排单元测试。"""

from __future__ import annotations

import contextlib
import io
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from sunshine_vdisp import ctl, daemon, drm, protocol


def _create_fake_drm_tree(
    root: Path,
    *,
    card: str = "card1",
    connector: str = "DP-1",
    pci_addr: str = "0000:00:02.0",
    driver_name: str = "amdgpu",
    status: str = "disconnected",
    force: str = "unspecified",
) -> tuple[Path, Path, Path]:
    sysfs_drm = root / "sys/class/drm"
    debugfs_dri = root / "sys/kernel/debug/dri"
    dev_dir = root / f"sys/devices/pci0000:00/0000:00:08.1/{pci_addr}"
    drv_dir = root / f"sys/bus/pci/drivers/{driver_name}"
    card_dir = dev_dir / "drm" / card
    conn_real = card_dir / f"{card}-{connector}"

    sysfs_drm.mkdir(parents=True, exist_ok=True)
    debugfs_dri.mkdir(parents=True, exist_ok=True)
    drv_dir.mkdir(parents=True, exist_ok=True)
    conn_real.mkdir(parents=True, exist_ok=True)

    (conn_real / "status").write_text(f"{status}\n", encoding="utf-8")
    (dev_dir / "driver").symlink_to(drv_dir)
    (card_dir / "device").symlink_to(dev_dir)
    (conn_real / "device").symlink_to(card_dir)
    (sysfs_drm / f"{card}-{connector}").symlink_to(conn_real)

    dbg_conn = debugfs_dri / pci_addr / connector
    dbg_conn.mkdir(parents=True, exist_ok=True)
    (dbg_conn / "edid_override").write_bytes(b"")
    (dbg_conn / "force").write_text(f"{force}\n", encoding="utf-8")
    (dbg_conn / "trigger_hotplug").write_text("0\n", encoding="utf-8")
    return sysfs_drm, debugfs_dri, dbg_conn


class FakeBackend:
    """记录操作序列的模拟合成器后端。"""

    def __init__(self, *, vdisp_ready: bool = True, active_phys: list[str] | None = None) -> None:
        self.vdisp_ready = vdisp_ready
        self.active_phys = list(active_phys if active_phys is not None else ["eDP-1"])
        self.calls: list[tuple[Any, ...]] = []
        self.vdisp_present = False

    def get_outputs(self) -> dict[str, Any]:
        return {}

    def wait_for_output(
        self, connector: str, width: int, height: int, fps: float, timeout: float = 5.0
    ) -> dict[str, Any]:
        self.calls.append(("wait_for_output", connector, width, height, fps))
        if not self.vdisp_ready:
            raise TimeoutError("mock timeout")
        self.vdisp_present = True
        return {"name": connector}

    def enable_output(
        self, connector: str, width: int, height: int, fps: float, scale: float | None = None
    ) -> None:
        self.calls.append(("enable_output", connector, width, height, fps, scale))
        if not self.vdisp_ready:
            raise RuntimeError("mock enable failed")

    def disable_output(self, connector: str) -> None:
        self.calls.append(("disable_output", connector))

    def enable_basic(self, connector: str) -> None:
        self.calls.append(("enable_basic", connector))

    def wait_for_output_ready(self, connector: str, timeout: float = 4.0) -> bool:
        self.calls.append(("wait_for_output_ready", connector))
        return True

    def wait_for_output_gone(self, connector: str, timeout: float = 4.0) -> bool:
        self.calls.append(("wait_for_output_gone", connector))
        self.vdisp_present = False
        return True

    def get_active_physical_outputs(self, exclude: str) -> list[str]:
        return [o for o in self.active_phys if o != exclude]


class TestDrmAndDaemon(unittest.TestCase):
    def test_resolve_debugfs_prefers_pci_and_blocks_real_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sysfs_drm, debugfs_dri, dbg_conn = _create_fake_drm_tree(
                root, status="connected", force="unspecified"
            )
            resolved, info = drm.resolve_debugfs_dir(
                "DP-1", sysfs_drm=sysfs_drm, debugfs_dri=debugfs_dri
            )
            self.assertEqual(resolved, dbg_conn)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.driver, "amdgpu")
            with self.assertRaises(RuntimeError):
                drm.check_safe_to_inject(info, resolved, allow_override=False)

            # force=on 时允许动态更新 EDID
            (dbg_conn / "force").write_text("on\n", encoding="utf-8")
            drm.check_safe_to_inject(info, resolved, allow_override=False)

    def test_daemon_connect_status_disconnect_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sysfs_drm, debugfs_dri, dbg_conn = _create_fake_drm_tree(root)
            sock_path = root / "ctl.sock"

            cfg = daemon.DaemonConfig(
                socket_path=sock_path,
                connector="DP-1",
                sysfs_drm=sysfs_drm,
                debugfs_dri=debugfs_dri,
            )
            srv = daemon.VDispDaemon(cfg)
            t = threading.Thread(target=srv.run, daemon=True)
            t.start()
            try:
                for _ in range(50):
                    if sock_path.exists():
                        break
                    time.sleep(0.02)

                self.assertEqual(protocol.send_request(sock_path, {"cmd": "ping"}), {"ok": True, "pong": True})

                # 非法 connector / 超限分辨率被拒绝
                bad = protocol.send_request(
                    sock_path,
                    {"cmd": "connect", "connector": "../bad", "width": 1920, "height": 1080, "fps": 60},
                )
                self.assertFalse(bad["ok"])

                bad_fps = protocol.send_request(
                    sock_path,
                    {"cmd": "connect", "width": 1920, "height": 1080, "fps": 999},
                )
                self.assertFalse(bad_fps["ok"])

                # 正常注入 2944x1840@120
                ok = protocol.send_request(
                    sock_path,
                    {"cmd": "connect", "width": 2944, "height": 1840, "fps": 120},
                )
                self.assertTrue(ok["ok"], ok)
                self.assertEqual(ok["edid_bytes"], 256)
                self.assertEqual(len((dbg_conn / "edid_override").read_bytes()), 256)
                self.assertEqual((dbg_conn / "force").read_bytes(), b"on")
                self.assertEqual((dbg_conn / "trigger_hotplug").read_bytes(), b"1\n")

                st = protocol.send_request(sock_path, {"cmd": "status"})
                self.assertTrue(st["active"])
                self.assertEqual(st["width"], 2944)

                # 正常断开
                disc = protocol.send_request(sock_path, {"cmd": "disconnect"})
                self.assertTrue(disc["ok"])
                self.assertTrue(disc["disconnected"])
                self.assertEqual((dbg_conn / "edid_override").read_bytes(), b"reset")
                self.assertEqual((dbg_conn / "force").read_bytes(), b"unspecified")
            finally:
                srv.request_stop()
                t.join(timeout=3.0)

    def test_ctl_exclusive_ordering_and_failure_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sysfs_drm, debugfs_dri, dbg_conn = _create_fake_drm_tree(root)
            sock_path = root / "ctl.sock"
            state_dir = root / "state"
            state_dir.mkdir()

            cfg = daemon.DaemonConfig(
                socket_path=sock_path,
                connector="DP-1",
                sysfs_drm=sysfs_drm,
                debugfs_dri=debugfs_dri,
            )
            srv = daemon.VDispDaemon(cfg)
            t = threading.Thread(target=srv.run, daemon=True)
            t.start()
            try:
                for _ in range(50):
                    if sock_path.exists():
                        break
                    time.sleep(0.02)

                # 场景 A：虚拟屏未就绪时，绝不能关闭 eDP-1 且应主动回滚 debugfs
                failing_backend = FakeBackend(vdisp_ready=False, active_phys=["eDP-1"])
                with self.assertRaises(TimeoutError):
                    ctl.run_connect(
                        socket_path=str(sock_path),
                        connector="DP-1",
                        pci_addr=None,
                        width=2944,
                        height=1840,
                        fps=120.0,
                        mode="exclusive",
                        scale=None,
                        backend=failing_backend,
                        state_dir=state_dir,
                        spawn_watchdog=False,
                    )
                disabled_calls = [c for c in failing_backend.calls if c[0] == "disable_output"]
                self.assertEqual(disabled_calls, [])
                self.assertEqual((dbg_conn / "force").read_bytes(), b"unspecified")

                # 场景 B：exclusive 正常顺序：先激活 DP-1，再关闭 eDP-1；disconnect 先开启 eDP-1，再拔出 DP-1
                ok_backend = FakeBackend(vdisp_ready=True, active_phys=["eDP-1"])
                ctl.run_connect(
                    socket_path=str(sock_path),
                    connector="DP-1",
                    pci_addr=None,
                    width=2944,
                    height=1840,
                    fps=120.0,
                    mode="exclusive",
                    scale=None,
                    backend=ok_backend,
                    state_dir=state_dir,
                    spawn_watchdog=False,
                )
                call_names = [c[0] for c in ok_backend.calls]
                self.assertEqual(call_names, ["wait_for_output", "enable_output", "disable_output"])

                ok_backend.calls.clear()
                ctl.run_disconnect(
                    socket_path=str(sock_path),
                    connector="DP-1",
                    pci_addr=None,
                    backend=ok_backend,
                    state_dir=state_dir,
                )
                disc_names = [c[0] for c in ok_backend.calls]
                self.assertEqual(
                    disc_names,
                    ["enable_basic", "wait_for_output_ready", "wait_for_output_gone"],
                )
                self.assertEqual((dbg_conn / "force").read_bytes(), b"unspecified")
            finally:
                srv.request_stop()
                t.join(timeout=3.0)

    def test_sd_notify_sends_datagram(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            notify_path = str(Path(td) / "notify.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
                srv.bind(notify_path)
                srv.settimeout(2.0)
                sent = daemon.sd_notify("READY=1", notify_socket=notify_path)
                self.assertTrue(sent)
                data = srv.recv(128)
                self.assertEqual(data, b"READY=1")

    def test_ctl_main_friendly_missing_socket_error(self) -> None:
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc = ctl.main(["--socket", "/nonexistent/sunshine-vdisp-test.sock", "status"])
        self.assertEqual(rc, 1)
        self.assertIn("无法连接守护进程 Socket", err_buf.getvalue())

    def test_resolve_mode_precedence(self) -> None:
        env = {
            "SUNSHINE_CLIENT_WIDTH": "2560",
            "SUNSHINE_CLIENT_HEIGHT": "1600",
            "SUNSHINE_CLIENT_FPS": "120",
        }
        # 客户端环境变量优先于普通 preset
        self.assertEqual(
            ctl.resolve_mode(None, None, None, "1920x1080@60", prefer_preset=False, env=env),
            (2560, 1600, 120.0),
        )
        # prefer_preset 覆盖客户端环境变量
        self.assertEqual(
            ctl.resolve_mode(None, None, None, "2944x1840@120", prefer_preset=True, env=env),
            (2944, 1840, 120.0),
        )
        # 显式 --width/--height 最高优先级
        self.assertEqual(
            ctl.resolve_mode(3840, 2160, 120.0, "1920x1080@60", prefer_preset=True, env=env),
            (3840, 2160, 120.0),
        )


if __name__ == "__main__":
    unittest.main()
