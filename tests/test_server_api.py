"""HTTP API integration tests, security checks, and 300-item pagination smoke test."""

import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image

from imagesorter.scanner import execute_import, scan_source
from imagesorter.server import create_server


def _make_img(path: Path, color=(40, 120, 90), size=(32, 24), fmt="PNG"):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format=fmt)


class TestServerAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="imagesorter_api_"))
        os.environ["IMAGESORTER_CONFIG_DIR"] = str(self.tmp / "cfg")
        self.srv, self.port = create_server(port=0)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.ctx.close()
        os.environ.pop("IMAGESORTER_CONFIG_DIR", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None, expect=200):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            hdrs.setdefault("Content-Type", "application/json")
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request(method, quote(path, safe="/?=&:%"), raw, hdrs)
        resp = conn.getresponse()
        data = resp.read()
        ct = resp.getheader("Content-Type", "")
        conn.close()
        self.assertEqual(resp.status, expect, (method, path, resp.status, data[:300]))
        return json.loads(data) if ct.startswith("application/json") else data

    def test_full_http_workflow_and_security(self):
        # Static assets & no CDN
        html = self.req("GET", "/").decode("utf-8")
        js = self.req("GET", "/app.js").decode("utf-8")
        css = self.req("GET", "/style.css").decode("utf-8")
        for text in (html, js, css):
            self.assertNotIn("https://", text)
            self.assertNotIn("http://cdn", text)

        # Security checks
        self.req("GET", "/api/state", headers={"Host": "evil.com"}, expect=400)
        self.req("GET", "/api/state", headers={"Origin": "http://evil.com"}, expect=400)
        self.req("GET", "/../secret", expect=400)

        # Prepare synthetic source with existing category + duplicate + fake HEIC
        src = self.tmp / "src"
        ws = self.tmp / "ws"
        _make_img(src / "IMG_20240101_100000.png", (255, 0, 0))
        shutil.copy2(src / "IMG_20240101_100000.png", src / "IMG_20240102_100000_dup.png")
        _make_img(src / "风景" / "IMG_20240201_100000.jpg", (0, 255, 0), fmt="JPEG")
        (src / "sample.heic").write_bytes(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00")

        # Directory browser
        ls = self.req("GET", "/api/fs/list?path=" + str(src))
        self.assertIn("风景", [d["name"] for d in ls["dirs"]])

        # Two-stage import via HTTP
        job_id = self.req("POST", "/api/import", {"source_dir": str(src), "workspace_dir": str(ws)})["job_id"]
        for _ in range(100):
            job = self.req("GET", f"/api/jobs/{job_id}")
            if job["phase"] == "awaiting_confirm":
                break
            time.sleep(0.05)
        self.assertEqual(job["phase"], "awaiting_confirm")
        self.assertFalse(ws.exists(), "workspace must not exist before confirm")
        self.assertEqual(job["scan_summary"]["unsupported_count"], 1)  # HEIC skipped

        # Confirm with keep_all duplicates + keep category assignment
        self.req("POST", f"/api/jobs/{job_id}/confirm", {
            "import_categories": ["风景"],
            "keep_category_assignment": True,
            "duplicate_mode": "keep_all",
        })
        for _ in range(100):
            job = self.req("GET", f"/api/jobs/{job_id}")
            if job["phase"] == "done":
                break
            time.sleep(0.05)
        self.assertEqual(job["phase"], "done")

        st = self.req("GET", "/api/state")
        self.assertTrue(st["has_workspace"])
        self.assertEqual(st["total_active"], 3)
        self.assertEqual(st["duplicate_group_count"], 1)
        unsorted = self.req("GET", "/api/items?category=&status=active")
        self.assertEqual(unsorted["total"], 2)
        self.assertTrue(all(x["category"] == "" for x in unsorted["items"]))

        # Media endpoints
        self.assertTrue(self.req("GET", "/api/items/1/thumb").startswith(b"\xff\xd8"))
        self.assertTrue(self.req("GET", "/api/items/1/preview").startswith(b"\xff\xd8"))
        self.assertTrue(len(self.req("GET", "/api/items/1/full")) > 0)

        # Category CRUD + classify + rename + edit + duplicate cleanup + undo
        c = self.req("POST", "/api/categories", {"name": "美食", "version": st["version"]})
        r1 = self.req("POST", "/api/items/1/classify", {"category": "美食", "version": c["version"]})
        r2 = self.req("POST", "/api/items/1/rename", {"name": "测试图", "version": r1["version"]})
        r3 = self.req("POST", "/api/items/1/edit", {"ops": [{"op": "rotate", "deg": 90}], "version": r2["version"]})
        r4 = self.req("POST", "/api/undo", {"version": r3["version"]})  # undo edit
        self.assertEqual(r4["kind"], "edit")

        # Cleanup duplicates + undo
        r5 = self.req("POST", "/api/duplicates/cleanup", {"version": r4["version"]})
        self.assertEqual(r5["removed_count"], 1)
        r6 = self.req("POST", "/api/undo", {"version": r5["version"]})
        self.assertEqual(r6["kind"], "cleanup_duplicates")

        # Report & CSV
        rep = self.req("GET", "/api/report")
        self.assertEqual(rep["total_active"], 3)
        csv_data = self.req("GET", "/api/report/export.csv").decode("utf-8-sig")
        self.assertIn("拍摄时间", csv_data)

    def test_pagination_smoke_300_items(self):
        src = self.tmp / "src300"
        ws = self.tmp / "ws300"
        src.mkdir()
        # Generate 300 distinct small PNGs quickly
        base_img = Image.new("RGB", (8, 8), (10, 20, 30))
        for i in range(300):
            base_img.putpixel((0, 0), (i % 256, (i // 256) % 256, 50))
            base_img.save(src / f"IMG_20240101_{i // 3600:02d}{(i // 60) % 60:02d}{i % 60:02d}_{i:03d}.png", format="PNG")
        scan = scan_source(src, ws)
        execute_import(scan, {"duplicate_mode": "keep_all"})
        self.req("POST", "/api/workspace/open", {"path": str(ws)})
        p1 = self.req("GET", "/api/items?page=1&page_size=60")
        self.assertEqual(p1["total"], 300)
        self.assertEqual(len(p1["items"]), 60)
        p5 = self.req("GET", "/api/items?page=5&page_size=60")
        self.assertEqual(len(p5["items"]), 60)


if __name__ == "__main__":
    unittest.main()
