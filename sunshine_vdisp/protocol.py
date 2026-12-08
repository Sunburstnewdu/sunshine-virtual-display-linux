"""守护进程与用户侧 CLI 之间的 Unix Socket JSON 协议与辅助校验。"""

from __future__ import annotations

import json
import os
import re
import socket
from pathlib import Path
from typing import Any

DEFAULT_SOCKET_PATH = "/run/sunshine-vdisp/ctl.sock"
DEFAULT_CONFIG_PATH = "/etc/sunshine-vdisp.conf"
MAX_LINE_BYTES = 16384

CONNECTOR_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
PCI_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$")


def validate_connector_name(name: str) -> str:
    if not CONNECTOR_RE.match(name):
        raise ValueError(f"非法接口名: {name!r}")
    return name


def validate_pci_addr(pci_addr: str) -> str:
    if not PCI_RE.match(pci_addr):
        raise ValueError(f"非法 PCI 地址: {pci_addr!r}")
    return pci_addr.lower()


def load_kv_config(path: str | Path = DEFAULT_CONFIG_PATH) -> dict[str, str]:
    """读取 KEY=VALUE 配置文件（忽略注释与空行），文件不存在时返回空字典。"""
    p = Path(path)
    if not p.is_file():
        return {}
    data: dict[str, str] = {}
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip().strip('"').strip("'")
        data[key.strip()] = val
    return data


def read_proc_stat_fields(pid: int) -> tuple[str, int, str] | None:
    """读取 /proc/<pid>/stat，返回 (comm, ppid, starttime)。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    lparen = raw.find("(")
    if lparen == -1 or rparen == -1 or rparen <= lparen:
        return None
    comm = raw[lparen + 1 : rparen]
    rest = raw[rparen + 2 :].split()
    # rest[0]=state(field 3), rest[1]=ppid(field 4), ..., rest[19]=starttime(field 22)
    if len(rest) <= 19:
        return None
    try:
        ppid = int(rest[1])
    except ValueError:
        return None
    starttime = rest[19]
    return comm, ppid, starttime


def read_proc_starttime(pid: int) -> str | None:
    fields = read_proc_stat_fields(pid)
    return fields[2] if fields else None


def find_ancestor_pid(target_comm: str = "sunshine") -> tuple[int, str] | None:
    """沿父进程链向上查找指定进程名（用于 Sunshine 异常退出自动清理）。"""
    pid = os.getppid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        fields = read_proc_stat_fields(pid)
        if fields is None:
            break
        comm, ppid, starttime = fields
        if comm.lower() == target_comm.lower():
            return pid, starttime
        pid = ppid
    return None


def send_request(
    socket_path: str | Path,
    payload: dict[str, Any],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """向守护进程 Unix Socket 发送单行 JSON 请求并读取响应。"""
    sock_str = str(socket_path)
    raw_req = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    if len(raw_req) > MAX_LINE_BYTES:
        raise ValueError("请求体积超过限制")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(sock_str)
        client.sendall(raw_req)

        chunks: list[bytes] = []
        total = 0
        while total < MAX_LINE_BYTES:
            buf = client.recv(4096)
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
            if b"\n" in buf:
                break

    raw_resp = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    if not raw_resp:
        raise RuntimeError("守护进程未返回有效响应")
    resp = json.loads(raw_resp)
    if not isinstance(resp, dict):
        raise RuntimeError("守护进程响应格式异常")
    return resp
