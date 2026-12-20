"""Synthetic fixtures only. Compare file bytes as well as both sides' rows."""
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
from imagesorter.merge import MergeJob, active_rows, DB, MANIFEST
from imagesorter.scanner import execute_import, scan_source
from imagesorter.server import create_server
from imagesorter.store import WorkspaceStore


def picture(path, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (20, 30), color).save(path)


def fingerprint(root):
    return {p.relative_to(root).as_posix(): sha256_file(p) for p in root.rglob("*")
            if p.is_file() and not p.name.startswith("library.sqlite3")}


def workspace(root, colors):
    src = root.with_name(root.name + "_original")
    for day, color in enumerate(colors, 1):
        picture(src / f"IMG_202401{day:02d}_120000.png", color)
    execute_import(scan_source(src, root), {"duplicate_mode": "keep_all"})
    return src


def rows(root):
    with closing(sqlite3.connect(root / DB)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM items ORDER BY id")]


class MergeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / "target"
        self.original = workspace(self.target, ["red", "red", "blue"])
        self.orig_hash = fingerprint(self.original)
        self.store = WorkspaceStore(self.target)
        self.addCleanup(lambda: self.store.close())
        self.store.create_category("Cats")
        self.store.rename_item(3, "先前改名")
        self.donor = self.root / "旧版 (合成)"
        self.manifest = self.donor / MANIFEST
        self.manifest.parent.mkdir(parents=True)
        items = []
        for rel, cat, day, color in [
            ("cats/red.png", "cats", 2, "red"), ("风景/same.png", "风景", 5, "green"),
            ("新建/early.png", "新建", 4, "green"), ("其他_待确认/a.png", "其他/待确认", 6, "yellow"),
            ("风景/lost.png", "", 7, None), ("风景/b.png", "bad/name", 8, "black")
        ]:
            if color:
                picture(self.donor / rel, color)
            items.append(dict(输出相对路径=rel.upper().replace("/", "\\"), 文件名="原图.png",
                              主分类=cat, 自定义名="自定义", 拍摄时间=f"2024-01-{day:02d} 08:00:00",
                              时间来源="文件名" if day == 4 else "EXIF-拍摄时间",
                              时间可信度="中" if day == 4 else "高", SHA256="wrong"))
        self.manifest.write_text("\n".join(json.dumps(item) for item in items), encoding="utf8")
        picture(self.donor / "IMG_20240102_150000.png", "pink")
        picture(self.donor / "_工作/hidden.png", "purple")
        picture(self.donor / ".cache/hidden.png", "purple")
        picture(self.donor / "broken.png", "orange")
        (self.donor / "broken.png").write_bytes(b"broken")
        picture(self.donor / "unsupported.bmp", "white")
        for folder in ("空/嵌套", "保留", "_报告", ".imagesorter", "@eaDir", ".git"):
            (self.donor / folder).mkdir(parents=True)
        (self.donor / "保留/.hidden").touch()
        self.before = self.snapshot()

    def tearDown(self):
        self.assertEqual(fingerprint(self.original), self.orig_hash)

    def snapshot(self):
        return fingerprint(self.target), fingerprint(self.donor), rows(self.target)

    def scan(self, donor=None):
        job = MergeJob(self.store, donor or self.donor)
        job.scan(self.store)
        return job

    def test_manifest_groups_cleanup_and_undo(self):
        job = self.scan()
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(job.summary["counts"], dict(missing=1, extra=1, error=1, unsupported=1))
        self.assertTrue(any("SHA256" in s for s in job.warnings))
        self.assertTrue(any("非法分类" in s for s in job.warnings))
        self.assertEqual(len(job.groups), 2)
        self.assertEqual(len(job.candidates), 9)
        recommended = [job.candidates[g["recommended"]] for g in job.groups.values()]
        self.assertEqual([r["item_id"] for r in recommended], [1, None])
        self.assertEqual(recommended[1]["path"], "新建/early.png")
        self.assertEqual(recommended[1]["time_confidence"], "medium")
        self.assertEqual(recommended[1]["time_source"], "filename")
        tx.execute(self.store, job, job.selection({}))
        job.phase = "done"
        self.assertEqual(job.summary["target_trash"], 1)
        self.assertEqual(job.summary["donor_trash"], 2)
        self.assertEqual(self.store.state()["total_active"], 6)
        self.assertEqual(self.store.get_item(1)["output_rel_path"], self.before[2][0]["output_rel_path"])
        self.assertEqual(self.store.get_item(2)["status"], "deleted")
        self.assertEqual(sha256_file(next(self.store.trash_dir.iterdir())), self.before[2][1]["sha256"])
        self.assertEqual(self.store.state()["duplicate_group_count"], 0)
        recycled = fingerprint(self.donor / "_删除回收站")
        self.assertCountEqual(recycled.values(), [self.before[1][p] for p in ("cats/red.png", "风景/same.png")])
        self.assertTrue((self.donor / "新建").is_dir())
        preview = tx.cleanup(self.store, job, True)
        self.assertIn("空/嵌套", preview["paths"])
        self.assertIn("空", preview["paths"])
        self.assertIn("新建", preview["paths"])
        result = tx.cleanup(self.store, job)
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["removed"], preview["remaining"])
        self.assertEqual(tx.cleanup(self.store, job)["removed"], 0)
        self.assertFalse((self.donor / "空").exists())
        for name in ("_工作", "_报告", "_索引", ".imagesorter", ".git", "保留", "@eaDir"):
            self.assertTrue((self.donor / name).is_dir())
        self.assertEqual(fingerprint(self.donor / "_删除回收站"), recycled)
        self.assertEqual(self.before[1][MANIFEST], sha256_file(self.manifest))
        self.assertEqual(self.store.undo()["kind"], "merge")
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue((self.donor / "空/嵌套").is_dir())
        self.assertFalse((self.target / "新建").exists())
        self.assertEqual(self.store.undo()["kind"], "rename")

    def test_workspace_both_sides(self):
        donor = self.root / "other"
        source = workspace(donor, ["red", "orange", "orange", "cyan"])
        untouched = fingerprint(source)
        with closing(WorkspaceStore(donor)) as other:
            other.create_category("New")
            other.classify(1, "New")
            other.rename_item(1, "来源")
            item = other.get_item(1)
            other.conn.execute("UPDATE items SET sha256='stale' WHERE id=1")
            other.conn.execute("UPDATE items SET output_rel_path='待分类/missing.png' WHERE id=4")
            other.conn.commit()
        before = rows(donor), fingerprint(donor)
        job = self.scan(donor)
        self.assertEqual(job.counts["missing"], 1)
        self.assertTrue(job.warnings)
        c = next(c for c in job.candidates.values() if c["side"] == "donor" and c["item_id"] == 1)
        keep = job.selection({c["group_id"]: c["candidate_id"]})
        tx.execute(self.store, job, keep)
        with closing(WorkspaceStore(donor)) as other:
            self.assertEqual([r["id"] for r in active_rows(other.conn)], [4])
            self.assertEqual(other.get_item(3)["status"], "deleted")
            self.assertTrue((donor / other.get_item(3)["output_rel_path"]).exists())
            self.assertEqual(other.state()["categories"][0]["name"], "New")
        merged = self.store.get_item(4)
        for k in ("original_name", "taken_at", "custom_name", "time_confidence", "category", "sha256"):
            self.assertEqual(merged[k], item[k])
        self.assertEqual(self.store.state()["total_deleted"], 2)
        self.store.undo()
        self.assertEqual(before, (rows(donor), fingerprint(donor)))
        self.assertEqual(fingerprint(source), untouched)
        self.assertEqual(self.snapshot(), self.before)

    def test_failure_and_cold_recovery(self):
        job = self.scan()
        real = tx.transfer
        calls = 0

        def fail(*args):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("模拟磁盘错误")
            real(*args)

        with patch.object(tx, "transfer", fail), self.assertRaises(OSError):
            tx.execute(self.store, job, job.selection({}))
        self.assertEqual(self.snapshot(), self.before)
        with patch.object(tx, "apply_sql", side_effect=OSError()), \
                patch.object(tx, "recover_locked", side_effect=RuntimeError()), self.assertRaises(RuntimeError):
            tx.execute(self.store, job, job.selection({}))
        self.assertTrue((self.target / tx.LEDGER).exists())
        self.store.close()
        self.store = WorkspaceStore(self.target)
        self.assertEqual(self.snapshot(), self.before)
        tx.execute(self.store, job, job.selection({}))
        merged = self.snapshot()
        with patch.object(tx, "apply_sql", side_effect=OSError()), self.assertRaises(OSError):
            self.store.undo()
        self.assertEqual(self.snapshot(), merged)
        self.store.undo()
        self.assertEqual(self.snapshot(), self.before)

    def test_split_commit_recovery_and_undo_conflict(self):
        donor = self.root / "other"
        workspace(donor, ["red", "orange"])
        before = rows(donor), fingerprint(donor)
        job = self.scan(donor)
        keep = job.selection({})

        def fail_commit(db):
            raise OSError("模拟目标提交失败")

        with patch.object(tx, "commit_target", fail_commit), self.assertRaises(OSError):
            tx.execute(self.store, job, keep)
        self.assertEqual((rows(donor), fingerprint(donor)), before)
        self.assertEqual(self.snapshot(), self.before)
        tx.execute(self.store, job, keep)
        merged = self.snapshot(), rows(donor), fingerprint(donor)
        with patch.object(tx, "commit_target", fail_commit), self.assertRaises(OSError):
            self.store.undo()
        self.assertEqual((self.snapshot(), rows(donor), fingerprint(donor)), merged)
        occupied = donor / before[0][0]["output_rel_path"]
        picture(occupied, "black")
        occupied_hash = sha256_file(occupied)
        with self.assertRaises(ValueError):
            self.store.undo()
        self.assertEqual(self.snapshot(), merged[0])
        self.assertEqual(sha256_file(occupied), occupied_hash)
        occupied.rename(donor / "other.png")
        self.store.undo()
        self.assertEqual(rows(donor), before[0])

    def test_no_duplicates_and_changed_file(self):
        self.store.cleanup_duplicates()
        other = self.root / "single"
        (other / MANIFEST).parent.mkdir(parents=True)
        (other / MANIFEST).touch()
        picture(other / "a.png", "pink")
        job = self.scan(other)
        self.assertFalse(job.groups)
        picture(other / "a.png", "blue")
        with self.assertRaises(ValueError):
            tx.execute(self.store, job, set())
        self.assertTrue((other / "a.png").exists())

    def start(self):
        self.srv, self.port = create_server(0)
        self.srv.ctx.store = self.store
        thread = threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def req(self, path, body=None, expect=200, **headers):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            headers["Content-Type"] = "application/json"
            conn.request("GET" if body is None else "POST", "/api/" + path,
                         None if body is None else json.dumps(body), headers)
            r = conn.getresponse()
            data = r.read()
            self.assertEqual(r.status, expect, data[:300])
            return data if r.getheader("Content-Type") == "image/jpeg" else json.loads(data)

    def wait(self, url, phase):
        for _ in range(200):
            state = self.req(url)
            if state["phase"] not in ("scanning", "merging"):
                break
            time.sleep(.01)
        self.assertEqual(state["phase"], phase, state.get("error"))
        return state

    def begin(self):
        return "merge/jobs/" + self.req("merge/scan", {"donor_dir": str(self.donor)})["job_id"]

    def test_api(self):
        self.start()
        for path in (self.root, self.target, self.target / "Cats", self.original, self.root / "missing"):
            self.req("merge/scan", {"donor_dir": str(path)}, 400)
        for headers in ({"Host": "invalid"}, {"Origin": "invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            self.req("merge/scan", {"donor_dir": str(self.donor)}, 400, **headers)
        self.req("merge/jobs/abc", expect=400)
        dest = self.target / "Cats/2024-01-02_08-00-00__自定义.png"
        picture(dest, "violet")
        original = sha256_file(dest)
        url = self.begin()
        ready = self.wait(url, "ready")["summary"]
        self.assertEqual(sum(ready["added_by_category"].values()), ready["added"])
        self.assertNotIn("Cats", ready["added_by_category"])
        page = self.req(url + "/groups?offset=0&limit=1")
        self.assertEqual(len(page["groups"]), 1)
        self.assertEqual(page["total"], 2)
        group = page["groups"][0]
        c = next(c for c in group["candidates"] if c["side"] == "donor")
        self.assertTrue(self.req(c["thumb_url"][5:]).startswith(b"\xff\xd8"))
        for suffix in ("thumb/c9999", "thumb/%2e%2e/abc", "thumb/c0?path=bad", "groups?limit=-1"):
            self.req(url + "/" + suffix, expect=400)
        cleanup = url + "/cleanup-empty-dirs"
        self.req(cleanup, {}, 400)
        ver = ready["version"]
        run = url + "/execute"
        self.req(run, {"version": "wrong"}, 400)
        for choices in ({"bad": "c0"}, {group["group_id"]: "c9999"}, []):
            self.req(run, dict(version=ver, selections=choices), 400)
        self.req("merge/scan", {"pad": "x"*70000}, 400)
        # Send the declared length only. The server must reject before reading the body.
        self.req(run, {}, 400, **{"Content-Length": "2100000"})
        entered, release = threading.Event(), threading.Event()
        real = tx.transfer

        def pause(*args):
            entered.set()
            release.wait(4)
            real(*args)

        with patch.object(tx, "transfer", pause):
            self.req(run, dict(version=ver, selections={group["group_id"]: c["candidate_id"]}, pad="x"*70000))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.req(url)["phase"], "merging")
                self.req(url + "/cancel", {}, 400)
                self.req("categories", {"name": "busy"}, 400)
                ctx = self.srv.ctx
                ctx.auto_close = True
                ctx.empty_since = 0
                self.assertFalse(ctx.ready_to_stop(0, 1))
            finally:
                release.set()
            done = self.wait(url, "done")
        self.assertTrue(done["can_undo"])
        self.assertEqual(done["summary"]["added_by_category"]["Cats"], 1)
        self.assertEqual(done["summary"]["target_trash"], 2)
        self.assertEqual(sha256_file(dest), original)
        items = self.req("items?status=active&sort=time_asc")["items"]
        self.assertEqual([i["taken_at"] for i in items], sorted(i["taken_at"] for i in items))
        self.assertEqual(items[2]["id"], 3)
        self.assertEqual(len({i["sha256"] for i in items}), len(items))
        cat = self.req("items?category=Cats")["items"][0]
        self.assertGreater(cat["id"], 3)
        self.assertEqual(cat["original_name"], "原图.png")
        self.assertEqual(cat["custom_name"], "自定义")
        self.assertEqual(cat["time_source"], "exif_original")
        self.assertIn(cat["sha256"][:8], cat["output_rel_path"])
        self.assertTrue(self.req(url + "/empty-dirs")["remaining"])
        self.req(cleanup, {"donor_dir": str(self.target)}, 400)
        self.assertGreater(self.req(cleanup, {})["removed"], 0)
        self.assertEqual(self.req(cleanup, {})["removed"], 0)
        self.req("undo", {"version": ver}, 400)
        self.req("undo", {"version": done["summary"]["version"]})
        self.req(cleanup, {}, 400)
        self.assertFalse(self.req(url)["can_undo"])
        self.assertEqual(rows(self.target), self.before[2])

    def test_cancel(self):
        self.start()
        gate = threading.Event()
        real = MergeJob.scan

        def delayed(job, store):
            gate.wait(3)
            real(job, store)

        with patch.object(MergeJob, "scan", delayed):
            url = self.begin()
            self.req(url + "/cancel", {})
            gate.set()
            self.wait(url, "cancelled")
        self.req(url + "/cleanup-empty-dirs", {}, 400)
        self.assertEqual(self.snapshot(), self.before)

    def test_swapped_root_and_cleanup_changes(self):
        job = self.scan()
        tx.execute(self.store, job, job.selection({}))
        job.phase = "done"
        replacement = self.root / "replacement"
        self.donor.rename(replacement)
        (self.donor / MANIFEST).parent.mkdir(parents=True)
        (self.donor / MANIFEST).touch()
        (self.donor / "空").mkdir()
        with self.assertRaises(ValueError):
            tx.cleanup(self.store, job)
        self.assertTrue((self.donor / "空").is_dir())
        self.donor.rename(self.root / "unrelated")
        replacement.rename(self.donor)
        (self.donor / "空/嵌套/.keep").touch()
        (self.donor / "new-after-preview").mkdir()
        tx.cleanup(self.store, job)
        self.assertTrue((self.donor / "空/嵌套/.keep").is_file())
        self.assertTrue((self.donor / "new-after-preview").is_dir())
        self.store.undo()
        self.assertTrue((self.donor / "空/嵌套/.keep").is_file())

    def test_workspace_cleanup_null_time_and_target_only_duplicates(self):
        donor = self.root / "other"
        workspace(donor, ["orange"])
        with closing(WorkspaceStore(donor)) as other:
            other.create_category("EmptyAfterMerge")
            other.classify(1, "EmptyAfterMerge")
            other.conn.execute("UPDATE items SET taken_at=NULL")
            other.conn.commit()
        before = fingerprint(donor), rows(donor)
        job = self.scan(donor)
        self.assertEqual(len(job.groups), 1)
        self.assertTrue(all(c["side"] == "target" for c in next(iter(job.groups.values()))["candidates"]))
        tx.execute(self.store, job, job.selection({}))
        job.phase = "done"
        self.assertIsNone(self.store.list_items()["items"][-1]["taken_at"])
        self.assertIn("EmptyAfterMerge", tx.cleanup(self.store, job)["paths"])
        self.assertTrue((donor / ".imagesorter/trash").is_dir())
        self.store.undo()
        self.assertEqual((fingerprint(donor), rows(donor)), before)
        self.assertEqual(self.snapshot(), self.before)

    def test_ready_cancel_and_failed_job(self):
        self.start()
        url = self.begin()
        self.wait(url, "ready")
        self.req(url + "/cancel", {})
        self.wait(url, "cancelled")
        self.assertEqual(self.snapshot(), self.before)
        url = self.begin()
        ver = self.wait(url, "ready")["summary"]["version"]
        with patch.object(tx, "apply_sql", side_effect=OSError("模拟写入失败")):
            self.req(url + "/execute", {"version": ver})
            self.wait(url, "error")
        self.req(url + "/cleanup-empty-dirs", {}, 400)
        self.assertEqual(self.snapshot(), self.before)

    def test_workspace_invalid_relative_path(self):
        donor = self.root / "other"
        workspace(donor, ["red"])
        with closing(sqlite3.connect(donor / DB)) as db:
            db.execute("UPDATE items SET output_rel_path='../outside.png'")
            db.commit()
        picture(self.root / "outside.png", "black")
        with self.assertRaises(ValueError):
            self.scan(donor)
        self.assertEqual(self.snapshot(), self.before)
