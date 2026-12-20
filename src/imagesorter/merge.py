"""Read-only merge discovery. Paths sent by clients are never candidate keys."""
import json
import sqlite3
import threading
import uuid
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .fs import (is_link, paths_overlap, require, safe_join, sha256_file,
                 validate_category_name)
from .media import IMAGE_EXTS, probe_image, render_jpeg_variant
from .scanner import DEFAULT_EXCLUDE_PATTERNS, _is_excluded, detect_timestamp

MANIFEST = "_索引/manifest.jsonl"
DB = ".imagesorter/library.sqlite3"
SOURCES = {"EXIF-拍摄时间": "exif_original", "EXIF-数字化时间": "exif_digitized",
           "EXIF-修改时间": "exif_datetime", "文件名": "filename", "文件系统": "filesystem"}
CONFIDENCE = {"高": "high", "中": "medium", "低": "low", "无": "none"}


def identify(target, donor):
    require(donor.is_dir() and not is_link(donor),
            "来源目录不存在或为链接（支持旧版整理结果、ImageSorter 工作区或普通图片文件夹）")
    require(not paths_overlap(target, donor), "来源与目标不能相同或互相包含")
    project = safe_join(donor, ".imagesorter/project.json")
    if project.is_file():
        require(safe_join(donor, DB).is_file(), "来源工作区缺少数据库")
        data = json.loads(project.read_text(encoding="utf-8-sig"))
        require(isinstance(data, dict) and data.get("status") == "ready",
                "来源工作区尚未完成导入")
        require(not safe_join(donor, ".imagesorter/merge_pending.json").exists(),
                "请先打开来源工作区恢复未完成的合并")
        return "workspace"
    if safe_join(donor, MANIFEST).is_file():
        return "legacy"
    return "plain"


def identity(root, kind):
    # Bind previews, cleanup and undo to the same folder (and metadata file when present).
    paths = [root]
    if kind == "legacy":
        paths.append(safe_join(root, MANIFEST))
    elif kind == "workspace":
        paths.append(safe_join(root, DB))
    return [[st.st_dev, st.st_ino] for st in (p.stat() for p in paths)]


def protected(path):
    return (is_link(path) or path.name.startswith("_")
            or _is_excluded(path.name, True, DEFAULT_EXCLUDE_PATTERNS)
            or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x406))


def empty_dirs(root):
    """Postorder. An excluded or unreadable entry makes every ancestor nonempty."""
    result = []

    def visit(folder):
        empty = True
        try:
            for child in folder.iterdir():
                if protected(child) or not child.is_dir() or not visit(child):
                    empty = False
        except OSError:
            return False
        if empty and folder != root:
            result.append(folder.relative_to(root).as_posix())
        return empty

    visit(root)
    return result


def active_rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM items WHERE status='active' ORDER BY id")]


def revision(conn):
    return int(conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])


