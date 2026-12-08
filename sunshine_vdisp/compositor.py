"""Wayland 合成器适配层（当前内置 niri 与 none 后端）。"""

from __future__ import annotations

import json
import subprocess
import time
from typing import Any, Protocol


class CompositorBackend(Protocol):
    """合成器输出控制抽象接口。"""

    def get_outputs(self) -> dict[str, Any]: ...

    def wait_for_output(
        self, connector: str, width: int, height: int, fps: float, timeout: float = 5.0
    ) -> dict[str, Any]: ...

    def enable_output(
        self,
        connector: str,
        width: int,
        height: int,
        fps: float,
        scale: float | None = None,
    ) -> None: ...

    def disable_output(self, connector: str) -> None: ...

    def enable_basic(self, connector: str) -> None: ...

    def wait_for_output_ready(self, connector: str, timeout: float = 4.0) -> bool: ...

    def wait_for_output_gone(self, connector: str, timeout: float = 4.0) -> bool: ...

    def get_active_physical_outputs(self, exclude: str) -> list[str]: ...


def _pick_best_mode(
    modes: list[dict[str, Any]], width: int, height: int, fps: float
) -> dict[str, Any] | None:
    matching = [m for m in modes if m.get("width") == width and m.get("height") == height]
    if not matching:
        return None
    return min(matching, key=lambda m: abs((m.get("refresh_rate", 0) / 1000.0) - fps))


class NiriBackend:
    """通过 `niri msg` 管理输出启用、模式匹配与物理屏保护恢复。"""

    def _run(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["niri", "msg", *args],
            check=check,
            text=True,
            capture_output=True,
        )

    def get_outputs(self) -> dict[str, Any]:
        res = self._run(["--json", "outputs"])
        data = json.loads(res.stdout)
        if not isinstance(data, dict):
            raise RuntimeError("niri msg --json outputs 返回格式异常")
        return data

    def wait_for_output(
        self, connector: str, width: int, height: int, fps: float, timeout: float = 5.0
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last_outputs: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last_outputs = self.get_outputs()
            out = last_outputs.get(connector)
            if out and _pick_best_mode(out.get("modes", []), width, height, fps):
                return out
            time.sleep(0.1)

        if connector in last_outputs:
            raise TimeoutError(
                f"niri 已识别 {connector}，但未出现目标模式 {width}x{height}@{fps:.2f}"
            )
        raise TimeoutError(f"等待 {timeout:.1f}s 后 niri 仍未检测到 {connector}")

    def enable_output(
        self,
        connector: str,
        width: int,
        height: int,
        fps: float,
        scale: float | None = None,
    ) -> None:
        self._run(["output", connector, "on"])
        outputs = self.get_outputs()
        out = outputs.get(connector)
        if not out:
            raise RuntimeError(f"开启后仍未在 niri 中找到 {connector}")

        modes = out.get("modes", [])
        target_mode = _pick_best_mode(modes, width, height, fps)
        if target_mode is None:
            raise RuntimeError(f"{connector} 没有可用模式 {width}x{height}@{fps:.2f}")

        cur_idx = out.get("current_mode")
        cur_mode = modes[cur_idx] if isinstance(cur_idx, int) and 0 <= cur_idx < len(modes) else None
        if cur_mode != target_mode:
            refresh_hz = target_mode["refresh_rate"] / 1000.0
            self._run(["output", connector, "mode", f"{width}x{height}@{refresh_hz:.3f}"])

        if scale is not None:
            self._run(["output", connector, "scale", str(scale)])

        if not self.wait_for_output_ready(connector, timeout=4.0):
            raise RuntimeError(f"已执行开启命令，但 {connector} 未进入激活渲染状态")

    def disable_output(self, connector: str) -> None:
        self._run(["output", connector, "off"])

    def enable_basic(self, connector: str) -> None:
        self._run(["output", connector, "on"])

    def wait_for_output_ready(self, connector: str, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            out = self.get_outputs().get(connector)
            if out and out.get("logical") is not None and out.get("current_mode") is not None:
                return True
            time.sleep(0.1)
        return False

    def wait_for_output_gone(self, connector: str, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if connector not in self.get_outputs():
                return True
            time.sleep(0.1)
        return False

    def get_active_physical_outputs(self, exclude: str) -> list[str]:
        outputs = self.get_outputs()
        return [
            name
            for name, info in outputs.items()
            if name != exclude and info.get("current_mode") is not None
        ]


class NoneBackend:
    """无合成器控制后端（仅保留给非 Wayland/自定义脚本场景）。"""

    def get_outputs(self) -> dict[str, Any]:
        return {}

    def wait_for_output(
        self, connector: str, width: int, height: int, fps: float, timeout: float = 5.0
    ) -> dict[str, Any]:
        return {"name": connector}

    def enable_output(
        self,
        connector: str,
        width: int,
        height: int,
        fps: float,
        scale: float | None = None,
    ) -> None:
        return None

    def disable_output(self, connector: str) -> None:
        return None

    def enable_basic(self, connector: str) -> None:
        return None

    def wait_for_output_ready(self, connector: str, timeout: float = 4.0) -> bool:
        return True

    def wait_for_output_gone(self, connector: str, timeout: float = 4.0) -> bool:
        return True

    def get_active_physical_outputs(self, exclude: str) -> list[str]:
        return []


def get_backend(name: str) -> CompositorBackend:
    if name == "niri":
        return NiriBackend()
    if name == "none":
        return NoneBackend()
    raise ValueError(f"不支持的合成器后端: {name}")
