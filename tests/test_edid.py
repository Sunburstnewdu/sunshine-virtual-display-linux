"""CVT-RBv2、EDID 1.4 与 DisplayID 2.0 单元测试（含真实 edid-decode --check 校验）。"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from sunshine_vdisp import edid


class TestEdidGeneration(unittest.TestCase):
    def test_cvt_rb2_2944x1840_120(self) -> None:
        timing = edid.calc_cvt_rb2(2944, 1840, 120.0)
        self.assertEqual(timing.h_active, 2944)
        self.assertEqual(timing.v_active, 1840)
        self.assertEqual(timing.h_blank, 80)
        self.assertFalse(edid.fits_base_dtd(timing))
        self.assertAlmostEqual(timing.actual_fps, 120.0, delta=0.1)

    def test_base_edid_for_1080p60(self) -> None:
        raw, timing = edid.generate_edid(1920, 1080, 60.0)
        self.assertEqual(len(raw), 128)
        self.assertTrue(edid.fits_base_dtd(timing))
        self.assertEqual(sum(raw) % 256, 0)
        self.assertEqual(raw[126], 0)

    def test_displayid_extension_for_high_clock(self) -> None:
        raw, _ = edid.generate_edid(2944, 1840, 120.0)
        self.assertEqual(len(raw), 256)
        self.assertEqual(sum(raw[:128]) % 256, 0)
        self.assertEqual(sum(raw[128:256]) % 256, 0)
        self.assertEqual(raw[126], 1)
        self.assertEqual(raw[128], 0x70)
        self.assertEqual(raw[129], 0x20)
        section_len = raw[130]
        # DisplayID section checksum: ext[1 .. 5 + section_len] sums to 0 mod 256
        self.assertEqual(sum(raw[129 : 128 + 5 + section_len + 1]) % 256, 0)

    def test_validation_rejects_out_of_range(self) -> None:
        with self.assertRaises(ValueError):
            edid.generate_edid(100, 100, 60.0)
        with self.assertRaises(ValueError):
            edid.generate_edid(1920, 1080, 500.0)

    @unittest.skipUnless(shutil.which("edid-decode"), "系统未安装 edid-decode")
    def test_edid_decode_check_zero_warnings_and_failures(self) -> None:
        cases = [
            (2944, 1840, 120.0, 256),
            (3200, 1440, 120.0, 256),
            (1920, 1080, 60.0, 128),
            (2560, 1600, 120.0, 256),
            (3840, 2160, 120.0, 256),
            (2560, 1440, 144.0, 256),
            (1080, 2400, 120.0, 256),
        ]
        with tempfile.TemporaryDirectory() as td:
            for w, h, fps, expected_len in cases:
                with self.subTest(mode=f"{w}x{h}@{fps}"):
                    raw, _ = edid.generate_edid(w, h, fps)
                    self.assertEqual(len(raw), expected_len)
                    path = Path(td) / f"{w}x{h}_{int(fps)}.bin"
                    path.write_bytes(raw)
                    res = subprocess.run(
                        ["edid-decode", "--check", str(path)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    combined = res.stdout + "\n" + res.stderr
                    self.assertEqual(res.returncode, 0, f"edid-decode 失败:\n{combined}")
                    self.assertIn("EDID conformity: PASS", combined, combined)
                    self.assertNotIn("Warnings:", combined, combined)
                    self.assertNotIn("Failures:", combined, combined)


if __name__ == "__main__":
    unittest.main()
