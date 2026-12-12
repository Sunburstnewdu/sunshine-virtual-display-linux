"""纯标准库 CVT-RBv2 时序计算与 EDID 1.4 / DisplayID 2.0 生成器。"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

MIN_WIDTH = 320
MAX_WIDTH = 7680
MIN_HEIGHT = 240
MAX_HEIGHT = 4320
MIN_FPS = 24.0
MAX_FPS = 360.0

# DisplayID Type VII DTD 纵横比编码（与常见标准比例匹配，其余使用 Undefined=8）
_ASPECT_RATIOS: tuple[tuple[float, int], ...] = (
    (1.0 / 1.0, 0),
    (5.0 / 4.0, 1),
    (4.0 / 3.0, 2),
    (15.0 / 9.0, 3),
    (16.0 / 9.0, 4),
    (16.0 / 10.0, 5),
    (64.0 / 27.0, 6),
    (256.0 / 135.0, 7),
)


@dataclass(frozen=True)
class Timing:
    """显示器的完整详细时序参数。"""

    h_active: int
    h_front: int
    h_sync: int
    h_back: int
    v_active: int
    v_front: int
    v_sync: int
    v_back: int
    pixel_clock_khz: int
    h_sync_pos: bool = True
    v_sync_pos: bool = False

    @property
    def h_blank(self) -> int:
        return self.h_front + self.h_sync + self.h_back

    @property
    def h_total(self) -> int:
        return self.h_active + self.h_blank

    @property
    def v_blank(self) -> int:
        return self.v_front + self.v_sync + self.v_back

    @property
    def v_total(self) -> int:
        return self.v_active + self.v_blank

    @property
    def actual_fps(self) -> float:
        return (self.pixel_clock_khz * 1000.0) / (self.h_total * self.v_total)

    @property
    def h_freq_khz(self) -> float:
        return float(self.pixel_clock_khz) / self.h_total


def validate_mode_params(width: int, height: int, fps: float) -> None:
    """校验分辨率与刷新率边界，防止非法参数或过大时钟。"""
    if not (MIN_WIDTH <= width <= MAX_WIDTH):
        raise ValueError(f"width 必须在 {MIN_WIDTH}..{MAX_WIDTH} 之间，当前为 {width}")
    if not (MIN_HEIGHT <= height <= MAX_HEIGHT):
        raise ValueError(f"height 必须在 {MIN_HEIGHT}..{MAX_HEIGHT} 之间，当前为 {height}")
    if not math.isfinite(fps) or not (MIN_FPS <= fps <= MAX_FPS):
        raise ValueError(f"fps 必须在 {MIN_FPS}..{MAX_FPS} 之间，当前为 {fps}")


def calc_cvt_rb2(width: int, height: int, fps: float) -> Timing:
    """按 VESA CVT 1.2 Reduced Blanking v2 计算最小消隐时序，像素时钟按 10 kHz 量化。"""
    validate_mode_params(width, height, fps)

    h_front = 8
    h_sync = 32
    h_back = 40
    h_blank = h_front + h_sync + h_back  # 80 像素

    v_sync = 8
    min_v_bporch = 6
    min_vbi_us = 460.0

    h_period_est = ((1_000_000.0 / fps) - min_vbi_us) / height
    vbi_lines = int(min_vbi_us / h_period_est) + 1
    if vbi_lines < v_sync + min_v_bporch + 1:
        vbi_lines = v_sync + min_v_bporch + 1

    v_front = vbi_lines - v_sync - min_v_bporch
    v_back = min_v_bporch

    h_total = width + h_blank
    v_total = height + vbi_lines

    # Base DTD 的像素时钟分辨率为 10 kHz（DisplayID 2.0 Type VII 支持 1 kHz，统一按 10 kHz 对齐）
    pixel_clock_khz = max(10, round((h_total * v_total * fps) / 10_000.0) * 10)

    return Timing(
        h_active=width,
        h_front=h_front,
        h_sync=h_sync,
        h_back=h_back,
        v_active=height,
        v_front=v_front,
        v_sync=v_sync,
        v_back=v_back,
        pixel_clock_khz=pixel_clock_khz,
        h_sync_pos=True,
        v_sync_pos=False,
    )


def fits_base_dtd(t: Timing) -> bool:
    """判断时序是否能无损放入 18 字节 Base EDID DTD（16-bit * 10 kHz = 655.35 MHz 上限）。"""
    return (
        10 <= t.pixel_clock_khz <= 655_350
        and t.h_active <= 4095
        and t.h_blank <= 4095
        and t.v_active <= 4095
        and t.v_blank <= 4095
        and t.h_front <= 1023
        and t.h_sync <= 1023
        and t.v_front <= 63
        and t.v_sync <= 63
    )


def _edid_checksum(block: bytearray | bytes) -> bytes:
    b = bytearray(block)
    if len(b) != 128:
        raise ValueError(f"EDID 块长度必须为 128 字节，当前为 {len(b)}")
    b[127] = (256 - (sum(b[:127]) % 256)) % 256
    return bytes(b)


def _encode_manufacturer_id(code: str) -> bytes:
    if len(code) != 3 or not code.isascii() or not code.isalpha():
        raise ValueError(f"厂商 ID 必须为 3 个 ASCII 字母，当前为 {code!r}")
    c0, c1, c2 = (ord(ch) - 64 for ch in code.upper())
    val = (c0 << 10) | (c1 << 5) | c2
    return struct.pack(">H", val)


def _encode_text_descriptor(tag: int, text: str) -> bytes:
    clean = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in text)[:13]
    payload = clean.encode("ascii")
    if len(payload) < 13:
        payload += b"\x0a" + b" " * (12 - len(payload))
    return bytes((0x00, 0x00, 0x00, tag, 0x00)) + payload


def _encode_range_limits_descriptor(max_timing: Timing) -> bytes:
    min_v = 24
    max_v = max(240, math.ceil(max_timing.actual_fps))
    min_h = 15
    max_h = max(250, math.ceil(max_timing.h_freq_khz))
    max_pclk_10mhz = min(255, max(1, math.ceil(max_timing.pixel_clock_khz / 10_000.0)))

    offset_flags = 0
    if min_v > 255:
        min_v -= 255
        offset_flags |= 0x01
    if max_v > 255:
        max_v -= 255
        offset_flags |= 0x02
    if min_h > 255:
        min_h -= 255
        offset_flags |= 0x04
    if max_h > 255:
        max_h -= 255
        offset_flags |= 0x08

    min_v = min(255, min_v)
    max_v = min(255, max_v)
    min_h = min(255, min_h)
    max_h = min(255, max_h)

    return bytes(
        (
            0x00,
            0x00,
            0x00,
            0xFD,
            offset_flags,
            min_v,
            max_v,
            min_h,
            max_h,
            max_pclk_10mhz,
            0x01,  # EDID 1.4: Range Limits Only
            0x0A,
            0x20,
            0x20,
            0x20,
            0x20,
            0x20,
            0x20,
        )
    )


def _encode_base_dtd(t: Timing, h_mm: int, v_mm: int) -> bytes:
    if not fits_base_dtd(t):
        raise ValueError("时序超出 Base EDID DTD 编码范围")

    d = bytearray(18)
    struct.pack_into("<H", d, 0, t.pixel_clock_khz // 10)
    d[2] = t.h_active & 0xFF
    d[3] = t.h_blank & 0xFF
    d[4] = ((t.h_active >> 8) << 4) | ((t.h_blank >> 8) & 0x0F)

    d[5] = t.v_active & 0xFF
    d[6] = t.v_blank & 0xFF
    d[7] = ((t.v_active >> 8) << 4) | ((t.v_blank >> 8) & 0x0F)

    d[8] = t.h_front & 0xFF
    d[9] = t.h_sync & 0xFF
    d[10] = ((t.v_front & 0x0F) << 4) | (t.v_sync & 0x0F)
    d[11] = (
        ((t.h_front >> 8) << 6)
        | ((t.h_sync >> 8) << 4)
        | ((t.v_front >> 4) << 2)
        | (t.v_sync >> 4)
    )

    d[12] = h_mm & 0xFF
    d[13] = v_mm & 0xFF
    d[14] = ((h_mm >> 8) << 4) | ((v_mm >> 8) & 0x0F)
    d[15] = 0  # H border
    d[16] = 0  # V border
    d[17] = (
        0x18
        | (0x04 if t.v_sync_pos else 0x00)
        | (0x02 if t.h_sync_pos else 0x00)
    )
    return bytes(d)


def _calc_physical_size_cm(width: int, height: int) -> tuple[int, int]:
    """按 96 DPI 估算显示物理尺寸（厘米），保证 Base 块与 DTD 一致。"""
    h_cm = max(1, min(255, round((width * 25.4 / 96.0) / 10.0)))
    v_cm = max(1, min(255, round((height * 25.4 / 96.0) / 10.0)))
    return h_cm, v_cm


def _aspect_code(width: int, height: int) -> int:
    ratio = width / height
    for target, code in _ASPECT_RATIOS:
        if abs(ratio - target) < 0.015:
            return code
    return 8  # Undefined


def build_base_block(
    dtd_timing: Timing,
    max_timing: Timing,
    ext_count: int,
    monitor_name: str = "SunshineVDisp",
    serial: str = "SVDISP-0001",
) -> bytes:
    """生成 128 字节 EDID 1.4 基础块。"""
    b = bytearray(128)
    b[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    b[8:10] = _encode_manufacturer_id("SVD")
    struct.pack_into("<H", b, 10, 0x0001)  # Product ID
    struct.pack_into("<I", b, 12, 0)       # Serial Number (0 避免 edid-decode dummy 警告；字符序列号在 0xFF 描述符中)
    b[16] = 1                              # Week 1
    b[17] = 36                             # Year 2026 (1990 + 36)
    b[18] = 1                              # EDID 1.4
    b[19] = 4

    b[20] = 0xA5  # Digital, 8-bit color depth, DisplayPort
    h_cm, v_cm = _calc_physical_size_cm(dtd_timing.h_active, dtd_timing.v_active)
    b[21] = h_cm
    b[22] = v_cm
    b[23] = 120   # Gamma 2.20
    # sRGB(0x04) + Preferred Timing Mode(0x02) + Continuous Frequency=0
    b[24] = 0x06

    # 标准 sRGB 色度坐标（预计算 10-bit 值）：
    # Rx=0.640(655), Ry=0.330(338), Gx=0.300(307), Gy=0.600(614)
    # Bx=0.150(154), By=0.060(61),  Wx=0.3127(320), Wy=0.3290(337)
    b[25:35] = bytes((0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54))

    # Established Timings: none
    b[35:38] = b"\x00\x00\x00"
    # Standard Timings: 8 个未使用槽位填 0x01 0x01
    b[38:54] = b"\x01\x01" * 8

    # 4 个 18 字节描述符
    b[54:72] = _encode_base_dtd(dtd_timing, h_cm * 10, v_cm * 10)
    b[72:90] = _encode_text_descriptor(0xFC, monitor_name)
    b[90:108] = _encode_text_descriptor(0xFF, serial)
    b[108:126] = _encode_range_limits_descriptor(max_timing)

    b[126] = ext_count
    return _edid_checksum(b)


def _pack_displayid2_xy(x: float, y: float) -> bytes:
    """将 CIE 1931 色度坐标编码为 DisplayID 2.0 的 12-bit 双通道紧凑格式（3 字节）。"""
    xi = max(0, min(4095, round(x * 4096.0)))
    yi = max(0, min(4095, round(y * 4096.0)))
    return bytes((xi & 0xFF, ((xi >> 8) & 0x0F) | ((yi & 0x0F) << 4), (yi >> 4) & 0xFF))


def build_displayid_extension(
    timing: Timing,
    preferred: bool = True,
    monitor_name: str = "SunshineVDisp",
) -> bytes:
    """生成 128 字节 DisplayID 2.0 扩展块（含 Product ID、Display Parameters、Interface Features 与 Type VII DTD）。"""
    if not (1 <= timing.pixel_clock_khz <= 0x1000000):
        raise ValueError(f"像素时钟超出 DisplayID Type VII 范围: {timing.pixel_clock_khz} kHz")

    clean_name = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in monitor_name)[:13]
    name_bytes = clean_name.encode("ascii") or b"SunshineVDisp"

    # 1) Product Identification Data Block (0x20)：使用标准 VESA OUI (3A-02-92)，兼容新旧版本 edid-decode
    pid_payload = (
        b"\x3a\x02\x92"
        + struct.pack("<HI", 0x0001, 0)
        + bytes((1, 26, len(name_bytes)))  # Week 1, Year 2026 (2000 + 26)
        + name_bytes
    )
    pid_blk = bytes((0x20, 0x00, len(pid_payload))) + pid_payload

    # 2) Display Parameters Data Block (0x21)：29 字节载荷，尺寸与 Base EDID 严格一致（0.1 mm 单位）
    h_cm, v_cm = _calc_physical_size_cm(timing.h_active, timing.v_active)
    dp = bytearray(3 + 29)
    dp[0] = 0x21
    dp[1] = 0x00
    dp[2] = 29
    struct.pack_into("<HHHH", dp, 3, h_cm * 100, v_cm * 100, timing.h_active, timing.v_active)
    dp[11] = 0x08  # Guidance luminance, CIE 1931
    dp[12:15] = _pack_displayid2_xy(0.640, 0.330)
    dp[15:18] = _pack_displayid2_xy(0.300, 0.600)
    dp[18:21] = _pack_displayid2_xy(0.150, 0.060)
    dp[21:24] = _pack_displayid2_xy(0.3127, 0.3290)
    struct.pack_into("<eee", dp, 24, 300.0, 300.0, 0.1)
    dp[30] = 0x01  # Native color depth: 8 bpc
    dp[31] = 120   # Native Gamma EOTF: 2.20

    # 3) Display Interface Features Data Block (0x26)：9 字节载荷，RGB 8 bpc + sRGB
    dif_blk = bytes((0x26, 0x00, 9, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00))

    # 4) Video Timing Modes Type VII - Detailed Timings Data Block (0x22)：像素时钟精度为 1 kHz
    dtd = bytearray(20)
    raw_pc = timing.pixel_clock_khz - 1
    dtd[0] = raw_pc & 0xFF
    dtd[1] = (raw_pc >> 8) & 0xFF
    dtd[2] = (raw_pc >> 16) & 0xFF
    dtd[3] = (0x80 if preferred else 0x00) | _aspect_code(timing.h_active, timing.v_active)
    struct.pack_into("<H", dtd, 4, timing.h_active - 1)
    struct.pack_into("<H", dtd, 6, timing.h_blank - 1)
    struct.pack_into("<H", dtd, 8, (timing.h_front - 1) | (0x8000 if timing.h_sync_pos else 0))
    struct.pack_into("<H", dtd, 10, timing.h_sync - 1)
    struct.pack_into("<H", dtd, 12, timing.v_active - 1)
    struct.pack_into("<H", dtd, 14, timing.v_blank - 1)
    struct.pack_into("<H", dtd, 16, (timing.v_front - 1) | (0x8000 if timing.v_sync_pos else 0))
    struct.pack_into("<H", dtd, 18, timing.v_sync - 1)
    dtd_blk = bytes((0x22, 0x00, 20)) + bytes(dtd)

    blocks = pid_blk + bytes(dp) + dif_blk + dtd_blk
    ext = bytearray(128)
    ext[0] = 0x70  # DisplayID Extension Block Tag
    ext[1] = 0x20  # DisplayID Version 2.0
    ext[2] = len(blocks)
    ext[3] = 0x04  # Primary Use Case: Desktop productivity display
    ext[4] = 0x00  # Extension count
    ext[5 : 5 + len(blocks)] = blocks

    chk_idx = 5 + len(blocks)
    ext[chk_idx] = (256 - (sum(ext[1:chk_idx]) % 256)) % 256
    return _edid_checksum(ext)


def generate_edid(
    width: int,
    height: int,
    fps: float,
    monitor_name: str = "SunshineVDisp",
    serial: str = "SVDISP-0001",
) -> tuple[bytes, Timing]:
    """根据目标分辨率与刷新率动态生成合法 EDID（128B EDID 1.4 或 256B DisplayID 2.0）。"""
    target = calc_cvt_rb2(width, height, fps)
    if fits_base_dtd(target):
        base = build_base_block(
            dtd_timing=target,
            max_timing=target,
            ext_count=0,
            monitor_name=monitor_name,
            serial=serial,
        )
        return base, target

    # 超过 655.35 MHz 或 Base DTD 字段范围时，Base 块放安全 60 Hz 兜底时序，真实目标放入 DisplayID 2.0
    if width <= 4095 and height <= 4095:
        fallback = calc_cvt_rb2(width, height, 60.0)
        if not fits_base_dtd(fallback):
            fallback = calc_cvt_rb2(1920, 1080, 60.0)
    else:
        fallback = calc_cvt_rb2(1920, 1080, 60.0)

    base = build_base_block(
        dtd_timing=fallback,
        max_timing=target,
        ext_count=1,
        monitor_name=monitor_name,
        serial=serial,
    )
    ext = build_displayid_extension(target, preferred=True, monitor_name=monitor_name)
    return base + ext, target
