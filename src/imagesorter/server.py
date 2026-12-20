"""Local-only HTTP server and REST API for ImageSorter."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .folder_dialog import FolderDialog
from .fs import (
    add_recent,
    list_directories,
    load_recent,
    remove_recent,
    require,
)
from .media import render_jpeg_variant
from .merge import MergeJob
from .merge_transaction import LEDGER, action, cleanup, execute
from .scanner import ScanResult, execute_import, scan_source
from .store import WorkspaceStore

MAX_BODY_BYTES = 64 * 1024


@dataclass
class ImportJob:
    job_id: str
    source_dir: Path
    workspace_dir: Path
    options: dict[str, Any]
    phase: str = "scanning"  # scanning | awaiting_confirm | copying | done | cancelled | error
    progress: dict[str, Any] = field(default_factory=dict)
    scan_result: ScanResult | None = None
    import_report: dict[str, Any] | None = None
    error: str = ""
    started_at: float = field(default_factory=time.monotonic)
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "phase": self.phase,
            "progress": self.progress,
            "elapsed_sec": round(time.monotonic() - self.started_at, 1),
            "scan_summary": self.scan_result.summary() if self.scan_result else None,
            "import_report": self.import_report,
            "error": self.error,
        }


class AppContext:
    def __init__(self, workspace: Path | None = None) -> None:
        self.lock = threading.RLock()
        self.dialog = FolderDialog()
        self.dialog_lock = threading.Lock()
        self.auto_close = False
        self.clients = {}
        self.empty_since = None  # No countdown until the last registered client leaves.
        self.active_requests = 0
        self.stopping = False
        self.store: WorkspaceStore | None = None
        self.merge_jobs: dict[str, MergeJob] = {}
        self.writing = False
        self.jobs: dict[str, ImportJob] = {}
        if workspace:
            self.open_workspace(workspace)

    def client_event(self, action, client_id):
        require(isinstance(client_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", client_id),
                "无效的页面标识")
        with self.lock:
            if action == "bye":
                if self.clients.pop(client_id, None) is not None and not self.clients:
                    self.empty_since = time.monotonic()
            else:
                self.clients[client_id] = time.monotonic()
                self.empty_since = None

    def ready_to_stop(self, grace, stale):
        with self.lock:
            now = time.monotonic()
            for key, seen in list(self.clients.items()):
                if now - seen >= stale:
                    del self.clients[key]
                    if not self.clients:
                        self.empty_since = now
            if (not self.auto_close or self.empty_since is None or now - self.empty_since < grace
                    or any(j.phase in ("scanning", "merging") for j in self.merge_jobs.values())
                    or self.active_requests or any(j.phase in ("scanning", "copying")
                                                   for j in self.jobs.values())):
                return False
            self.stopping = True
            return True

    def open_workspace(self, path: Path) -> dict[str, Any]:
        with self.lock:
            new_store = WorkspaceStore(path)
            if self.store is not None:
                self.store.close()
            self.store = new_store
            st = self.store.state()
            try:
                add_recent(self.store.root, st["name"], st["total_active"])
            except Exception:
                pass
            return st

    def close(self) -> None:
        self.dialog.close()
        with self.lock:
            if self.store is not None:
                self.store.close()
                self.store = None

    def require_store(self) -> WorkspaceStore:
        require(self.store is not None, "当前未打开任何工作区，请先从首页新建或打开工作区")
        return self.store

    def start_scan_job(self, source_dir: str, workspace_dir: str, options: dict[str, Any] | None = None) -> ImportJob:
        require(isinstance(source_dir, str) and source_dir.strip(), "请选择源文件夹")
        require(isinstance(workspace_dir, str) and workspace_dir.strip(), "请指定输出工作区路径")
        src = Path(source_dir.strip())
        ws = Path(workspace_dir.strip())
        job_id = uuid.uuid4().hex[:12]
        job = ImportJob(job_id=job_id, source_dir=src, workspace_dir=ws, options=options or {})
        with self.lock:
            self.jobs[job_id] = job

        def _worker() -> None:
            try:
                res = scan_source(
                    src, ws, job.options,
                    progress_cb=lambda p: setattr(job, "progress", p),
                    cancel_event=job.cancel_event,
                )
                job.scan_result = res
                job.phase = "awaiting_confirm"
            except InterruptedError:
                job.phase = "cancelled"
            except Exception as exc:
                job.error = str(exc) or "扫描失败"
                job.phase = "error"

        threading.Thread(target=_worker, daemon=True).start()
        return job

    def confirm_copy_job(self, job_id: str, confirm_opts: dict[str, Any]) -> ImportJob:
        with self.lock:
            job = self.jobs.get(job_id)
            require(job is not None, "找不到该导入任务")
            require(job.phase == "awaiting_confirm" and job.scan_result is not None, "当前任务状态不支持开始复制")
            job.phase = "copying"
            job.started_at = time.monotonic()

        def _worker() -> None:
            try:
                rep = execute_import(
                    job.scan_result,  # type: ignore[arg-type]
                    confirm_opts,
                    progress_cb=lambda p: setattr(job, "progress", p),
                    cancel_event=job.cancel_event,
                )
                job.import_report = rep
                self.open_workspace(job.workspace_dir)
                job.phase = "done"
            except InterruptedError:
                job.phase = "cancelled"
            except Exception as exc:
                job.error = str(exc) or "复制失败"
                job.phase = "error"

        threading.Thread(target=_worker, daemon=True).start()
        return job

    def cancel_job(self, job_id: str) -> ImportJob:
        with self.lock:
            job = self.jobs.get(job_id)
            require(job is not None, "找不到该导入任务")
            job.cancel_event.set()
            if job.phase == "awaiting_confirm":
                job.phase = "cancelled"
            return job


def _read_web_asset(name: str) -> tuple[bytes, str]:
    mime = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
    }.get(Path(name).suffix.lower(), "application/octet-stream")
    data = resources.files("imagesorter.web").joinpath(name).read_bytes()
    return data, mime


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class ImageSorterHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Quiet logging in tests / normal operation
        pass

    def _send(self, code: int, data: bytes, mime: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data: blob:; object-src 'none'; frame-ancestors 'none'",
        )
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _read_json(self, *, beacon=False, limit=MAX_BODY_BYTES) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        require(0 <= length <= limit, "请求体过大或格式错误")
        if length == 0:
            return {}
        mime = self.headers.get_content_type()
        require(mime == "application/json" or (beacon and mime == "text/plain"), "请求必须为 application/json")
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        require(isinstance(parsed, dict), "JSON 参数必须为对象")
        return parsed

    def _check_local_security(self) -> None:
        host = f"127.0.0.1:{self.server.server_port}"
        require(self.client_address[0] == "127.0.0.1" and self.headers.get("Host") == host, "只允许本机访问")
        origin = self.headers.get("Origin")
        if origin is not None:
            require(origin == f"http://{host}", "拒绝跨站请求")
        sfs = self.headers.get("Sec-Fetch-Site")
        if sfs is not None:
            require(sfs in ("none", "same-origin"), "拒绝跨站请求")

    def merge_api(self, ctx, key, qs):
        def reply(data):
            return self._send(200, _json_bytes(data), "application/json")

        def launch(job, phase, work, success):
            def worker():
                try:
                    work()
                    with job.lock:
                        job.phase = "cancelled" if job.cancel.is_set() else success
                        if job.phase == "done":
                            job.candidates.clear()
                            job.rows.clear()
                            job.groups.clear()
                except Exception as exc:
                    with job.lock:
                        job.error = "" if job.cancel.is_set() else f"合并任务失败：{exc}"
                        job.phase = "cancelled" if job.cancel.is_set() else "error"

            job.phase = phase
            try:
                threading.Thread(target=worker, daemon=True).start()
            except RuntimeError:
                job.phase = "error"
                raise

        post = self.command == "POST"
        store = ctx.require_store()
        if post and key == "api/merge/scan":
            raw = self._read_json().get("donor_dir")
            require(isinstance(raw, str) and raw.strip(), "请选择来源目录")
            with ctx.lock:
                require(not any(j.phase in ("scanning", "awaiting_confirm", "copying")
                                for j in ctx.jobs.values()), "导入尚未完成，请稍后重试")
                job = MergeJob(store, Path(raw))
                # A new scan supersedes stale previews, without discarding undo history.
                for old in list(ctx.merge_jobs.values()):
                    if old.phase != "done" or old.target != store.root:
                        ctx.merge_jobs.pop(old.id, None)
                ctx.merge_jobs[job.id] = job
                launch(job, "scanning", lambda: job.scan(store), "ready")
            return reply({"job_id": job.id})

        match = re.fullmatch(r"api/merge/jobs/([a-f0-9]+)(?:/(groups|execute|cancel|empty-dirs|"
                             r"cleanup-empty-dirs|thumb/c[0-9]+))?", key)
        require(match, "无效的合并接口")
        job_id, route = match.groups()
        job = ctx.merge_jobs.get(job_id)
        require(job and job.target == store.root, "找不到当前工作区的合并任务")
        with job.lock:
            if self.command == "GET":
                if not route:
                    can_undo = False
                    if job.phase == "done":
                        with store.lock:
                            can_undo = bool(action(store, job))
                    return reply(dict(job_id=job.id, phase=job.phase, progress=job.progress,
                                      summary=job.summary, error=job.error,
                                      can_undo=can_undo))
                if route == "groups":
                    require(job.phase == "ready", "合并预览尚未就绪")
                    start = int(qs.get("offset", ["0"])[0])
                    limit = int(qs.get("limit", ["20"])[0])
                    require(start >= 0 and 1 <= limit <= 100, "分页参数无效")
                    return reply(dict(total=len(job.groups), offset=start,
                                      groups=list(job.groups.values())[start:start+limit]))
                if route == "empty-dirs":
                    require(job.phase == "done" and not qs, "不能预览该任务的空目录")
                    return reply(cleanup(store, job, preview=True))
                if route.startswith("thumb/"):
                    require(not qs, "缩略图不接受路径参数")
                    return self._send(200, job.thumb(route.split("/")[1]), "image/jpeg")
            if post and route == "cancel":
                require(job.phase in ("ready", "scanning"), "当前任务不可取消，请等待合并完成")
                job.cancel.set()
                if job.phase == "ready":
                    job.phase = "cancelled"
                return reply({"ok": True})
            if post and route == "execute":
                body = self._read_json(limit=2 * 1024 * 1024)
                require(job.phase == "ready" and not job.cancel.is_set(), "任务尚未就绪或已执行")
                require(str(body.get("version")) == job.version, "版本不匹配，请重新扫描")
                with store.lock:
                    store._check_version(job.version)
                require(not any(j.phase in ("scanning", "copying", "awaiting_confirm")
                                for j in ctx.jobs.values()), "导入尚未完成")
                keep = job.selection(body.get("selections", {}))
                launch(job, "merging", lambda: execute(store, job, keep), "done")
                return reply({"job_id": job.id})
            if post and route == "cleanup-empty-dirs":
                require(job.phase == "done" and not qs and not self._read_json(),
                        "仅允许清理已完成任务的来源目录，不接受路径参数")
                return reply(cleanup(store, job))
        raise ValueError("不支持的合并请求")

    def _dispatch(self) -> None:
        ctx: AppContext = self.server.ctx  # type: ignore[attr-defined]
        tracked = writing = False
        try:
            self._check_local_security()
            parsed = urlparse(self.path)
            raw_path = parsed.path
            require(raw_path.startswith("/") and not raw_path.startswith("//"), "无效地址")
            key = unquote(raw_path[1:], errors="strict")
            require("\\" not in key and ".." not in key.split("/"), "非法路径")
            qs = parse_qs(parsed.query, keep_blank_values=True)
            method = self.command

            if method == "POST" and key == "api/fs/pick-folder":
                require(self.headers.get_content_type() == "application/json", "请求必须为 application/json")
                body = self._read_json()
                title = body.get("title", "选择文件夹")
                initial = body.get("initial_path", "")
                require(isinstance(title, str) and 0 < len(title) <= 60 and "\0" not in title,
                        "标题应为 1–60 个字符")
                require(isinstance(initial, str) and "\0" not in initial, "起始目录格式错误")
                if not ctx.dialog_lock.acquire(blocking=False):
                    return self._send(409, _json_bytes({"error": "已有文件夹选择窗口，请先关闭"}), "application/json")
                try:
                    try:
                        exists = initial and Path(initial).is_dir()
                    except OSError:
                        exists = False
                    result = ctx.dialog.pick_folder(title, initial if exists else str(Path.home()))
                finally:
                    ctx.dialog_lock.release()
                return self._send(200, _json_bytes(result), "application/json")

            # Reserve the entire operation before shutdown can commit, including cache writes.
            with ctx.lock:
                require(not ctx.stopping, "服务正在关闭")
                ctx.active_requests += 1
                tracked = True

            if method == "POST" and key in ("api/client/register", "api/client/heartbeat", "api/client/bye"):
                action = key.split("/")[-1]
                body = self._read_json(beacon=action == "bye")
                ctx.client_event(action, body.get("client_id"))
                return self._send(200, _json_bytes({"ok": True, "auto_close": ctx.auto_close}), "application/json")

            # Reserve writes before reading request bodies. The worker owns the
            # workspace after launch, but progress, cancellation and heartbeats stay live.
            merge_route = key.startswith("api/merge/")
            if method != "GET" and not (merge_route and key.endswith("/cancel")):
                with ctx.lock:
                    require(not ctx.writing and not any(j.phase in ("scanning", "merging")
                                                        for j in ctx.merge_jobs.values()),
                            "工作区正在写入或合并，请稍后重试")
                    if ctx.store and key != "api/workspace/open":
                        require(not (ctx.store.root / LEDGER).exists(),
                                "合并尚未恢复，请重新打开目标工作区")
                    ctx.writing = writing = True
            if merge_route:
                return self.merge_api(ctx, key, qs)

            # Static frontend routes
            if method == "GET" and key in ("", "index.html", "workspace", "gallery", "report", "wizard"):
                data, mime = _read_web_asset("index.html")
                return self._send(200, data, mime)
            if method == "GET" and key in ("app.js", "style.css"):
                data, mime = _read_web_asset(key)
                return self._send(200, data, mime)
            if method == "GET" and key == "favicon.ico":
                return self._send(204, b"", "image/x-icon")

            # System / Workspace / Import APIs
            if method == "GET" and key == "api/state":
                store = ctx.store
                if store is None:
                    return self._send(200, _json_bytes({
                        "app_version": __version__,
                        "has_workspace": False,
                        "workspace": None,
                    }), "application/json")
                st = store.state()
                st["app_version"] = __version__
                st["has_workspace"] = True
                return self._send(200, _json_bytes(st), "application/json")

            if method == "GET" and key == "api/recent":
                return self._send(200, _json_bytes({"items": load_recent()}), "application/json")

            if method == "POST" and key == "api/recent/remove":
                body = self._read_json()
                remove_recent(str(body.get("path", "")))
                return self._send(200, _json_bytes({"ok": True}), "application/json")

            if method == "GET" and key == "api/fs/list":
                p = qs.get("path", [""])[0]
                return self._send(200, _json_bytes(list_directories(p or None)), "application/json")

            if method == "POST" and key == "api/workspace/open":
                body = self._read_json()
                p = body.get("path")
                require(isinstance(p, str) and p.strip(), "请指定工作区路径")
                st = ctx.open_workspace(Path(p.strip()))
                return self._send(200, _json_bytes(st), "application/json")

            if method == "POST" and key == "api/import":
                body = self._read_json()
                job = ctx.start_scan_job(
                    body.get("source_dir", ""),
                    body.get("workspace_dir", ""),
                    body.get("options") if isinstance(body.get("options"), dict) else {},
                )
                return self._send(200, _json_bytes({"job_id": job.job_id}), "application/json")

            m = re.fullmatch(r"api/jobs/([a-f0-9]+)", key)
            if method == "GET" and m:
                job = ctx.jobs.get(m.group(1))
                require(job is not None, "找不到该导入任务")
                return self._send(200, _json_bytes(job.to_dict()), "application/json")

            m = re.fullmatch(r"api/jobs/([a-f0-9]+)/confirm", key)
            if method == "POST" and m:
                body = self._read_json()
                job = ctx.confirm_copy_job(m.group(1), body)
                return self._send(200, _json_bytes(job.to_dict()), "application/json")

            m = re.fullmatch(r"api/jobs/([a-f0-9]+)/cancel", key)
            if method == "POST" and m:
                job = ctx.cancel_job(m.group(1))
                return self._send(200, _json_bytes(job.to_dict()), "application/json")

            # Workspace-scoped APIs
            store = ctx.require_store()

            if method == "POST" and key == "api/categories":
                body = self._read_json()
                res = store.create_category(body.get("name", ""), version=body.get("version"))
                return self._send(200, _json_bytes(res), "application/json")

            m = re.fullmatch(r"api/categories/(.+)", key)
            if m and method == "PATCH":
                body = self._read_json()
                res = store.rename_category(m.group(1), body.get("name", ""), version=body.get("version"))
                return self._send(200, _json_bytes(res), "application/json")
            if m and method == "DELETE":
                body = self._read_json()
                ver = body.get("version") or qs.get("version", [None])[0]
                res = store.delete_category(m.group(1), version=ver)
                return self._send(200, _json_bytes(res), "application/json")

            if method == "GET" and key == "api/items":
                cat_param = qs.get("category", [None])[0]
                status = qs.get("status", ["active"])[0]
                q = qs.get("q", [""])[0]
                sort = qs.get("sort", ["time_asc"])[0]
                page = int(qs.get("page", ["1"])[0])
                page_size = int(qs.get("page_size", ["60"])[0])
                res = store.list_items(category=cat_param, status=status, q=q, sort=sort, page=page, page_size=page_size)
                return self._send(200, _json_bytes(res), "application/json")

            m = re.fullmatch(r"api/items/(\d+)", key)
            if method == "GET" and m:
                return self._send(200, _json_bytes(store.get_item(int(m.group(1)))), "application/json")

            m = re.fullmatch(r"api/items/(\d+)/(thumb|preview|full)", key)
            if method == "GET" and m:
                item_id, kind = int(m.group(1)), m.group(2)
                with store.lock:
                    if kind == "full":
                        p, mime = store.full_image_path(item_id)
                    else:
                        p = store.ensure_thumb(item_id) if kind == "thumb" else store.ensure_preview(item_id)
                        mime = "image/jpeg"
                    if mime == "image/heic":
                        data = render_jpeg_variant(p, max_side=None, quality=95)
                        mime = "image/jpeg"
                    else:
                        data = p.read_bytes()
                return self._send(200, data, mime)

            m = re.fullmatch(r"api/items/(\d+)/(classify|rename|delete|edit)", key)
            if method == "POST" and m:
                item_id, action = int(m.group(1)), m.group(2)
                body = self._read_json()
                ver = body.get("version")
                if action == "classify":
                    res = store.classify(item_id, body.get("category", ""), version=ver)
                elif action == "rename":
                    res = store.rename_item(item_id, body.get("name", ""), version=ver)
                elif action == "delete":
                    res = store.delete_item(item_id, version=ver)
                else:
                    res = store.edit_item(item_id, body.get("ops"), version=ver)
                return self._send(200, _json_bytes(res), "application/json")

            if method == "POST" and key == "api/undo":
                body = self._read_json()
                res = store.undo(version=body.get("version"))
                return self._send(200, _json_bytes(res), "application/json")

            if method == "POST" and key == "api/duplicates/cleanup":
                body = self._read_json()
                res = store.cleanup_duplicates(group=body.get("group"), version=body.get("version"))
                return self._send(200, _json_bytes(res), "application/json")

            if method == "GET" and key == "api/report":
                return self._send(200, _json_bytes(store.get_report()), "application/json")

            if method == "GET" and key == "api/report/export.csv":
                csv_bytes = store.export_csv()
                return self._send(
                    200,
                    csv_bytes,
                    "text/csv; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="imagesorter_report.csv"'},
                )

            return self._send(404, _json_bytes({"error": "接口不存在"}), "application/json")
        except ValueError as exc:
            return self._send(400, _json_bytes({"error": str(exc)}), "application/json")
        except Exception as exc:
            return self._send(500, _json_bytes({"error": str(exc) or "服务器内部错误"}), "application/json")

        finally:
            if tracked:
                with ctx.lock:
                    if writing:
                        ctx.writing = False
                    ctx.active_requests -= 1

    do_GET = do_POST = do_PATCH = do_DELETE = _dispatch


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def create_server(port: int = 8765, workspace: Path | None = None) -> tuple[LocalHTTPServer, int]:
    ctx = AppContext(workspace=workspace)
    ports = [0] if port == 0 else list(range(port, port + 20))
    for p in ports:
        try:
            srv = LocalHTTPServer(("127.0.0.1", p), ImageSorterHandler)
            srv.ctx = ctx  # type: ignore[attr-defined]
            return srv, srv.server_port
        except OSError:
            continue
    ctx.close()
    raise RuntimeError("没有可用的本机端口")


def run_server(port: int = 8765, open_browser: bool = True, workspace: Path | None = None,
               *, auto_close=True, auto_close_grace=5.0, client_stale=180.0) -> int:
    srv, actual_port = create_server(port=port, workspace=workspace)
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"ImageSorter v{__version__} running at {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    srv.ctx.auto_close = auto_close
    finished = threading.Event()

    def monitor():
        while not finished.wait(0.1):
            if srv.ctx.ready_to_stop(auto_close_grace, client_stale):
                srv.shutdown()
                return

    if auto_close:
        threading.Thread(target=monitor, daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        finished.set()
        srv.server_close()
        srv.ctx.close()  # type: ignore[attr-defined]
    return 0
