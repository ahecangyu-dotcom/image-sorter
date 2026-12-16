"""Source folder scanner, timestamp extractor, duplicate/category detector, and two-stage importer."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .fs import (
    INTERNAL_DIR,
    UNSORTED_DIR,
    atomic_write,
    is_link,
    paths_overlap,
    require,
    sha256_file,
    validate_category_name,
)
from .media import IMAGE_EXTS, probe_image

DEFAULT_EXCLUDE_PATTERNS = [
    ".thumbnails",
    ".globalTrash",
    ".gs",
    ".gs_fs0",
    ".gs*",
    "__MACOSX",
    "@eaDir",
    "$RECYCLE.BIN",
    "System Volume Information",
]

# Filename timestamp patterns
_RE_YMD_HMS = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"[-_ T]?(?:([01]\d|2[0-3])[-_.]?([0-5]\d)[-_.]?([0-5]\d))(?!\d)"
)
_RE_CAMSCANNER = re.compile(
    r"CamScanner[\s_-]+(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])-(19\d{2}|20\d{2})[\s_-]+([01]\d|2[0-3])\.([0-5]\d)",
    re.IGNORECASE,
)
_RE_MS13 = re.compile(r"(?<!\d)(1[3-9]\d{11})(?!\d)")
_RE_YMD_ONLY = re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)")


def _valid_dt(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> str | None:
    if not (1970 <= y <= 2100):
        return None
    try:
        dt = datetime(y, m, d, hh, mm, ss)
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_exif_datetime(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    m = re.match(r"^\s*(\d{4}):(\d{2}):(\d{2})\s+(\d{2}):(\d{2}):(\d{2})", raw)
    if not m:
        return None
    return _valid_dt(*(int(g) for g in m.groups()))


def parse_filename_datetime(filename: str) -> str | None:
    stem = Path(filename).stem
    m = _RE_CAMSCANNER.search(stem)
    if m:
        mo, d, y, hh, mm = (int(g) for g in m.groups())
        dt = _valid_dt(y, mo, d, hh, mm, 0)
        if dt:
            return dt
    m = _RE_YMD_HMS.search(stem)
    if m:
        dt = _valid_dt(*(int(g) for g in m.groups()))
        if dt:
            return dt
    m = _RE_MS13.search(stem)
    if m:
        ms = int(m.group(1))
        try:
            dt_obj = datetime.fromtimestamp(ms / 1000.0)
            if 2005 <= dt_obj.year <= 2100:
                return dt_obj.strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            pass
    m = _RE_YMD_ONLY.search(stem)
    if m:
        y, mo, d = (int(g) for g in m.groups())
        dt = _valid_dt(y, mo, d, 0, 0, 0)
        if dt:
            return dt
    return None


def detect_timestamp(path: Path, exif_tags: dict[str, str] | None = None) -> tuple[str | None, str, str]:
    """Return (taken_at, time_source, time_confidence)."""
    exif = exif_tags or {}
    for key, src, conf in (
        ("DateTimeOriginal", "exif_original", "high"),
        ("DateTimeDigitized", "exif_digitized", "high"),
        ("DateTime", "exif_datetime", "medium"),
    ):
        dt = parse_exif_datetime(exif.get(key))
        if dt:
            return dt, src, conf

    fn_dt = parse_filename_datetime(path.name)
    if fn_dt:
        return fn_dt, "filename", "medium"

    try:
        st = path.stat()
        candidates = [t for t in (getattr(st, "st_birthtime", None), st.st_ctime, st.st_mtime) if t and t > 0]
        if candidates:
            dt_obj = datetime.fromtimestamp(min(candidates))
            if 1970 <= dt_obj.year <= 2100:
                return dt_obj.strftime("%Y-%m-%d %H:%M:%S"), "filesystem", "low"
    except OSError:
        pass

    return None, "none", "none"


def build_base_filename(taken_at: str | None, original_name: str, sha8: str, max_name_len: int = 160) -> str:
    prefix = (
        taken_at.replace(" ", "_").replace(":", "-") + "__"
        if taken_at
        else "9999-99-99_00-00-00__时间未知__"
    )
    candidate = prefix + original_name
    if len(candidate) > max_name_len:
        p = Path(original_name)
        keep = max(8, max_name_len - len(prefix) - len(p.suffix) - 10)
        candidate = f"{prefix}{p.stem[:keep]}__{sha8}{p.suffix}"
    return candidate


def _is_excluded(name: str, ignore_hidden: bool, patterns: list[str]) -> bool:
    if ignore_hidden and name.startswith("."):
        return True
    low = name.lower()
    for pat in patterns:
        if fnmatch.fnmatch(low, pat.lower()):
            return True
    return False


@dataclass
class ScannedEntry:
    source_abs: Path
    source_rel: str
    original_name: str
    first_dir: str | None
    fmt: str
    width: int
    height: int
    size_bytes: int
    taken_at: str | None
    time_source: str
    time_confidence: str
    sha256: str
    duplicate_group: str | None = None
    is_dup_keeper: bool = True


@dataclass
class ScanResult:
    source_dir: Path
    workspace_dir: Path
    options: dict[str, Any]
    entries: list[ScannedEntry] = field(default_factory=list)
    skipped_non_image: int = 0
    unsupported: list[dict[str, str]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    detected_categories: list[dict[str, Any]] = field(default_factory=list)
    rejected_category_dirs: list[dict[str, Any]] = field(default_factory=list)
    duplicate_groups: list[dict[str, Any]] = field(default_factory=list)
    total_scanned_files: int = 0
    total_copy_bytes: int = 0
    free_disk_bytes: int = 0
    disk_space_ok: bool = True
    time_source_counts: dict[str, int] = field(default_factory=dict)
    time_confidence_counts: dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        dup_extra = sum(g["count"] - 1 for g in self.duplicate_groups)
        dup_total = sum(g["count"] for g in self.duplicate_groups)
        dup_waste = sum(g["wasted_bytes"] for g in self.duplicate_groups)
        return {
            "source_dir": str(self.source_dir),
            "workspace_dir": str(self.workspace_dir),
            "total_scanned_files": self.total_scanned_files,
            "supported_count": len(self.entries),
            "skipped_non_image": self.skipped_non_image,
            "unsupported_count": len(self.unsupported),
            "unsupported_samples": self.unsupported[:20],
            "error_count": len(self.errors),
            "error_samples": self.errors[:20],
            "total_copy_bytes": self.total_copy_bytes,
            "free_disk_bytes": self.free_disk_bytes,
            "disk_space_ok": self.disk_space_ok,
            "time_source_counts": self.time_source_counts,
            "time_confidence_counts": self.time_confidence_counts,
            "detected_categories": self.detected_categories,
            "rejected_category_dirs": self.rejected_category_dirs,
            "duplicate_summary": {
                "group_count": len(self.duplicate_groups),
                "total_count": dup_total,
                "extra_count": dup_extra,
                "wasted_bytes": dup_waste,
            },
        }


def validate_import_paths(source_dir: Path, workspace_dir: Path) -> tuple[Path, Path]:
    require(source_dir.exists() and source_dir.is_dir(), "源文件夹不存在或不是目录")
    src = source_dir.resolve()
    ws = workspace_dir.expanduser().resolve()
    require(not paths_overlap(src, ws), "工作区不能与源文件夹相同或互相包含")
    if ws.exists():
        require(ws.is_dir(), "目标工作区路径已存在且不是目录")
        require(not any(ws.iterdir()), "目标工作区目录不为空，请选择空目录或新路径")
    return src, ws


def _free_space_for(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def scan_source(
    source_dir: Path,
    workspace_dir: Path,
    options: dict[str, Any] | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ScanResult:
    """Stage 1 of import: read-only scan of source_dir. Does NOT create workspace_dir."""
    src, ws = validate_import_paths(source_dir, workspace_dir)
    opts = {
        "include_subfolders": True,
        "ignore_hidden": True,
        "extra_excludes": [],
    }
    if options:
        opts.update(options)
    include_sub = bool(opts.get("include_subfolders", True))
    ignore_hidden = bool(opts.get("ignore_hidden", True))
    extra_excludes = [str(x).strip() for x in opts.get("extra_excludes", []) if str(x).strip()]
    patterns = DEFAULT_EXCLUDE_PATTERNS + extra_excludes

    res = ScanResult(source_dir=src, workspace_dir=ws, options=opts)
    last_emit = 0.0

    def emit(cur_rel: str = "", force: bool = False) -> None:
        nonlocal last_emit
        if not progress_cb:
            return
        now = time.monotonic()
        if force or now - last_emit >= 0.2:
            last_emit = now
            progress_cb({
                "phase": "scanning",
                "scanned_files": res.total_scanned_files,
                "found_images": len(res.entries),
                "skipped": res.skipped_non_image + len(res.unsupported),
                "errors": len(res.errors),
                "current_path": cur_rel,
            })

    def walk_dir(cur: Path, depth: int) -> None:
        try:
            items = sorted(cur.iterdir(), key=lambda x: x.name.casefold())
        except OSError as exc:
            res.errors.append({"path": str(cur.relative_to(src)), "reason": f"无法读取目录：{exc}"})
            return
        for entry in items:
            if cancel_event and cancel_event.is_set():
                return
            if is_link(entry):
                continue
            if _is_excluded(entry.name, ignore_hidden, patterns):
                continue
            if entry.is_dir():
                if include_sub:
                    walk_dir(entry, depth + 1)
                continue
            if not entry.is_file():
                continue
            res.total_scanned_files += 1
            rel = str(entry.relative_to(src)).replace("\\", "/")
            if entry.suffix.lower() not in IMAGE_EXTS:
                res.skipped_non_image += 1
                emit(rel)
                continue
            info = probe_image(entry)
            if info["status"] == "unsupported":
                res.unsupported.append({"path": rel, "format": info.get("format", ""), "reason": info["reason"]})
                emit(rel)
                continue
            if info["status"] == "error":
                res.errors.append({"path": rel, "reason": info["reason"]})
                emit(rel)
                continue
            taken_at, t_src, t_conf = detect_timestamp(entry, info.get("exif"))
            digest = sha256_file(entry)
            parts = entry.relative_to(src).parts
            first_dir = parts[0] if len(parts) > 1 else None
            res.entries.append(
                ScannedEntry(
                    source_abs=entry,
                    source_rel=rel,
                    original_name=entry.name,
                    first_dir=first_dir,
                    fmt=info["format"],
                    width=info["width"],
                    height=info["height"],
                    size_bytes=info["size_bytes"],
                    taken_at=taken_at,
                    time_source=t_src,
                    time_confidence=t_conf,
                    sha256=digest,
                )
            )
            emit(rel)

    walk_dir(src, 0)
    if cancel_event and cancel_event.is_set():
        raise InterruptedError("扫描已取消")

    # Sort by taken_at ascending (NULL last), tie-break by source_rel case-insensitive
    res.entries.sort(key=lambda e: (e.taken_at is None, e.taken_at or "", e.source_rel.casefold()))

    # Duplicate groups by SHA256
    by_sha: dict[str, list[ScannedEntry]] = defaultdict(list)
    for e in res.entries:
        by_sha[e.sha256].append(e)
    g_idx = 0
    for digest, group in by_sha.items():
        if len(group) >= 2:
            g_idx += 1
            gid = f"D{g_idx:04d}"
            for idx, item in enumerate(group):
                item.duplicate_group = gid
                item.is_dup_keeper = idx == 0
            res.duplicate_groups.append({
                "group": gid,
                "sha256": digest,
                "count": len(group),
                "keeper": group[0].source_rel,
                "wasted_bytes": sum(x.size_bytes for x in group[1:]),
            })

    # Existing first-level category folders (only if include_subfolders is enabled)
    if include_sub:
        dir_counts: Counter[str] = Counter(e.first_dir for e in res.entries if e.first_dir)
        seen_fold: dict[str, str] = {}
        for dname, cnt in sorted(dir_counts.items(), key=lambda kv: kv[0].casefold()):
            try:
                valid = validate_category_name(dname)
            except ValueError as exc:
                res.rejected_category_dirs.append({"name": dname, "count": cnt, "reason": str(exc)})
                continue
            cf = valid.casefold()
            if cf in seen_fold:
                res.rejected_category_dirs.append({
                    "name": dname,
                    "count": cnt,
                    "reason": f"与目录「{seen_fold[cf]}」大小写冲突",
                })
                continue
            seen_fold[cf] = valid
            res.detected_categories.append({"name": valid, "count": cnt})

    res.total_copy_bytes = sum(e.size_bytes for e in res.entries)
    res.free_disk_bytes = _free_space_for(ws)
    needed = int(res.total_copy_bytes * 1.1) + 50 * 1024 * 1024
    res.disk_space_ok = res.free_disk_bytes >= needed
    res.time_source_counts = dict(Counter(e.time_source for e in res.entries))
    res.time_confidence_counts = dict(Counter(e.time_confidence for e in res.entries))
    emit("", force=True)
    return res


def execute_import(
    scan: ScanResult,
    confirm: dict[str, Any] | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Stage 2 of import: create workspace, copy confirmed files, populate SQLite DB."""
    from .store import WorkspaceStore

    cfg = {
        "import_categories": [c["name"] for c in scan.detected_categories],
        "keep_category_assignment": True,
        "duplicate_mode": "keep_one",
    }
    if confirm:
        cfg.update(confirm)

    dup_mode = cfg.get("duplicate_mode", "keep_one")
    require(dup_mode in ("keep_one", "keep_all"), "重复处理模式无效")
    keep_assign = bool(cfg.get("keep_category_assignment", True))
    valid_detected = {c["name"] for c in scan.detected_categories}
    selected_cats = [c for c in cfg.get("import_categories", []) if c in valid_detected]
    selected_set = set(selected_cats)

    ws = scan.workspace_dir
    require(not ws.exists() or not any(ws.iterdir()), "目标工作区目录不为空")
    ws.mkdir(parents=True, exist_ok=True)
    internal = ws / INTERNAL_DIR
    for sub in ("thumbs", "previews", "trash", "edit_backup", "reports", "logs"):
        (internal / sub).mkdir(parents=True, exist_ok=True)
    (ws / UNSORTED_DIR).mkdir(exist_ok=True)
    for cat in selected_cats:
        (ws / cat).mkdir(exist_ok=True)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    project_meta = {
        "schema_version": 1,
        "app": "ImageSorter",
        "app_version": __version__,
        "name": ws.name,
        "source_dir": str(scan.source_dir),
        "created_at": now_str,
        "status": "importing",
        "options": scan.options,
        "confirm": {
            "import_categories": selected_cats,
            "keep_category_assignment": keep_assign,
            "duplicate_mode": dup_mode,
        },
        "timezone_note": "local wall clock",
    }
    atomic_write(internal / "project.json", json.dumps(project_meta, ensure_ascii=False, indent=2).encode("utf-8"))

    store = WorkspaceStore(ws, allow_importing=True)
    store.init_db()
    for pos, cat in enumerate(selected_cats, start=1):
        store.insert_category_raw(cat, pos, now_str)

    copied = 0
    copied_bytes = 0
    skipped_duplicates: list[dict[str, str]] = []
    copy_errors: list[dict[str, str]] = []
    cat_imported_counts: Counter[str] = Counter()
    item_id = 0
    last_emit = 0.0

    def emit(cur_rel: str = "", force: bool = False) -> None:
        nonlocal last_emit
        if not progress_cb:
            return
        now = time.monotonic()
        if force or now - last_emit >= 0.2:
            last_emit = now
            progress_cb({
                "phase": "copying",
                "copied": copied,
                "total": len(scan.entries),
                "copied_bytes": copied_bytes,
                "skipped_duplicates": len(skipped_duplicates),
                "errors": len(copy_errors),
                "current_path": cur_rel,
            })

    try:
        for entry in scan.entries:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("复制已取消")
            if dup_mode == "keep_one" and not entry.is_dup_keeper:
                skipped_duplicates.append({"path": entry.source_rel, "group": entry.duplicate_group or ""})
                emit(entry.source_rel)
                continue

            cat = entry.first_dir if (keep_assign and entry.first_dir in selected_set) else ""
            target_dir = ws / (cat or UNSORTED_DIR)
            base_name = build_base_filename(entry.taken_at, entry.original_name, entry.sha256[:8])
            dst = target_dir / base_name
            if dst.exists():
                stem, suf = Path(base_name).stem, Path(base_name).suffix
                dst = target_dir / f"{stem}__{entry.sha256[:8]}{suf}"
                n = 2
                while dst.exists():
                    dst = target_dir / f"{stem}__{entry.sha256[:8]}__{n}{suf}"
                    n += 1
            # Windows path length safety (~240 chars)
            if len(str(dst)) > 240:
                suf = Path(base_name).suffix
                short = f"{(entry.taken_at or '9999-99-99_00-00-00').replace(' ', '_').replace(':', '-')}__{entry.sha256[:12]}{suf}"
                dst = target_dir / short

            try:
                shutil.copy2(entry.source_abs, dst)
                if dst.stat().st_size != entry.size_bytes or sha256_file(dst) != entry.sha256:
                    dst.unlink(missing_ok=True)
                    raise IOError("复制后校验失败")
            except Exception as exc:
                copy_errors.append({"path": entry.source_rel, "reason": str(exc)})
                emit(entry.source_rel)
                continue

            item_id += 1
            out_rel = str(dst.relative_to(ws)).replace("\\", "/")
            dup_group = entry.duplicate_group if dup_mode == "keep_all" else None
            store.insert_item_raw({
                "id": item_id,
                "source_rel_path": entry.source_rel,
                "original_name": entry.original_name,
                "format": entry.fmt,
                "size_bytes": entry.size_bytes,
                "width": entry.width,
                "height": entry.height,
                "taken_at": entry.taken_at,
                "time_source": entry.time_source,
                "time_confidence": entry.time_confidence,
                "sha256": entry.sha256,
                "duplicate_group": dup_group,
                "category": cat,
                "custom_name": "",
                "output_rel_path": out_rel,
                "status": "active",
                "created_at": now_str,
                "updated_at": now_str,
            })
            copied += 1
            copied_bytes += entry.size_bytes
            if cat:
                cat_imported_counts[cat] += 1
            emit(entry.source_rel)
    except InterruptedError:
        store.close()
        shutil.rmtree(ws, ignore_errors=True)
        raise

    import_report = {
        "imported_count": copied,
        "copied_bytes": copied_bytes,
        "skipped_non_image": scan.skipped_non_image,
        "skipped_duplicates": skipped_duplicates,
        "unsupported": scan.unsupported,
        "errors": scan.errors + copy_errors,
        "imported_categories": dict(cat_imported_counts),
        "selected_categories": selected_cats,
        "time_source_counts": scan.time_source_counts,
        "time_confidence_counts": scan.time_confidence_counts,
        "duplicate_mode": dup_mode,
        "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    atomic_write(internal / "import_report.json", json.dumps(import_report, ensure_ascii=False, indent=2).encode("utf-8"))
    project_meta["status"] = "ready"
    atomic_write(internal / "project.json", json.dumps(project_meta, ensure_ascii=False, indent=2).encode("utf-8"))
    store.close()
    emit("", force=True)
    return import_report