def legacy_time(rec, path, info, warn):
    try:
        dt = datetime.strptime(str(rec.get("拍摄时间")).replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return detect_timestamp(path, info["exif"])
    source = SOURCES.get(str(rec.get("时间来源")))
    if not source:
        warn("未知时间来源，按文件系统记录")
    return dt.strftime("%Y-%m-%d %H:%M:%S"), source or "filesystem", CONFIDENCE.get(
        str(rec.get("时间可信度")), "low")


class MergeJob:
    def __init__(self, store, donor):
        self.id = uuid.uuid4().hex
        self.target = store.root
        self.kind = identify(self.target, donor)
        self.donor = donor.resolve()
        self.identity = identity(self.donor, self.kind)
        self.phase = "scanning"
        self.cancel = threading.Event()
        self.error = ""
        self.progress = {}
        self.summary = {}
        self.warnings = []
        self.skipped = []
        self.counts = Counter()
        self.candidates = {}
        self.groups = {}
        self.rows = {}
        self.source_version = None
        self.lock = threading.RLock()

    def checkpoint(self):
        if self.cancel.is_set():
            raise InterruptedError("扫描已取消")

    def skip(self, side, rel, kind, reason):
        self.counts[kind] += 1
        self.skipped.append(dict(side=side, path=rel, kind=kind, reason=reason))

    def legacy_files(self):
        records = {}
        with safe_join(self.donor, MANIFEST).open(encoding="utf-8-sig") as stream:
            for n, line in enumerate(stream, 1):
                self.checkpoint()
                try:
                    rec = json.loads(line)
                    rel = rec["输出相对路径"].replace("\\", "/")
                    require(rel and not rel.startswith("/") and ":" not in rel
                            and ".." not in rel.split("/"), "无效路径")
                    if not (rel.startswith("_") and "/" in rel) and not any(
                            _is_excluded(part, True, DEFAULT_EXCLUDE_PATTERNS) for part in rel.split("/")):
                        records[rel.casefold()] = rec
                except (KeyError, TypeError, AttributeError, ValueError):
                    self.warnings.append(f"清单第 {n} 行无效")

        def walk(folder):
            for p in sorted(folder.iterdir(), key=lambda p: (p.name.casefold(), p.name)):
                self.checkpoint()
                if is_link(p) or _is_excluded(p.name, True, DEFAULT_EXCLUDE_PATTERNS):
                    continue
                if p.is_dir():
                    if folder == self.donor and p.name.startswith("_"):
                        continue
                    if not getattr(p.stat(), "st_file_attributes", 0) & 0x406:
                        yield from walk(p)
                elif p.is_file():
                    rel = p.relative_to(self.donor).as_posix()
                    rec = records.pop(rel.casefold(), None)
                    if p.suffix.lower() not in IMAGE_EXTS:
                        self.skip("donor", rel, "unsupported", "不支持的文件类型")
                    else:
                        yield rel, rec

        yield from walk(self.donor)
        for rel in records:
            self.skip("donor", rel, "missing", "清单文件不存在或已忽略")

    def plain_files(self):
        def walk(folder):
            for p in sorted(folder.iterdir(), key=lambda p: (p.name.casefold(), p.name)):
                self.checkpoint()
                if is_link(p) or _is_excluded(p.name, True, DEFAULT_EXCLUDE_PATTERNS):
                    continue
                if p.is_dir():
                    if p.name.startswith("_"):
                        continue
                    if not getattr(p.stat(), "st_file_attributes", 0) & 0x406:
                        yield from walk(p)
                elif p.is_file():
                    rel = p.relative_to(self.donor).as_posix()
                    if rel.startswith("_"):
                        continue
                    if p.suffix.lower() not in IMAGE_EXTS:
                        self.skip("donor", rel, "unsupported", "不支持的文件类型")
                    else:
                        yield rel

        yield from walk(self.donor)

    def add(self, side, rel, rec):
        self.checkpoint()
        self.progress = dict(scanned=len(self.candidates) + len(self.skipped), current_path=rel, side=side)
        legacy = side == "donor" and self.kind == "legacy"
        plain = side == "donor" and self.kind == "plain"
        root = self.target if side == "target" else self.donor
        if not legacy:
            require(not rel.startswith(("/", ".", "_")) and Path(rel).suffix.lower() in IMAGE_EXTS,
                    "工作区图片记录路径无效")
        p = safe_join(root, rel)
        if not p.is_file():
            self.skip(side, rel, "missing", "文件不存在")
            return
        info = probe_image(p)
        if info["status"] != "ok":
            self.skip(side, rel, info["status"], info["reason"])
            return
        digest = sha256_file(p)

        def warn(reason):
            self.warnings.append(f"{side}/{rel}：{reason}")

        if legacy:
            if rec is None:
                self.counts["extra"] += 1
                warn("清单外图片，已按文件识别")
            rec = rec or {}
            taken, source, confidence = legacy_time(rec, p, info, warn)
            cat = rec.get("主分类", rel.split("/")[0] if "/" in rel else "")
            original = str(rec.get("文件名") or p.name)
            if "/" in original or "\\" in original:
                original = p.name
                warn("清单文件名含路径，已改用实际文件名")
            custom = str(rec.get("自定义名") or "")
            expected = rec.get("SHA256")
        elif plain:
            taken, source, confidence = detect_timestamp(p, info["exif"])
            cat, original, custom, expected = "", p.name, "", None
        else:
            taken, source, confidence = (rec[k] for k in ("taken_at", "time_source", "time_confidence"))
            cat, original, custom = rec["category"], rec["original_name"], rec["custom_name"]
            expected = rec["sha256"]
        if expected and str(expected).lower() != digest:
            warn("SHA256 不一致，使用实际文件哈希")
        raw = str(cat or "")
        if side == "donor":
            if not raw or (legacy and raw in ("待分类", "其他_待确认", "其他/待确认")):
                cat = ""
            else:
                try:
                    cat = validate_category_name(raw)
                except ValueError:
                    warn("非法分类，已映射到待分类")
                    cat = ""
            if cat:
                cat = self.names.setdefault(cat.casefold(), cat)
        key = f"c{len(self.candidates)}"
        self.candidates[key] = dict(
            candidate_id=key, side=side, item_id=None if (legacy or plain) else rec["id"], path=rel,
            original_name=original, custom_name=custom, category=cat, source_category=raw,
            taken_at=taken, time_source=source, time_confidence=confidence, sha256=digest,
            thumb_url=f"/api/merge/jobs/{self.id}/thumb/{key}",
            **{k: info[k] for k in ("format", "width", "height", "size_bytes")})

    def scan(self, store):
        with store.lock:
            self.version = str(store._revision())
            self.existing = {r[0].casefold(): r[0] for r in store.conn.execute("SELECT name FROM categories")}
            self.names = self.existing.copy()
            self.rows["target"] = active_rows(store.conn)
        if self.kind == "workspace":
            with closing(sqlite3.connect(safe_join(self.donor, DB).as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                self.source_version = revision(db)
                self.rows["donor"] = active_rows(db)
        for side, rows in self.rows.items():
            seen = set()
            for row in rows:
                rel = row["output_rel_path"].replace("\\", "/")
                require(rel.casefold() not in seen, "工作区中有重复的文件路径")
                seen.add(rel.casefold())
                self.add(side, rel, row)
        if self.kind == "legacy":
            for rel, rec in self.legacy_files():
                self.add("donor", rel, rec)
        elif self.kind == "plain":
            for rel in self.plain_files():
                self.add("donor", rel, None)
        self.checkpoint()
        donors = [c for c in self.candidates.values() if c["side"] == "donor"]
        if self.kind == "plain":
            require(donors, "来源文件夹中没有可识别的可见图片（隐藏文件与不支持格式已忽略/跳过）")
        hashes = defaultdict(list)
        for c in self.candidates.values():
            hashes[c["sha256"]].append(c)
        singles = Counter()
        for digest, members in hashes.items():
            if len(members) == 1:
                if members[0]["side"] == "donor":
                    singles[members[0]["category"]] += 1
                continue
            best = min(members, key=lambda c: (c["side"] != "target",
                       c["item_id"] if c["side"] == "target" else 0,
                       c["taken_at"] or "~", c["path"].casefold(), c["path"]))
            for c in members:
                c["recommended"] = c is best
                c["group_id"] = digest
            self.groups[digest] = dict(group_id=digest, recommended=best["candidate_id"], candidates=members)
        mapping = Counter((c["source_category"], c["category"]) for c in donors)
        self.progress = dict(scanned=len(self.candidates) + len(self.skipped), current_path="")
        self.summary = dict(
            donor_type=self.kind, donor_dir=str(self.donor), version=self.version,
            target_count=len(self.candidates)-len(donors), donor_count=len(donors),
            group_count=len(self.groups), unique_count=len(hashes), nonduplicate_count=singles.total(),
            nonduplicate_by_category=dict(singles), skipped_count=len(self.skipped),
            mapping=[dict(source=a, category=b, count=n, existing=b.casefold() in self.existing)
                     for (a, b), n in mapping.items()],
            warnings=self.warnings, skipped=self.skipped, counts=dict(self.counts),
            **self.totals(self.selection({})))

    def selection(self, choices):
        require(isinstance(choices, dict) and choices.keys() <= self.groups.keys(), "未知重复组或选择格式错误")
        keep = set()
        for key, group in self.groups.items():
            selected = choices.get(key, group["recommended"])
            require(any(c["candidate_id"] == selected for c in group["candidates"]), "未知候选或候选不属于该组")
            keep.add(selected)
        return keep

    def totals(self, keep):
        added, trash, new = Counter(), Counter(), {}
        for key, c in self.candidates.items():
            if "group_id" in c and key not in keep:
                trash[c["side"]] += 1
            elif c["side"] == "donor":
                added[c["category"]] += 1
                if c["category"] and c["category"].casefold() not in self.existing:
                    new[c["category"]] = None
        return dict(added=added.total(), added_by_category=dict(added),
                    recycled=sum(trash.values()), donor_trash=trash["donor"],
                    target_trash=trash["target"], new_categories=list(new))

    def thumb(self, key):
        c = self.candidates.get(key)
        require(c is not None and self.phase == "ready", "候选不存在或预览已结束")
        require(identity(self.donor, self.kind) == self.identity, "来源已变化，请重新扫描")
        path = safe_join(self.target if c["side"] == "target" else self.donor, c["path"])
        require(path.is_file() and sha256_file(path) == c["sha256"], "图片已变化，请重新扫描")
        return render_jpeg_variant(path, 360)
