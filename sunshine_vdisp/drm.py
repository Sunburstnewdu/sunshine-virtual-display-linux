"""DRM sysfs 接口发现与 kernel debugfs EDID 注入/还原。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

PCI_BDF_RE = re.compile(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]")
CARD_CONN_RE = re.compile(r"^(card\d+)-(.+)$")

DEFAULT_SYSFS_DRM = Path("/sys/class/drm")
DEFAULT_DEBUGFS_DRI = Path("/sys/kernel/debug/dri")


@dataclass(frozen=True)
class ConnectorInfo:
    """单个 DRM 显示接口的只读拓扑信息。"""

    connector: str
    card: str
    card_num: str
    pci_addr: str | None
    driver: str | None
    status: str
    sysfs_path: Path


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "unknown"


def list_connectors(sysfs_drm: Path = DEFAULT_SYSFS_DRM) -> list[ConnectorInfo]:
    """扫描 sysfs 下的所有物理/未连接 DRM 接口（跳过 Writeback）。"""
    if not sysfs_drm.is_dir():
        return []

    results: list[ConnectorInfo] = []
    for entry in sorted(sysfs_drm.iterdir(), key=lambda p: p.name):
        m = CARD_CONN_RE.match(entry.name)
        if not m:
            continue
        card, connector = m.group(1), m.group(2)
        if connector.startswith("Writeback-"):
            continue

        resolved = Path(os.path.realpath(entry))
        pci_matches = PCI_BDF_RE.findall(str(resolved))
        pci_addr = pci_matches[-1].lower() if pci_matches else None

        driver: str | None = None
        for driver_link in (
            entry / "device" / "device" / "driver",
            entry / "device" / "driver",
        ):
            if driver_link.exists():
                driver = Path(os.path.realpath(driver_link)).name
                break

        status = _read_text(entry / "status")
        results.append(
            ConnectorInfo(
                connector=connector,
                card=card,
                card_num=card.removeprefix("card"),
                pci_addr=pci_addr,
                driver=driver,
                status=status,
                sysfs_path=entry,
            )
        )
    return results


def find_connector(
    connector: str,
    pci_addr: str | None = None,
    sysfs_drm: Path = DEFAULT_SYSFS_DRM,
) -> ConnectorInfo | None:
    """按接口名（及可选 PCI 地址）定位唯一 DRM 接口。"""
    candidates = [c for c in list_connectors(sysfs_drm) if c.connector == connector]
    if pci_addr:
        target_pci = pci_addr.lower()
        candidates = [c for c in candidates if (c.pci_addr or "").lower() == target_pci]

    if not candidates:
        return None
    if len(candidates) > 1:
        cards = ", ".join(f"{c.card}({c.pci_addr or '?'})" for c in candidates)
        raise RuntimeError(
            f"检测到多个同名接口 {connector}: {cards}；请在配置中指定 PCI_ADDR"
        )
    return candidates[0]


def resolve_debugfs_dir(
    connector: str,
    pci_addr: str | None = None,
    sysfs_drm: Path = DEFAULT_SYSFS_DRM,
    debugfs_dri: Path = DEFAULT_DEBUGFS_DRI,
) -> tuple[Path, ConnectorInfo | None]:
    """解析目标接口的 debugfs 目录（优先 PCI 地址目录，避免 card 编号漂移）。"""
    info = find_connector(connector, pci_addr=pci_addr, sysfs_drm=sysfs_drm)

    probe_dirs: list[Path] = []
    effective_pci = pci_addr.lower() if pci_addr else (info.pci_addr if info else None)
    if effective_pci:
        probe_dirs.append(debugfs_dri / effective_pci / connector)
    if info is not None:
        probe_dirs.append(debugfs_dri / info.card_num / connector)

    for candidate in probe_dirs:
        if candidate.is_dir() and (candidate / "edid_override").exists() and (candidate / "force").exists():
            return candidate, info

    # 兜底：当 sysfs 未提供 pci_addr 或卡片别名不同时扫描 debugfs 目录
    if not pci_addr and debugfs_dri.is_dir():
        for d in sorted(debugfs_dri.iterdir(), key=lambda p: p.name):
            candidate = d / connector
            if candidate.is_dir() and (candidate / "edid_override").exists() and (candidate / "force").exists():
                return candidate, info

    raise FileNotFoundError(
        f"未找到可用 debugfs 接口目录（connector={connector}, pci_addr={pci_addr}）；"
        "请确认已挂载 /sys/kernel/debug 且当前用户具备 root 权限"
    )


def read_force_state(debugfs_dir: Path) -> str:
    """读取 debugfs force 当前状态（常见值: unspecified / on / off / detect）。"""
    return _read_text(debugfs_dir / "force")


def check_safe_to_inject(
    info: ConnectorInfo | None,
    debugfs_dir: Path,
    allow_override: bool = False,
) -> None:
    """防止误覆盖已接真实物理显示器的接口。"""
    if allow_override or info is None:
        return
    status = _read_text(info.sysfs_path / "status")
    force_state = read_force_state(debugfs_dir)
    if status == "connected" and force_state not in ("on",):
        raise RuntimeError(
            f"接口 {info.connector} 当前已连接真实显示器（status={status}, force={force_state}），"
            "已阻止覆盖注入"
        )


def _write_debugfs(path: Path, data: bytes) -> None:
    """写入 debugfs 节点并在失败时携带具体路径，便于定位问题节点。"""
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as exc:
        raise OSError(exc.errno, f"写入 {path} 失败: {exc.strerror}", str(path)) from exc


def inject_edid(debugfs_dir: Path, edid_bytes: bytes) -> None:
    """将 EDID 二进制写入 edid_override，强制开启接口并触发内核热插拔。"""
    if len(edid_bytes) not in (128, 256, 384, 512):
        raise ValueError(f"EDID 长度非法: {len(edid_bytes)}")

    _write_debugfs(debugfs_dir / "edid_override", edid_bytes)
    _write_debugfs(debugfs_dir / "force", b"on")

    hotplug = debugfs_dir / "trigger_hotplug"
    if hotplug.exists():
        _write_debugfs(hotplug, b"1\n")


def reset_connector(debugfs_dir: Path) -> None:
    """重置 edid_override，恢复 force=unspecified 并触发热拔出。"""
    _write_debugfs(debugfs_dir / "edid_override", b"reset")
    # 内核 drm_debugfs.c connector_write 仅接受 on / digital / off / unspecified（不接受 detect）
    _write_debugfs(debugfs_dir / "force", b"unspecified")

    hotplug = debugfs_dir / "trigger_hotplug"
    if hotplug.exists():
        _write_debugfs(hotplug, b"1\n")
