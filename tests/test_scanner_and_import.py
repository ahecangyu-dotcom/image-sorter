"""Tests for two-stage scanning, existing category detection, duplicates, and import."""

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from imagesorter.fs import sha256_file
from imagesorter.scanner import execute_import, scan_source
from imagesorter.store import WorkspaceStore


def _save_rgb(path: Path, color: tuple[int, int, int], size=(32, 24), fmt="JPEG"):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format=fmt)


class TestScannerAndImport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="imagesorter_scan_"))
        self.src = self.tmp / "source"
        self.src.mkdir()
        # Unsorted root images + duplicate
        _save_rgb(self.src / "IMG_20240101_100000.jpg", (255, 0, 0))
        shutil.copy2(self.src / "IMG_20240101_100000.jpg", self.src / "IMG_20240102_100000_dup.jpg")
        # Existing first-level category folders
        _save_rgb(self.src / "风景" / "IMG_20240201_100000.jpg", (0, 255, 0))
        _save_rgb(self.src / "宠物" / "IMG_20240301_100000.png", (0, 0, 255), fmt="PNG")
        # Invalid category folder name (starts with _)
        _save_rgb(self.src / "_temp_dir" / "IMG_20240401_100000.jpg", (100, 100, 100))
        # Excluded cache folder & non-image & corrupt image
        _save_rgb(self.src / ".thumbnails" / "cache.jpg", (10, 10, 10))
        (self.src / "notes.txt").write_text("hello", encoding="utf-8")
        (self.src / "broken.jpg").write_bytes(b"not-a-valid-jpeg")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_does_not_create_workspace_and_detects_cats_and_dups(self):
        ws = self.tmp / "ws_scan"
        scan = scan_source(self.src, ws)
        self.assertFalse(ws.exists(), "scan_source must not create workspace before confirmation")
        s = scan.summary()
        self.assertEqual(s["supported_count"], 5)
        self.assertEqual(s["skipped_non_image"], 1)
        self.assertEqual(s["error_count"], 1)
        self.assertEqual(s["duplicate_summary"]["group_count"], 1)
        self.assertEqual(s["duplicate_summary"]["extra_count"], 1)
        cat_names = [c["name"] for c in s["detected_categories"]]
        self.assertEqual(cat_names, ["宠物", "风景"])
        rej_names = [c["name"] for c in s["rejected_category_dirs"]]
        self.assertIn("_temp_dir", rej_names)

    def test_import_keep_one_and_keep_categories_source_readonly(self):
        ws = self.tmp / "ws_keep_one"
        before_shas = {str(p.relative_to(self.src)): sha256_file(p) for p in self.src.rglob("*") if p.is_file()}
        scan = scan_source(self.src, ws)
        rep = execute_import(scan, {
            "import_categories": ["风景", "宠物"],
            "keep_category_assignment": True,
            "duplicate_mode": "keep_one",
        })
        self.assertEqual(rep["imported_count"], 4)
        self.assertEqual(len(rep["skipped_duplicates"]), 1)

        after_shas = {str(p.relative_to(self.src)): sha256_file(p) for p in self.src.rglob("*") if p.is_file()}
        self.assertEqual(before_shas, after_shas, "source directory must remain completely untouched")

        store = WorkspaceStore(ws)
        try:
            st = store.state()
            self.assertEqual(st["total_active"], 4)
            self.assertEqual(st["unsorted_count"], 2)  # 1 root + 1 from _temp_dir
            self.assertEqual(st["duplicate_group_count"], 0)
            cat_map = {c["name"]: c["count"] for c in st["categories"]}
            self.assertEqual(cat_map, {"风景": 1, "宠物": 1})
        finally:
            store.close()

    def test_import_keep_all_and_empty_cats_only(self):
        ws = self.tmp / "ws_keep_all"
        scan = scan_source(self.src, ws)
        execute_import(scan, {
            "import_categories": ["风景"],
            "keep_category_assignment": False,
            "duplicate_mode": "keep_all",
        })
        store = WorkspaceStore(ws)
        try:
            st = store.state()
            self.assertEqual(st["total_active"], 5)
            self.assertEqual(st["unsorted_count"], 5)
            self.assertEqual(st["duplicate_group_count"], 1)
            self.assertEqual(st["categories"], [{"name": "风景", "count": 0}])
        finally:
            store.close()

    def test_invalid_workspace_paths_rejected(self):
        with self.assertRaises(ValueError):
            scan_source(self.src, self.src / "inside_source")
        non_empty = self.tmp / "non_empty"
        non_empty.mkdir()
        (non_empty / "a.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            scan_source(self.src, non_empty)

    def test_cancel_cleans_up_workspace(self):
        ws = self.tmp / "ws_cancel"
        scan = scan_source(self.src, ws)
        ev = threading.Event()
        ev.set()
        with self.assertRaises(InterruptedError):
            execute_import(scan, cancel_event=ev)
        self.assertFalse(ws.exists())


if __name__ == "__main__":
    unittest.main()
