"""Tests for WorkspaceStore: categories, classify, rename, delete, edit, duplicate cleanup, undo, and CLI."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from imagesorter.fs import sha256_file
from imagesorter.scanner import execute_import, scan_source
from imagesorter.store import WorkspaceStore

RED, GREEN, BLUE, YELLOW = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)


def _make_quad_png(path: Path) -> None:
    im = Image.new("RGB", (40, 20))
    for x in range(40):
        for y in range(20):
            c = RED if x < 20 and y < 10 else GREEN if x >= 20 and y < 10 else BLUE if x < 20 else YELLOW
            im.putpixel((x, y), c)
    im.save(path, format="PNG")


class TestStoreAndOps(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="imagesorter_store_"))
        self.src = self.tmp / "src"
        self.src.mkdir()
        _make_quad_png(self.src / "IMG_20240101_100000.png")
        shutil.copy2(self.src / "IMG_20240101_100000.png", self.src / "IMG_20240102_100000_dup.png")
        Image.new("RGB", (30, 30), (50, 100, 150)).save(self.src / "IMG_20240103_100000.gif", format="GIF")

        self.ws = self.tmp / "ws"
        scan = scan_source(self.src, self.ws)
        execute_import(scan, {"duplicate_mode": "keep_all"})
        self.store = WorkspaceStore(self.ws)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_category_crud_and_classify_undo(self):
        st = self.store.state()
        self.store.create_category("美食", version=st["version"])
        with self.assertRaises(ValueError):
            self.store.create_category("美食")
        with self.assertRaises(ValueError):
            self.store.create_category("CON")
        with self.assertRaises(ValueError):
            self.store.create_category("待分类")

        # Classify item 1 -> 美食
        st = self.store.state()
        res = self.store.classify(1, "美食", version=st["version"])
        self.assertTrue(res["output_rel_path"].startswith("美食/"))
        self.assertTrue((self.ws / res["output_rel_path"]).is_file())

        # Cannot delete non-empty category
        with self.assertRaises(ValueError):
            self.store.delete_category("美食")

        # Rename category 美食 -> 佳肴
        self.store.rename_category("美食", "佳肴")
        it1 = self.store.get_item(1)
        self.assertEqual(it1["category"], "佳肴")
        self.assertTrue((self.ws / it1["output_rel_path"]).is_file())

        # Move back to unsorted, then delete empty category
        self.store.classify(1, "")
        self.store.delete_category("佳肴")
        self.assertEqual(self.store.state()["categories"], [])

        # Undo moving back to unsorted should fail safely because 佳肴 was deleted
        with self.assertRaises(ValueError):
            self.store.undo()

    def test_rename_delete_and_duplicate_cleanup_undo(self):
        # Rename + undo
        res = self.store.rename_item(1, "四色测试图")
        self.assertIn("四色测试图", res["output_rel_path"])
        self.assertTrue((self.ws / res["output_rel_path"]).is_file())
        self.store.undo()
        self.assertEqual(self.store.get_item(1)["custom_name"], "")

        # Duplicate cleanup (item 2 is dup of item 1) + single undo
        self.assertEqual(self.store.state()["duplicate_group_count"], 1)
        c_res = self.store.cleanup_duplicates()
        self.assertEqual(c_res["removed_count"], 1)
        self.assertEqual(self.store.state()["duplicate_group_count"], 0)
        self.assertEqual(self.store.get_item(2)["status"], "deleted")
        self.store.undo()
        self.assertEqual(self.store.state()["duplicate_group_count"], 1)
        self.assertEqual(self.store.get_item(2)["status"], "active")

        # Single delete + undo
        self.store.delete_item(3)
        self.assertEqual(self.store.get_item(3)["status"], "deleted")
        self.store.undo()
        self.assertEqual(self.store.get_item(3)["status"], "active")

    def test_edit_geometry_gif_reject_and_undo(self):
        orig = self.store.get_item(1)
        # Rotate 90 CW -> Flip H -> Crop top-left 10x20 (all RED)
        res = self.store.edit_item(1, [
            {"op": "rotate", "deg": 90},
            {"op": "flip", "axis": "h"},
            {"op": "crop", "x": 0, "y": 0, "w": 10, "h": 20},
        ])
        self.assertEqual((res["width"], res["height"]), (10, 20))
        edited = self.store.get_item(1)
        self.assertIsNone(edited["duplicate_group"])
        with Image.open(self.ws / edited["output_rel_path"]) as im:
            self.assertEqual(im.size, (10, 20))
            self.assertEqual(im.getpixel((2, 2)), RED)
            self.assertEqual(im.getpixel((7, 17)), RED)

        # Undo edit restores original bytes, dimensions, and duplicate_group
        self.store.undo()
        restored = self.store.get_item(1)
        self.assertEqual(restored["sha256"], orig["sha256"])
        self.assertEqual((restored["width"], restored["height"]), (40, 20))
        self.assertEqual(restored["duplicate_group"], orig["duplicate_group"])
        self.assertEqual(sha256_file(self.ws / restored["output_rel_path"]), orig["sha256"])

        # GIF edit rejected
        with self.assertRaises(ValueError):
            self.store.edit_item(3, [{"op": "rotate", "deg": 90}])

        # Stale version rejected
        with self.assertRaises(ValueError):
            self.store.edit_item(1, [{"op": "rotate", "deg": 90}], version="stale-999")

    def test_report_and_csv_export(self):
        rep = self.store.get_report()
        self.assertEqual(rep["total_active"], 3)
        csv_bytes = self.store.export_csv()
        text = csv_bytes.decode("utf-8-sig")
        self.assertIn("拍摄时间", text)
        self.assertIn("0001", text)

    def test_cli_help(self):
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ)
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PYTHONUTF8"] = "1"
        proc = subprocess.run(
            [sys.executable, "-m", "imagesorter", "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ImageSorter", proc.stdout)


if __name__ == "__main__":
    unittest.main()
