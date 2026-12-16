"""Tests for timestamp extraction, sorting, and output naming."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from imagesorter.scanner import build_base_filename, detect_timestamp, parse_exif_datetime, parse_filename_datetime


class TestTimeAndNaming(unittest.TestCase):
    def test_exif_priority_and_invalid(self):
        p = Path("dummy.jpg")
        dt, src, conf = detect_timestamp(p, {
            "DateTimeOriginal": "2024:05:01 10:20:30",
            "DateTimeDigitized": "2024:05:02 10:20:30",
            "DateTime": "2024:05:03 10:20:30",
        })
        self.assertEqual((dt, src, conf), ("2024-05-01 10:20:30", "exif_original", "high"))

        dt, src, conf = detect_timestamp(p, {
            "DateTimeOriginal": "0000:00:00 00:00:00",
            "DateTimeDigitized": "2024:05:02 11:22:33",
        })
        self.assertEqual((dt, src, conf), ("2024-05-02 11:22:33", "exif_digitized", "high"))

        dt, src, conf = detect_timestamp(p, {"DateTime": "2024:05:03 12:34:56"})
        self.assertEqual((dt, src, conf), ("2024-05-03 12:34:56", "exif_datetime", "medium"))
        self.assertIsNone(parse_exif_datetime("2024:99:99 00:00:00"))

    def test_filename_patterns(self):
        cases = {
            "IMG_20230715_192021_123.jpg": "2023-07-15 19:20:21",
            "Screenshot_2024-03-08-09-10-11.png": "2024-03-08 09:10:11",
            "Screenshot_20240308-091011.png": "2024-03-08 09:10:11",
            "QQ_2022-11-12_23-59-58.jpg": "2022-11-12 23:59:58",
            "QQ截图20210601123045.png": "2021-06-01 12:30:45",
            "CamScanner 04-15-2023 08.45.jpg": "2023-04-15 08:45:00",
            "trip_2020-10-01.jpg": "2020-10-01 00:00:00",
        }
        for name, expected in cases.items():
            self.assertEqual(parse_filename_datetime(name), expected, name)
        # 13-digit ms timestamp
        ms_dt = parse_filename_datetime("Camera_XHS_1700000000000.jpg")
        self.assertIsNotNone(ms_dt)
        self.assertTrue(ms_dt.startswith("2023-11-"))

    def test_filesystem_fallback_and_output_name(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "random_pic.png"
            Image.new("RGB", (20, 20), (10, 20, 30)).save(p)
            dt, src, conf = detect_timestamp(p, {})
            self.assertIsNotNone(dt)
            self.assertEqual((src, conf), ("filesystem", "low"))

        self.assertEqual(
            build_base_filename("2025-01-02 03:04:05", "cat.jpg", "abcdef12"),
            "2025-01-02_03-04-05__cat.jpg",
        )
        self.assertEqual(
            build_base_filename(None, "cat.jpg", "abcdef12"),
            "9999-99-99_00-00-00__时间未知__cat.jpg",
        )


if __name__ == "__main__":
    unittest.main()
