"""Tests for merging a plain image folder (third donor kind)."""
import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from imagesorter import merge_transaction as tx
from imagesorter.fs import sha256_file
from imagesorter.merge import DB, MANIFEST, MergeJob, identify
from imagesorter.scanner import execute_import, scan_source
from imagesorter.server import create_server
from imagesorter.store import WorkspaceStore


def picture(path: Path, color, fmt=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (24, 32), color).save(path, format=fmt)


def fingerprint(root: Path):
    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in root.rglob("*")
        if p.is_file() and not p.name.startswith("library.sqlite3")
    }


def make_workspace(root: Path, colors):
    src = root.with_name(root.name + "_orig")
    for day, color in enumerate(colors, 1):
        picture(src / f"IMG_202402{day:02d}_100000.png", color)
    execute_import(scan_source(src, root), {"duplicate_mode": "keep_all"})
    return src


def db_rows(root: Path):
    with closing(sqlite3.connect(root / DB)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM items ORDER BY id")]


class PlainMergeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / "target"
        self.orig = make_workspace(self.target, ["red", "blue"])
        self.orig_fp = fingerprint(self.orig)
        self.store = WorkspaceStore(self.target)
        self.addCleanup(lambda: self.store.close())
        self.store.create_category("Existing")
        self.store.rename_item(2, "原有改名")

        # Build a synthetic plain folder
        self.plain = self.root / "plain_photos"
        self.plain.mkdir()
        # Visible valid images (root & nested, JPG/PNG/GIF)
        picture(self.plain / "IMG_20240201_100000.png", "red")  # dup with target #1
        picture(self.plain / "sub/IMG_20240203_090000.jpg", "green")  # dup within plain (earlier)
        picture(self.plain / "sub/deep/IMG_20240205_090000.jpg", "green")  # dup within plain (later)
        picture(self.plain / "nested/IMG_20240204_120000.gif", "yellow")  # unique GIF
        # Hidden .trashed-* image (must be ignored, not merged, not moved)
        picture(self.plain / ".trashed-1700000000-secret.jpg", "purple")
        # Hidden / cache / underscore dirs (must be skipped)
        picture(self.plain / ".thumbnails/cache.jpg", "orange")
        picture(self.plain / "__MACOSX/mac.png", "orange")
        picture(self.plain / "@eaDir/nas.png", "orange")
        picture(self.plain / "_内部/skip.png", "orange")
        # Unsupported & broken files (must stay in place and be listed in skipped)
        (self.plain / "sample.avif").write_bytes(b"\x00\x00\x00\x1cftypavif" + b"\x00" * 32)
        (self.plain / "notes.txt").write_text("hello", encoding="utf-8")
        (self.plain / "corrupt.jpg").write_bytes(b"not a valid jpeg")
        # Empty dirs for cleanup test
        (self.plain / "空目录/子空").mkdir(parents=True)
        (self.plain / "保留目录/.hidden_keep").parent.mkdir(parents=True)
        (self.plain / "保留目录/.hidden_keep").write_text("keep", encoding="utf-8")

        self.before = self.snapshot()

    def tearDown(self):
        self.assertEqual(fingerprint(self.orig), self.orig_fp)

    def snapshot(self):
        return fingerprint(self.target), fingerprint(self.plain), db_rows(self.target)

    def scan(self, donor=None):
        job = MergeJob(self.store, donor or self.plain)
        job.scan(self.store)
        return job

    def test_identify_priority_and_errors(self):
        self.assertEqual(identify(self.target, self.plain), "plain")

        # Legacy takes precedence over plain
        legacy = self.root / "legacy_dir"
        (legacy / MANIFEST).parent.mkdir(parents=True)
        (legacy / MANIFEST).write_text("", encoding="utf-8")
        self.assertEqual(identify(self.target, legacy), "legacy")

        # Workspace takes precedence over legacy/plain
        ws = self.root / "ws_dir"
        make_workspace(ws, ["cyan"])
        (ws / MANIFEST).parent.mkdir(parents=True)
        (ws / MANIFEST).write_text("", encoding="utf-8")
        self.assertEqual(identify(self.target, ws), "workspace")

        # Invalid / overlapping paths rejected with updated message
        with self.assertRaises(ValueError) as ctx:
            identify(self.target, self.root / "not_exists")
        self.assertIn("普通图片文件夹", str(ctx.exception))

        for bad in (self.target, self.target / "Existing", self.root, self.plain / "notes.txt"):
            with self.assertRaises(ValueError):
                identify(self.target, bad)

        # Plain folder with no visible supported images must raise explicit error
        empty_plain = self.root / "empty_plain"
        empty_plain.mkdir()
        picture(empty_plain / ".trashed-only.jpg", "pink")
        (empty_plain / "only.avif").write_bytes(b"\x00\x00\x00\x1cftypavif")
        (empty_plain / "readme.txt").write_text("no images", encoding="utf-8")
        self.assertEqual(identify(self.target, empty_plain), "plain")
        with self.assertRaises(ValueError) as empty_ctx:
            self.scan(empty_plain)
        self.assertIn("没有可识别", str(empty_ctx.exception))

    def test_scan_plain_ignores_hidden_and_reports_skipped(self):
        job = self.scan()
        self.assertEqual(job.kind, "plain")
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse((self.plain / ".imagesorter").exists())

        donors = [c for c in job.candidates.values() if c["side"] == "donor"]
        donor_paths = sorted(c["path"] for c in donors)
        self.assertEqual(
            donor_paths,
            [
                "IMG_20240201_100000.png",
                "nested/IMG_20240204_120000.gif",
                "sub/IMG_20240203_090000.jpg",
                "sub/deep/IMG_20240205_090000.jpg",
            ],
        )
        # Every plain candidate goes to unsorted ("") and has no item_id
        for c in donors:
            self.assertEqual(c["category"], "")
            self.assertEqual(c["source_category"], "")
            self.assertIsNone(c["item_id"])
            self.assertEqual(c["time_source"], "filename")
            self.assertEqual(c["time_confidence"], "medium")
            self.assertEqual(c["width"], 24)
            self.assertEqual(c["height"], 32)
            self.assertEqual(c["sha256"], sha256_file(self.plain / c["path"]))

        # Hidden .trashed-* and excluded dirs are completely ignored (not in candidates, not in skipped)
        skipped_paths = {s["path"] for s in job.skipped}
        self.assertNotIn(".trashed-1700000000-secret.jpg", skipped_paths)
        self.assertIn("sample.avif", skipped_paths)
        self.assertIn("notes.txt", skipped_paths)
        self.assertIn("corrupt.jpg", skipped_paths)
        self.assertEqual(job.summary["donor_type"], "plain")
        self.assertEqual(job.summary["donor_count"], 4)
        self.assertEqual(job.summary["group_count"], 2)
        self.assertEqual(job.summary["nonduplicate_by_category"], {"": 1})

    def test_dedup_override_trash_execute_cleanup_and_undo(self):
        job = self.scan()
        # Verify default recommendations:
        # 1) Cross-dir red group recommends target item #1
        # 2) Intra-plain green group recommends earlier sub/IMG_20240203_090000.jpg
        red_group = next(
            g for g in job.groups.values()
            if any(c["side"] == "target" for c in g["candidates"])
        )
        green_group = next(g for g in job.groups.values() if g is not red_group)
        self.assertEqual(job.candidates[red_group["recommended"]]["side"], "target")
        self.assertEqual(job.candidates[green_group["recommended"]]["path"], "sub/IMG_20240203_090000.jpg")

        # Override red group to keep donor copy instead of target #1
        donor_red = next(c for c in red_group["candidates"] if c["side"] == "donor")
        keep = job.selection({red_group["group_id"]: donor_red["candidate_id"]})
        tx.execute(self.store, job, keep)
        job.phase = "done"

        # No .imagesorter created in plain donor
        self.assertFalse((self.plain / ".imagesorter").exists())
        # Target trash received target #1
        self.assertEqual(job.summary["target_trash"], 1)
        self.assertEqual(job.summary["donor_trash"], 1)
        self.assertEqual(self.store.get_item(1)["status"], "deleted")
        self.assertEqual(sha256_file(next(self.store.trash_dir.iterdir())), self.before[2][0]["sha256"])

        # Donor _删除回收站 received later green copy
        donor_trash_dir = self.plain / "_删除回收站"
        self.assertTrue(donor_trash_dir.is_dir())
        recycled = fingerprint(donor_trash_dir)
        self.assertEqual(list(recycled.values()), [self.before[1]["sub/deep/IMG_20240205_090000.jpg"]])

        # All added items are in target 待分类 (category == ""), IDs > 2, sorted by taken_at
        items = self.store.list_items(status="active", sort="time_asc")["items"]
        self.assertEqual(len(items), 4)  # target #2 + 3 added from plain
        self.assertEqual([i["taken_at"] for i in items], sorted(i["taken_at"] for i in items))
        added_items = [i for i in items if i["id"] > 2]
        self.assertEqual(len(added_items), 3)
        for it in added_items:
            self.assertEqual(it["category"], "")
            self.assertTrue(it["output_rel_path"].startswith("待分类/"))

        # Hidden .trashed-* and unsupported/corrupt files remain untouched
        for untouched in (".trashed-1700000000-secret.jpg", "sample.avif", "notes.txt", "corrupt.jpg"):
            self.assertEqual(sha256_file(self.plain / untouched), self.before[1][untouched])

        # Empty dirs cleanup: removes empty dirs, protects _删除回收站, hidden/cache, non-empty
        preview = tx.cleanup(self.store, job, preview=True)
        self.assertIn("空目录/子空", preview["paths"])
        self.assertIn("空目录", preview["paths"])
        self.assertIn("sub/deep", preview["paths"])
        self.assertIn("sub", preview["paths"])
        self.assertIn("nested", preview["paths"])
        res = tx.cleanup(self.store, job)
        self.assertEqual(res["remaining"], 0)
        self.assertFalse((self.plain / "空目录").exists())
        self.assertFalse((self.plain / "sub").exists())
        for protected_dir in ("_删除回收站", "_内部", ".thumbnails", "__MACOSX", "@eaDir", "保留目录"):
            self.assertTrue((self.plain / protected_dir).is_dir())

        # Undo restores both sides completely, including recreated empty dirs and older undo stack
        self.assertEqual(self.store.undo()["kind"], "merge")
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue((self.plain / "空目录/子空").is_dir())
        self.assertFalse((self.plain / "_删除回收站").exists())
        self.assertEqual(self.store.undo()["kind"], "rename")

    def test_failure_rollback_cold_recovery_and_swapped_root(self):
        job = self.scan()
        real_transfer = tx.transfer
        count = 0

        def fail_on_second(*args):
            nonlocal count
            count += 1
            if count == 2:
                raise OSError("模拟传输中断")
            real_transfer(*args)

        with patch.object(tx, "transfer", fail_on_second), self.assertRaises(OSError):
            tx.execute(self.store, job, job.selection({}))
        self.assertEqual(self.snapshot(), self.before)

        # Simulate crash leaving merge_pending.json -> cold recovery on reopen
        with patch.object(tx, "apply_sql", side_effect=OSError("模拟崩溃")), \
                patch.object(tx, "recover_locked", side_effect=RuntimeError("中断")):
            with self.assertRaises(RuntimeError):
                tx.execute(self.store, job, job.selection({}))
        self.assertTrue((self.target / tx.LEDGER).exists())
        self.store.close()
        self.store = WorkspaceStore(self.target)
        self.assertFalse((self.target / tx.LEDGER).exists())
        self.assertEqual(self.snapshot(), self.before)

        # Execute cleanly then swap plain donor root -> identity check must reject cleanup & undo
        tx.execute(self.store, job, job.selection({}))
        job.phase = "done"
        backup = self.root / "plain_backup"
        self.plain.rename(backup)
        self.plain.mkdir()
        (self.plain / "空目录").mkdir()
        with self.assertRaises(ValueError):
            tx.cleanup(self.store, job)
        with self.assertRaises(ValueError):
            self.store.undo()
        self.assertTrue((self.plain / "空目录").is_dir())

        # Restore original donor root -> undo succeeds
        self.plain.rename(self.root / "decoy")
        backup.rename(self.plain)
        self.assertEqual(self.store.undo()["kind"], "merge")
        self.assertEqual(self.snapshot(), self.before)

    def _start_server(self):
        self.srv, self.port = create_server(0)
        self.srv.ctx.store = self.store
        t = threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True)
        t.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def _req(self, path, body=None, expect=200, **headers):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            headers["Content-Type"] = "application/json"
            conn.request(
                "GET" if body is None else "POST",
                "/api/" + path,
                None if body is None else json.dumps(body),
                headers,
            )
            r = conn.getresponse()
            data = r.read()
            self.assertEqual(r.status, expect, data[:300])
            return data if r.getheader("Content-Type") == "image/jpeg" else json.loads(data)

    def _wait(self, url, phase):
        for _ in range(200):
            state = self._req(url)
            if state["phase"] not in ("scanning", "merging"):
                break
            time.sleep(0.01)
        self.assertEqual(state["phase"], phase, state.get("error"))
        return state

    def test_plain_http_api_and_security(self):
        self._start_server()

        # Empty plain folder scans to error phase
        empty_plain = self.root / "empty_api_plain"
        empty_plain.mkdir()
        picture(empty_plain / ".trashed-x.jpg", "pink")
        err_job = "merge/jobs/" + self._req("merge/scan", {"donor_dir": str(empty_plain)})["job_id"]
        err_state = self._wait(err_job, "error")
        self.assertIn("没有可识别", err_state["error"])

        # Normal plain folder scan
        url = "merge/jobs/" + self._req("merge/scan", {"donor_dir": str(self.plain)})["job_id"]
        ready = self._wait(url, "ready")
        summary = ready["summary"]
        self.assertEqual(summary["donor_type"], "plain")
        self.assertEqual(summary["donor_count"], 4)
        self.assertEqual(summary["group_count"], 2)
        self.assertEqual(summary["skipped_count"], 3)

        # Groups & thumb & security checks
        groups = self._req(url + "/groups?offset=0&limit=10")
        self.assertEqual(groups["total"], 2)
        donor_c = next(c for c in groups["groups"][0]["candidates"] if c["side"] == "donor")
        self.assertTrue(self._req(donor_c["thumb_url"][5:]).startswith(b"\xff\xd8"))
        self._req(url + "/thumb/%2e%2e/x", expect=400)
        self._req(url + "/execute", {"version": "wrong"}, 400)

        # Execute, preview empty dirs, cleanup, and undo
        self._req(url + "/execute", {"version": summary["version"], "selections": {}})
        done = self._wait(url, "done")
        self.assertTrue(done["can_undo"])
        self.assertEqual(done["summary"]["added"], 2)
        self.assertEqual(done["summary"]["donor_trash"], 2)
        empty_preview = self._req(url + "/empty-dirs")
        self.assertGreater(empty_preview["remaining"], 0)
        cleaned = self._req(url + "/cleanup-empty-dirs", {})
        self.assertEqual(cleaned["remaining"], 0)

        self._req("undo", {"version": done["summary"]["version"]})
        self.assertEqual(self.snapshot(), self.before)


if __name__ == "__main__":
    unittest.main()
