"""用户侧控制命令（sunshine-vdisp-ctl）：连接/断开虚拟副屏、看门狗恢复、硬件探测。"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import compositor, drm, edid, protocol


def _runtime_state_dir() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/sunshine-vdisp-{os.getuid()}")
    state_dir = base / "sunshine-vdisp"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir


def parse_preset(spec: str) -> tuple[int, int, float]:
    """解析类似 '2944x1840@120' 或 '1920x1080' 的模式串。"""
    if "@" in spec:
        res_part, fps_part = spec.split("@", 1)
        fps = float(fps_part)
    else:
        res_part = spec
        fps = 60.0
    if "x" not in res_part.lower():
        raise ValueError(f"无效模式格式 {spec!r}，应为 WIDTHxHEIGHT[@FPS]")
    w_str, h_str = res_part.lower().split("x", 1)
    width, height = int(w_str), int(h_str)
    edid.validate_mode_params(width, height, fps)
    return width, height, fps


def resolve_mode(
    width: int | None,
    height: int | None,
    fps: float | None,
    preset: str | None,
    prefer_preset: bool,
    env: dict[str, str] | None = None,
) -> tuple[int, int, float]:
    """按优先级决定最终注入的分辨率与刷新率。"""
    environ = env if env is not None else os.environ

    env_w = environ.get("SUNSHINE_CLIENT_WIDTH")
    env_h = environ.get("SUNSHINE_CLIENT_HEIGHT")
    env_fps = environ.get("SUNSHINE_CLIENT_FPS")

    preset_mode = parse_preset(preset) if preset else None

    if width is not None and height is not None:
        final_w, final_h = width, height
        final_fps = fps if fps is not None else (float(env_fps) if env_fps else 60.0)
        edid.validate_mode_params(final_w, final_h, final_fps)
        return final_w, final_h, final_fps

    if prefer_preset and preset_mode is not None:
        return preset_mode

    if env_w and env_h:
        final_w = int(env_w)
        final_h = int(env_h)
        final_fps = fps if fps is not None else (float(env_fps) if env_fps else 60.0)
        edid.validate_mode_params(final_w, final_h, final_fps)
        return final_w, final_h, final_fps

    if preset_mode is not None:
        return preset_mode

    return 1920, 1080, (fps if fps is not None else 60.0)


def _save_state(state_dir: Path, state: dict[str, Any]) -> None:
    (state_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")


def _load_state(state_dir: Path) -> dict[str, Any] | None:
    p = state_dir / "state.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _clear_state(state_dir: Path) -> None:
    for fname in ("state.json", "watchdog.pid"):
        p = state_dir / fname
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def _stop_existing_watchdog(state_dir: Path) -> None:
    pid_file = state_dir / "watchdog.pid"
    if not pid_file.is_file():
        return
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    try:
        pid_file.unlink()
    except OSError:
        pass


def _spawn_watchdog(
    state_dir: Path,
    socket_path: str,
    connector: str,
    pci_addr: str | None,
    compositor_name: str,
    watch_pid: int,
    watch_starttime: str,
    disabled_outputs: list[str],
) -> None:
    _stop_existing_watchdog(state_dir)
    cmd = [
        sys.executable,
        "-m",
        "sunshine_vdisp.ctl",
        "--socket",
        socket_path,
        "_watchdog",
        "--connector",
        connector,
        "--compositor",
        compositor_name,
        "--watch-pid",
        str(watch_pid),
        "--watch-starttime",
        watch_starttime,
    ]
    if pci_addr:
        cmd.extend(["--pci", pci_addr])
    for out in disabled_outputs:
        cmd.extend(["--restore-output", out])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    (state_dir / "watchdog.pid").write_text(str(proc.pid), encoding="utf-8")


def run_connect(
    *,
    socket_path: str,
    connector: str,
    pci_addr: str | None,
    width: int,
    height: int,
    fps: float,
    mode: str,
    scale: float | None,
    backend: compositor.CompositorBackend,
    compositor_name: str = "niri",
    watch_info: tuple[int, str] | None = None,
    state_dir: Path | None = None,
    spawn_watchdog: bool = True,
) -> dict[str, Any]:
    """执行一次完整的虚拟副屏注入与合成器挂载流程。"""
    sdir = state_dir or _runtime_state_dir()
    _stop_existing_watchdog(sdir)

    saved_outputs: list[str] = []
    if mode == "exclusive":
        saved_outputs = backend.get_active_physical_outputs(exclude=connector)

    if watch_info is None:
        watch_info = protocol.find_ancestor_pid("sunshine")

    req: dict[str, Any] = {
        "cmd": "connect",
        "connector": connector,
        "width": width,
        "height": height,
        "fps": fps,
    }
    if pci_addr:
        req["pci_addr"] = pci_addr
    if watch_info is not None:
        req["watch_pid"] = watch_info[0]
        req["watch_starttime"] = watch_info[1]

    resp = protocol.send_request(socket_path, req)
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error", "守护进程注入失败"))

    actual_w = int(resp["width"])
    actual_h = int(resp["height"])
    actual_fps = float(resp["actual_fps"])

    try:
        backend.wait_for_output(connector, actual_w, actual_h, actual_fps, timeout=6.0)
        backend.enable_output(connector, actual_w, actual_h, actual_fps, scale=scale)
    except Exception:
        # 合成器激活失败时主动回滚内核接口，避免留假屏幕或关闭物理屏
        protocol.send_request(
            socket_path,
            {"cmd": "disconnect", "connector": connector, "pci_addr": pci_addr, "force_reset": True},
        )
        raise

    disabled: list[str] = []
    if mode == "exclusive" and saved_outputs:
        # 只有确认虚拟副屏已激活后，才依次关闭物理屏
        for phys in saved_outputs:
            backend.disable_output(phys)
            disabled.append(phys)

    _save_state(
        sdir,
        {
            "connector": connector,
            "pci_addr": pci_addr,
            "mode": mode,
            "disabled_outputs": disabled,
        },
    )

    if mode == "exclusive" and disabled and watch_info is not None and spawn_watchdog:
        _spawn_watchdog(
            state_dir=sdir,
            socket_path=socket_path,
            connector=connector,
            pci_addr=pci_addr,
            compositor_name=compositor_name,
            watch_pid=watch_info[0],
            watch_starttime=watch_info[1],
            disabled_outputs=disabled,
        )

    return resp


def run_disconnect(
    *,
    socket_path: str,
    connector: str,
    pci_addr: str | None,
    backend: compositor.CompositorBackend,
    daemon_only: bool = False,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """安全恢复物理屏后再向守护进程发起虚拟接口拔出。"""
    sdir = state_dir or _runtime_state_dir()

    if daemon_only:
        return protocol.send_request(
            socket_path,
            {"cmd": "disconnect", "connector": connector, "pci_addr": pci_addr, "force_reset": True},
        )

    _stop_existing_watchdog(sdir)
    state = _load_state(sdir)
    if state:
        connector = state.get("connector") or connector
        pci_addr = state.get("pci_addr") or pci_addr
        for phys in state.get("disabled_outputs", []):
            backend.enable_basic(phys)
            backend.wait_for_output_ready(phys, timeout=4.0)

    resp = protocol.send_request(
        socket_path,
        {"cmd": "disconnect", "connector": connector, "pci_addr": pci_addr, "force_reset": True},
    )
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error", "守护进程断开失败"))

    backend.wait_for_output_gone(connector, timeout=4.0)
    _clear_state(sdir)
    return resp


def _run_watchdog_loop(args: argparse.Namespace) -> int:
    stop = False

    def _on_term(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    backend = compositor.get_backend(args.compositor)
    while not stop:
        time.sleep(2.0)
        if stop:
            break

        alive_start = protocol.read_proc_starttime(args.watch_pid)
        proc_dead = alive_start is None or alive_start != args.watch_starttime
        vdisp_gone = False
        if not proc_dead:
            try:
                outputs = backend.get_outputs()
                if outputs and args.connector not in outputs:
                    vdisp_gone = True
            except Exception:  # noqa: BLE001
                pass

        if proc_dead or vdisp_gone:
            for phys in args.restore_output:
                try:
                    backend.enable_basic(phys)
                    backend.wait_for_output_ready(phys, timeout=4.0)
                except Exception:  # noqa: BLE001
                    pass
            try:
                protocol.send_request(
                    args.socket,
                    {
                        "cmd": "disconnect",
                        "connector": args.connector,
                        "pci_addr": args.pci,
                        "force_reset": True,
                    },
                )
            except Exception:  # noqa: BLE001
                pass
            _clear_state(_runtime_state_dir())
            return 0
    return 0


def _cmd_probe() -> int:
    connectors = drm.list_connectors()
    if not connectors:
        print("未在 /sys/class/drm 中发现任何显示接口。")
        return 1
    for c in connectors:
        print(
            f"{c.card:<6} connector={c.connector:<12} status={c.status:<12} "
            f"driver={c.driver or '-':<10} pci={c.pci_addr or '-'}"
        )
    return 0


def _cmd_gen_edid(args: argparse.Namespace) -> int:
    w, h, fps = resolve_mode(args.width, args.height, args.fps, args.preset, True)
    data, timing = edid.generate_edid(w, h, fps, monitor_name=args.name)
    out_path = Path(args.output)
    out_path.write_bytes(data)
    print(
        f"已生成 {out_path} ({len(data)} bytes): "
        f"{timing.h_active}x{timing.v_active}@{timing.actual_fps:.3f}Hz "
        f"pclk={timing.pixel_clock_khz}kHz"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    cfg = protocol.load_kv_config()
    default_conn = cfg.get("CONNECTOR", "DP-1")
    default_pci = cfg.get("PCI_ADDR") or None
    default_sock = cfg.get("SOCKET_PATH", protocol.DEFAULT_SOCKET_PATH)

    parser = argparse.ArgumentParser(prog="sunshine-vdisp-ctl", description="按需虚拟副屏控制工具")
    parser.add_argument("--socket", default=default_sock, help=f"守护进程 Socket（默认 {default_sock}）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_conn = sub.add_parser("connect", help="注入虚拟副屏并配置合成器输出")
    p_conn.add_argument("--connector", default=default_conn, help=f"目标接口（默认 {default_conn}）")
    p_conn.add_argument("--pci", default=default_pci, help="可选 PCI 地址（多卡存在同名接口时使用）")
    p_conn.add_argument("--width", type=int, help="指定宽度（优先于 Sunshine 环境变量）")
    p_conn.add_argument("--height", type=int, help="指定高度")
    p_conn.add_argument("--fps", type=float, help="指定刷新率")
    p_conn.add_argument("--preset", help="预设模式，如 2944x1840@120（环境变量缺失时作回退）")
    p_conn.add_argument("--prefer-preset", action="store_true", help="强制使用 --preset，忽略客户端环境变量")
    p_conn.add_argument("--mode", choices=("extend", "exclusive"), default="extend", help="extend=副屏扩展，exclusive=仅虚拟屏并关主屏")
    p_conn.add_argument("--scale", type=float, help="可选设置合成器输出缩放（未设则保留已有配置）")
    p_conn.add_argument("--compositor", choices=("niri", "none"), default="niri", help="合成器类型（默认 niri）")
    p_conn.add_argument("--no-watchdog", action="store_true", help="不启动用户侧看门狗")

    p_disc = sub.add_parser("disconnect", help="恢复物理屏并拔出虚拟副屏")
    p_disc.add_argument("--connector", default=default_conn, help=f"目标接口（默认 {default_conn}）")
    p_disc.add_argument("--pci", default=default_pci, help="可选 PCI 地址")
    p_disc.add_argument("--compositor", choices=("niri", "none"), default="niri", help="合成器类型")
    p_disc.add_argument("--daemon-only", action="store_true", help="仅通知守护进程拔出虚拟接口（供睡眠钩子使用）")

    sub.add_parser("status", help="查看当前守护进程与虚拟副屏状态")
    sub.add_parser("probe", help="免 root 扫描本机 DRM 接口与 PCI 地址")

    p_gen = sub.add_parser("gen-edid", help="离线生成并导出 EDID 二进制文件")
    p_gen.add_argument("output", help="输出 .bin 文件路径")
    p_gen.add_argument("--preset", default="1920x1080@60", help="模式串 WIDTHxHEIGHT[@FPS]")
    p_gen.add_argument("--width", type=int)
    p_gen.add_argument("--height", type=int)
    p_gen.add_argument("--fps", type=float)
    p_gen.add_argument("--name", default="SunshineVDisp", help="显示器名称")

    p_wd = sub.add_parser("_watchdog", help=argparse.SUPPRESS)
    p_wd.add_argument("--connector", required=True)
    p_wd.add_argument("--pci")
    p_wd.add_argument("--compositor", default="niri")
    p_wd.add_argument("--watch-pid", type=int, required=True)
    p_wd.add_argument("--watch-starttime", required=True)
    p_wd.add_argument("--restore-output", action="append", default=[])

    return parser


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "probe":
        return _cmd_probe()
    if args.command == "gen-edid":
        return _cmd_gen_edid(args)
    if args.command == "_watchdog":
        return _run_watchdog_loop(args)
    if args.command == "status":
        resp = protocol.send_request(args.socket, {"cmd": "status"})
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0 if resp.get("ok") else 1
    if args.command == "connect":
        w, h, fps = resolve_mode(
            args.width,
            args.height,
            args.fps,
            args.preset,
            args.prefer_preset,
        )
        backend = compositor.get_backend(args.compositor)
        resp = run_connect(
            socket_path=args.socket,
            connector=protocol.validate_connector_name(args.connector),
            pci_addr=protocol.validate_pci_addr(args.pci) if args.pci else None,
            width=w,
            height=h,
            fps=fps,
            mode=args.mode,
            scale=args.scale,
            backend=backend,
            compositor_name=args.compositor,
            spawn_watchdog=not args.no_watchdog,
        )
        print(
            f"connected {resp['connector']}: "
            f"{resp['width']}x{resp['height']}@{resp['actual_fps']}Hz "
            f"(mode={args.mode})"
        )
        return 0
    if args.command == "disconnect":
        backend = compositor.get_backend(args.compositor)
        resp = run_disconnect(
            socket_path=args.socket,
            connector=protocol.validate_connector_name(args.connector),
            pci_addr=protocol.validate_pci_addr(args.pci) if args.pci else None,
            backend=backend,
            daemon_only=args.daemon_only,
        )
        print(f"disconnected={resp.get('disconnected')}")
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except FileNotFoundError:
        print(
            f"错误: 无法连接守护进程 Socket ({args.socket})，请先确认服务已启动: systemctl status sunshine-vdisp.service",
            file=sys.stderr,
        )
        return 1
    except PermissionError:
        print(
            f"错误: 无权限访问守护进程 Socket ({args.socket})，请检查 /etc/sunshine-vdisp.conf 的 SOCKET_GROUP 设置",
            file=sys.stderr,
        )
        return 1
    except (ConnectionRefusedError, TimeoutError, ValueError, RuntimeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
