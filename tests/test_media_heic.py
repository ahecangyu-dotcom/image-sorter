"""Synthetic HEIF headers and Pillow frames. No external decoder needed."""
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from imagesorter import media, merge_transaction
from imagesorter.merge import MANIFEST, MergeJob
from imagesorter.scanner import scan_source, execute_import
from imagesorter.server import create_server
from imagesorter.store import WorkspaceStore


class HeicTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / "source"
        self.src.mkdir()
        self.ws = self.root / "target"
        self.path = self.src / "测试 (A) IMG_20240201_120000.png"
        self.header = b"\x00\x00\x00\x18ftypheic" + bytes(12)
        self.path.write_bytes(self.header)
        buf = io.BytesIO()
        Image.new("RGB", (1800, 900), "teal").save(buf, "PNG")
        self.frame = buf.getvalue()
        self.plugin = self.enterContext(patch.object(media, "has_heif_support", return_value=False))
        self.which = self.enterContext(patch.object(media.shutil, "which", return_value="ffmpeg"))
        self.run = self.enterContext(patch.object(media.subprocess, "run"))
        self.run.return_value = subprocess.CompletedProcess([], 0, self.frame)
        self.enterContext(patch.dict(os.environ, IMAGESORTER_FFMPEG=""))

    def assert_jpeg(self, data, size):
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            self.assertEqual((im.format, im.size), ("JPEG", size))

    def test_headers_arguments_and_size(self):
        for ext, brand in [(".png", b"heic"), (".jpg", b"mif1"), (".heif", b"heix"), (".heic", b"hevx")]:
            p = self.path.with_suffix(ext)
            p.write_bytes(self.header.replace(b"heic", brand))
            self.assertTrue(media.is_heif_bytes(p))
            info = media.probe_image(p)
            self.assertEqual((info["status"], info["format"], info["width"], info["height"],
                              info["size_bytes"]), ("ok", "HEIC", 1800, 900, len(self.header)))
            args, opts = self.run.call_args
            self.assertIsInstance(args[0], list)
            self.assertEqual(args[0][args[0].index("-i")+1], str(p.resolve()))
            self.assertFalse(opts["shell"])
            self.assertEqual(opts["timeout"], 60)
            self.assertTrue(opts["capture_output"])
        self.assert_jpeg(media.render_jpeg_variant(self.path, 360), (360, 180))

    def test_decoder_preference_and_configuration(self):
        with patch.dict(os.environ, IMAGESORTER_FFMPEG=sys.executable):
            self.assertEqual(media._find_ffmpeg(), os.path.abspath(sys.executable))
        with patch.dict(os.environ, IMAGESORTER_FFMPEG=str(self.root / "missing")):
            self.assertEqual(media._find_ffmpeg(), "ffmpeg")
        self.plugin.return_value = True
        plugin = Mock()
        im = Image.new("RGB", (10, 5))
        im.format = "HEIF"
        with patch.dict(sys.modules, pillow_heif=plugin), patch.object(Image, "open", return_value=im):
            self.assertEqual(media.probe_image(self.path)["format"], "HEIC")
        plugin.register_heif_opener.assert_called_once()
        self.run.assert_not_called()

    def test_missing_timeout_and_bad_output(self):
        self.which.return_value = None
        report = scan_source(self.src, self.ws)
        self.assertFalse(report.entries)
        self.assertIn("pillow-heif", report.unsupported[0]["reason"])
        self.assertIn("FFmpeg", report.unsupported[0]["reason"])
        self.run.assert_not_called()
        self.which.return_value = "ffmpeg"
        for result, expected in [(subprocess.TimeoutExpired("ffmpeg", 60), "超时"),
                                 (OSError(), "无法启动"),
                                 (subprocess.CompletedProcess([], 1, b""), "退出码"),
                                 (subprocess.CompletedProcess([], 0, b"bad"), "PNG")]:
            self.run.side_effect = [result]
            info = media.probe_image(self.path)
            self.assertEqual(info["status"], "unsupported")
            self.assertIn(expected, info["reason"])
        self.assertEqual(list(self.src.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.header)

    def test_import_http_and_edit_guard(self):
        scan = scan_source(self.src, self.ws)
        self.assertFalse(scan.unsupported)
        self.assertEqual(scan.entries[0].time_source, "filename")
        execute_import(scan, {})
        srv, port = create_server(0)
        srv.ctx.store = WorkspaceStore(self.ws)
        self.addCleanup(srv.ctx.close)
        self.addCleanup(srv.server_close)
        worker = threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(srv.shutdown)
        item = srv.ctx.store.get_item(1)
        self.assertEqual(item["format"], "HEIC")
        self.assertFalse(item["editable"])
        self.assertEqual(item["original_name"], self.path.name)
        stored = self.ws / item["output_rel_path"]
        for kind, size in [("thumb", (360, 180)), ("preview", (1600, 800)), ("full", (1800, 900))]:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.request("GET", "/api/items/1/" + kind)
                r = conn.getresponse()
                self.assertEqual((r.status, r.getheader("Content-Type")), (200, "image/jpeg"))
                self.assert_jpeg(r.read(), size)
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("POST", "/api/items/1/edit", '{"ops":[]}', {"Content-Type": "application/json"})
            r = conn.getresponse()
            self.assertEqual(r.status, 400)
            self.assertIn("不支持编辑 HEIC", json.loads(r.read())["error"])
        self.assertEqual(stored.read_bytes(), self.header)
        self.assertEqual(self.path.read_bytes(), self.header)

    def test_legacy_duplicate_merge(self):
        execute_import(scan_source(self.src, self.ws), {})
        donor = self.root / "legacy"
        manifest = donor / MANIFEST
        manifest.parent.mkdir(parents=True)
        rel = "旧分类/照片.jpg"
        photo = donor / rel
        photo.parent.mkdir()
        photo.write_bytes(self.header)
        manifest.write_text(json.dumps(dict(输出相对路径=rel, 格式="HEIC", 主分类="风景",
                                            自定义名="远山", 文件名="照片.jpg", 时间来源="文件名",
                                            时间可信度="中", 拍摄时间="2020-01-01 01:00:00")), encoding="utf8")
        with closing(WorkspaceStore(self.ws)) as store:
            job = MergeJob(store, donor)
            job.scan(store)
            job.phase = "ready"
            self.assertFalse(job.skipped)
            self.assertEqual(len(job.groups), 1)
            c = next(v for v in job.candidates.values() if v["side"] == "donor")
            self.assert_jpeg(job.thumb(c["candidate_id"]), (360, 180))
            keep = job.selection({c["group_id"]: c["candidate_id"]})
            merge_transaction.execute(store, job, keep)
            item = store.get_item(2)
            self.assertEqual([item[k] for k in ("format", "original_name", "category", "custom_name",
                                                "taken_at", "time_source", "time_confidence")],
                             ["HEIC", "照片.jpg", "风景", "远山", "2020-01-01 01:00:00", "filename", "medium"])
            self.assertTrue(item["output_rel_path"].endswith(".jpg"))
            self.assertEqual((self.ws / item["output_rel_path"]).read_bytes(), self.header)
            self.assert_jpeg(store.ensure_thumb(2).read_bytes(), (360, 180))
            self.assertEqual(store.get_item(1)["status"], "deleted")
            store.undo()
            self.assertEqual(photo.read_bytes(), self.header)
            self.which.return_value = None
            failed = MergeJob(store, donor)
            failed.scan(store)
            self.assertEqual(failed.counts["unsupported"], 2)
