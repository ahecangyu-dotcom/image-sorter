"""SQLite-backed workspace store with transactional file operations and undo stack."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import threading
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .fs import (
    INTERNAL_DIR,
    UNSORTED_DIR,
    atomic_write,
    require,
    safe_join,
    sha256_file,
    validate_category_name,
    validate_custom_name,
)
from .media import apply_edit_ops, generate_preview, generate_thumbnail

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  source_rel_path TEXT NOT NULL,
  original_name TEXT NOT NULL,
  format TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  width INTEGER,
  height INTEGER,
  taken_at TEXT,
  time_source TEXT NOT NULL,
  time_confidence TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  duplicate_group TEXT,
  category TEXT NOT NULL DEFAULT '',
  custom_name TEXT NOT NULL DEFAULT '',
  output_rel_path TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status_taken ON items(status, taken_at);
CREATE INDEX IF NOT EXISTS idx_items_cat_status ON items(category, status);
CREATE INDEX IF NOT EXISTS idx_items_sha ON items(sha256);

CREATE TABLE IF NOT EXISTS categories (
  name TEXT PRIMARY KEY COLLATE NOCASE,
  position INTEGER NOT NULL,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS actions (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  label TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS history (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  item_id INTEGER,
  detail TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}__(?:时间未知__)?)(.+)$")
MAX_UNDO_STEPS = 50


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _display_name(original_name: str, custom_name: str) -> str:
    stem, ext = os.path.splitext(original_name)
    return (custom_name or stem) + ext


class WorkspaceStore:
    def __init__(self, workspace_dir: Path, allow_importing: bool = False) -> None:
        self.root = Path(workspace_dir).resolve()
        self.internal = self.root / INTERNAL_DIR
        self.project_file = self.internal / "project.json"
        self.db_path = self.internal / "library.sqlite3"
        self.thumbs_dir = self.internal / "thumbs"
        self.previews_dir = self.internal / "previews"
        self.trash_dir = self.internal / "trash"
        self.edit_backup_dir = self.internal / "edit_backup"
        self.lock = threading.RLock()

        require(self.project_file.is_file(), "该目录不是有效的 ImageSorter 工作区（缺少 project.json）")
        try:
            self.project = json.loads(self.project_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"project.json 损坏：{exc}") from exc
        require(isinstance(self.project, dict), "project.json 格式无效")
        if not allow_importing:
            require(
                self.project.get("status") == "ready",
                "该工作区上次导入未完成（status=importing），建议删除后重新导入",
            )
            require(self.db_path.is_file(), "工作区缺少数据库文件 library.sqlite3")

        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        if not allow_importing:
            from .merge_transaction import LEDGER, recover_locked
            try:
                if (self.root / LEDGER).exists():
                    recover_locked(self)
            except Exception as exc:
                self.conn.close()
                raise ValueError(f"合并恢复失败，请恢复来源目录和文件后重新打开：{exc}") from exc

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def init_db(self) -> None:
        with self.lock:
            self.conn.executescript(SCHEMA_SQL)
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('revision', '1')")
            self.conn.commit()

    def insert_category_raw(self, name: str, position: int, created_at: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO categories(name, position, created_at) VALUES (?, ?, ?)",
                (name, position, created_at),
            )
            self.conn.commit()

    def insert_item_raw(self, item: dict[str, Any]) -> None:
        cols = list(item.keys())
        placeholders = ",".join("?" for _ in cols)
        with self.lock:
            self.conn.execute(
                f"INSERT INTO items({','.join(cols)}) VALUES ({placeholders})",
                [item[c] for c in cols],
            )
            self.conn.commit()

    def _revision(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()
        return int(row["value"]) if row else 1

    def _bump_revision(self) -> int:
        rev = self._revision() + 1
        self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('revision', ?)", (str(rev),))
        return rev

    def _check_version(self, version: str | None) -> None:
        if version is not None:
            require(str(version) == str(self._revision()), "页面已过期，请刷新后再操作")

    def _push_action(self, kind: str, label: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO actions(kind, label, payload, created_at) VALUES (?, ?, ?, ?)",
            (kind, label, json.dumps(payload, ensure_ascii=False), _now()),
        )
        # Keep only the latest MAX_UNDO_STEPS entries
        self.conn.execute(
            "DELETE FROM actions WHERE seq NOT IN (SELECT seq FROM actions ORDER BY seq DESC LIMIT ?)",
            (MAX_UNDO_STEPS,),
        )

    def _log_history(self, kind: str, item_id: int | None, detail: str) -> None:
        self.conn.execute(
            "INSERT INTO history(kind, item_id, detail, created_at) VALUES (?, ?, ?, ?)",
            (kind, item_id, detail, _now()),
        )

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["display_name"] = _display_name(d["original_name"], d["custom_name"])
        d["editable"] = d["format"] in ("JPEG", "PNG", "WEBP")
        return d

    def _unique_dest(self, folder_rel: str, filename: str, sha8: str) -> str:
        rel = f"{folder_rel}/{filename}"
        if not safe_join(self.root, rel).exists():
            return rel
        stem, ext = os.path.splitext(filename)
        cand = f"{folder_rel}/{stem}__{sha8}{ext}"
        if not safe_join(self.root, cand).exists():
            return cand
        i = 2
        while True:
            cand = f"{folder_rel}/{stem}__{sha8}__{i}{ext}"
            if not safe_join(self.root, cand).exists():
                return cand
            i += 1

    def _active_dup_groups(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM items
            WHERE status='active' AND sha256 IN (
                SELECT sha256 FROM items WHERE status='active' GROUP BY sha256 HAVING COUNT(*) >= 2
            )
            ORDER BY CASE WHEN taken_at IS NULL THEN 1 ELSE 0 END, taken_at ASC, LOWER(source_rel_path) ASC, id ASC
            """
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            grouped[r["sha256"]].append(self._row_to_dict(r))
        result: list[dict[str, Any]] = []
        for idx, (digest, members) in enumerate(grouped.items(), start=1):
            gid = members[0].get("duplicate_group") or f"D{idx:04d}"
            result.append({
                "group": gid,
                "sha256": digest,
                "count": len(members),
                "keeper_id": members[0]["id"],
                "members": members,
            })
        return result

    def state(self) -> dict[str, Any]:
        with self.lock:
            cats_rows = self.conn.execute("SELECT name, position FROM categories ORDER BY position ASC, rowid ASC").fetchall()
            counts_rows = self.conn.execute(
                "SELECT category, COUNT(*) AS cnt FROM items WHERE status='active' GROUP BY category"
            ).fetchall()
            counts = {r["category"]: r["cnt"] for r in counts_rows}
            total_active = sum(counts.values())
            unsorted_count = counts.get("", 0)
            total_deleted = self.conn.execute("SELECT COUNT(*) FROM items WHERE status='deleted'").fetchone()[0]
            categories = [{"name": r["name"], "count": counts.get(r["name"], 0)} for r in cats_rows]
            last_act = self.conn.execute("SELECT label FROM actions ORDER BY seq DESC LIMIT 1").fetchone()
            dup_groups = self._active_dup_groups()
            return {
                "workspace": str(self.root),
                "name": self.project.get("name", self.root.name),
                "source_dir": self.project.get("source_dir", ""),
                "total_active": total_active,
                "total_deleted": total_deleted,
                "unsorted_count": unsorted_count,
                "categories": categories,
                "can_undo": last_act is not None,
                "undo_label": last_act["label"] if last_act else "",
                "duplicate_group_count": len(dup_groups),
                "duplicate_extra_count": sum(g["count"] - 1 for g in dup_groups),
                "version": str(self._revision()),
            }

    def list_items(
        self,
        category: str | None = None,
        status: str = "active",
        q: str = "",
        sort: str = "time_asc",
        page: int = 1,
        page_size: int = 60,
    ) -> dict[str, Any]:
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        where = ["status = ?"]
        params: list[Any] = [status]
        if category is not None:
            where.append("category = ?")
            params.append(category)
        q_clean = q.strip()
        if q_clean:
            if q_clean.isdigit():
                where.append("(id = ? OR LOWER(original_name) LIKE ? OR LOWER(custom_name) LIKE ?)")
                like = f"%{q_clean.lower()}%"
                params.extend([int(q_clean), like, like])
            else:
                where.append("(LOWER(original_name) LIKE ? OR LOWER(custom_name) LIKE ? OR LOWER(output_rel_path) LIKE ?)")
                like = f"%{q_clean.lower()}%"
                params.extend([like, like, like])

        order = (
            "CASE WHEN taken_at IS NULL THEN 1 ELSE 0 END ASC, taken_at DESC, LOWER(source_rel_path) DESC, id DESC"
            if sort == "time_desc"
            else "CASE WHEN taken_at IS NULL THEN 1 ELSE 0 END ASC, taken_at ASC, LOWER(source_rel_path) ASC, id ASC"
        )
        where_sql = " AND ".join(where)
        with self.lock:
            total = self.conn.execute(f"SELECT COUNT(*) FROM items WHERE {where_sql}", params).fetchone()[0]
            offset = (page - 1) * page_size
            rows = self.conn.execute(
                f"SELECT * FROM items WHERE {where_sql} ORDER BY {order} LIMIT ? OFFSET ?",
                params + [page_size, offset],
            ).fetchall()
            return {
                "total": total,
                "page": page,
                "page_size": page_size,
                "items": [self._row_to_dict(r) for r in rows],
            }

    def get_item(self, item_id: int) -> dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT * FROM items WHERE id = ?", (int(item_id),)).fetchone()
            require(row is not None, "找不到该图片 ID")
            return self._row_to_dict(row)

    def create_category(self, name: str, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            clean = validate_category_name(name)
            exists = self.conn.execute("SELECT 1 FROM categories WHERE name = ?", (clean,)).fetchone()
            require(exists is None, f"分类「{clean}」已存在")
            target_dir = safe_join(self.root, clean)
            require(not target_dir.exists(), f"工作区已存在同名目录或文件「{clean}」")
            max_pos = self.conn.execute("SELECT COALESCE(MAX(position), 0) FROM categories").fetchone()[0]
            target_dir.mkdir()
            try:
                self.conn.execute(
                    "INSERT INTO categories(name, position, created_at) VALUES (?, ?, ?)",
                    (clean, max_pos + 1, _now()),
                )
                self._log_history("create_category", None, clean)
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                try:
                    target_dir.rmdir()
                except OSError:
                    pass
                raise
            return {"name": clean, "version": str(self._revision())}

    def rename_category(self, old_name: str, new_name: str, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            row = self.conn.execute("SELECT name FROM categories WHERE name = ?", (old_name,)).fetchone()
            require(row is not None, f"分类「{old_name}」不存在")
            actual_old = row["name"]
            clean_new = validate_category_name(new_name)
            require(clean_new != actual_old, "分类名未变化")
            dup = self.conn.execute("SELECT name FROM categories WHERE name = ?", (clean_new,)).fetchone()
            require(dup is None or dup["name"] == actual_old, f"分类「{clean_new}」已存在")

            old_dir = safe_join(self.root, actual_old)
            new_dir = safe_join(self.root, clean_new)
            if clean_new.casefold() != actual_old.casefold():
                require(not new_dir.exists(), f"工作区已存在同名目录「{clean_new}」")

            moved = False
            if old_dir.exists():
                shutil.move(str(old_dir), str(new_dir))
                moved = True
            else:
                new_dir.mkdir(exist_ok=True)
            try:
                self.conn.execute("UPDATE categories SET name = ? WHERE name = ?", (clean_new, actual_old))
                items = self.conn.execute(
                    "SELECT id, output_rel_path FROM items WHERE category = ? AND status = 'active'",
                    (actual_old,),
                ).fetchall()
                now = _now()
                for it in items:
                    fname = Path(it["output_rel_path"]).name
                    new_rel = f"{clean_new}/{fname}"
                    self.conn.execute(
                        "UPDATE items SET category = ?, output_rel_path = ?, updated_at = ? WHERE id = ?",
                        (clean_new, new_rel, now, it["id"]),
                    )
                self._log_history("rename_category", None, f"{actual_old} -> {clean_new}")
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                if moved:
                    shutil.move(str(new_dir), str(old_dir))
                raise
            return {"old_name": actual_old, "new_name": clean_new, "version": str(self._revision())}

    def delete_category(self, name: str, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            row = self.conn.execute("SELECT name FROM categories WHERE name = ?", (name,)).fetchone()
            require(row is not None, f"分类「{name}」不存在")
            actual = row["name"]
            cnt = self.conn.execute(
                "SELECT COUNT(*) FROM items WHERE category = ? AND status = 'active'", (actual,)
            ).fetchone()[0]
            require(cnt == 0, f"分类「{actual}」内仍有 {cnt} 张图片，无法删除")
            target_dir = safe_join(self.root, actual)
            if target_dir.exists():
                require(not any(target_dir.iterdir()), f"目录「{actual}」不为空，无法删除")
                target_dir.rmdir()
            try:
                self.conn.execute("DELETE FROM categories WHERE name = ?", (actual,))
                self._log_history("delete_category", None, actual)
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                target_dir.mkdir(exist_ok=True)
                raise
            return {"name": actual, "version": str(self._revision())}

    def classify(self, item_id: int, target_category: str, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (int(item_id),)).fetchone()
            require(row is not None, "找不到该有效图片")
            before = dict(row)
            if target_category:
                cat_row = self.conn.execute("SELECT name FROM categories WHERE name = ?", (target_category,)).fetchone()
                require(cat_row is not None, f"目标分类「{target_category}」不存在")
                target = cat_row["name"]
            else:
                target = ""
            require(target != before["category"], "图片已在该分类中")

            src = safe_join(self.root, before["output_rel_path"])
            require(src.is_file() and sha256_file(src) == before["sha256"], "图片不存在或内容与记录不一致")
            dst_folder = target or UNSORTED_DIR
            safe_join(self.root, dst_folder).mkdir(exist_ok=True)
            new_rel = self._unique_dest(dst_folder, src.name, before["sha256"][:8])
            dst = safe_join(self.root, new_rel)

            shutil.move(str(src), str(dst))
            try:
                now = _now()
                self.conn.execute(
                    "UPDATE items SET category = ?, output_rel_path = ?, updated_at = ? WHERE id = ?",
                    (target, new_rel, now, before["id"]),
                )
                label = f"#{before['id']:04d} 移至 {target or UNSORTED_DIR}"
                self._push_action("classify", label, {
                    "id": before["id"],
                    "before_category": before["category"],
                    "before_rel": before["output_rel_path"],
                    "after_category": target,
                    "after_rel": new_rel,
                    "sha256": before["sha256"],
                })
                self._log_history("classify", before["id"], f"{before['category'] or UNSORTED_DIR} -> {target or UNSORTED_DIR}")
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                shutil.move(str(dst), str(src))
                raise
            return {"id": before["id"], "category": target, "output_rel_path": new_rel, "version": str(self._revision())}

    def rename_item(self, item_id: int, custom_name: str, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (int(item_id),)).fetchone()
            require(row is not None, "找不到该有效图片")
            before = dict(row)
            desc = validate_custom_name(custom_name)

            src = safe_join(self.root, before["output_rel_path"])
            require(src.is_file() and sha256_file(src) == before["sha256"], "图片不存在或内容与记录不一致")
            base = src.name
            stem, ext = os.path.splitext(base)
            m = _PREFIX_RE.match(stem)
            require(m is not None, "当前文件名不符合时间前缀格式，无法改名")
            prefix = m.group(1)
            orig_stem = os.path.splitext(before["original_name"])[0]
            new_desc = desc or orig_stem
            new_base = prefix + new_desc + ext
            folder_rel = str(Path(before["output_rel_path"]).parent).replace("\\", "/")
            new_rel = f"{folder_rel}/{new_base}"
            new_custom = "" if new_desc == orig_stem else new_desc
            require(new_rel != before["output_rel_path"] or new_custom != before["custom_name"], "名称未变化")

            dst = safe_join(self.root, new_rel)
            if new_rel != before["output_rel_path"]:
                require(not dst.exists(), "同目录已有同名文件，请换一个名称")
                shutil.move(str(src), str(dst))
            try:
                now = _now()
                self.conn.execute(
                    "UPDATE items SET custom_name = ?, output_rel_path = ?, updated_at = ? WHERE id = ?",
                    (new_custom, new_rel, now, before["id"]),
                )
                label = f"#{before['id']:04d} 改名"
                self._push_action("rename", label, {
                    "id": before["id"],
                    "before_custom": before["custom_name"],
                    "before_rel": before["output_rel_path"],
                    "after_custom": new_custom,
                    "after_rel": new_rel,
                    "sha256": before["sha256"],
                })
                self._log_history("rename", before["id"], f"{before['output_rel_path']} -> {new_rel}")
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                if new_rel != before["output_rel_path"] and dst.exists():
                    shutil.move(str(dst), str(src))
                raise
            return {"id": before["id"], "custom_name": new_custom, "output_rel_path": new_rel, "version": str(self._revision())}

    def delete_item(self, item_id: int, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (int(item_id),)).fetchone()
            require(row is not None, "找不到该有效图片")
            before = dict(row)
            src = safe_join(self.root, before["output_rel_path"])
            require(src.is_file() and sha256_file(src) == before["sha256"], "图片不存在或内容与记录不一致")
            self.trash_dir.mkdir(parents=True, exist_ok=True)
            trash_rel = self._unique_dest(f"{INTERNAL_DIR}/trash", f"{before['id']:04d}__{src.name}", before["sha256"][:8])
            dst = safe_join(self.root, trash_rel)

            shutil.move(str(src), str(dst))
            try:
                now = _now()
                self.conn.execute("UPDATE items SET status = 'deleted', updated_at = ? WHERE id = ?", (now, before["id"]))
                label = f"#{before['id']:04d} 删除"
                self._push_action("delete", label, {
                    "id": before["id"],
                    "before_rel": before["output_rel_path"],
                    "trash_rel": trash_rel,
                    "sha256": before["sha256"],
                })
                self._log_history("delete", before["id"], f"{before['output_rel_path']} -> {trash_rel}")
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                shutil.move(str(dst), str(src))
                raise
            return {"id": before["id"], "trash_rel": trash_rel, "version": str(self._revision())}

    def cleanup_duplicates(self, group: str | None = None, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            groups = self._active_dup_groups()
            if group:
                groups = [g for g in groups if g["group"] == group]
            require(groups, "没有可清理的重复图片组")

            self.trash_dir.mkdir(parents=True, exist_ok=True)
            moved_entries: list[dict[str, Any]] = []
            try:
                now = _now()
                for g in groups:
                    for member in g["members"][1:]:
                        src = safe_join(self.root, member["output_rel_path"])
                        require(src.is_file() and sha256_file(src) == member["sha256"], f"图片 #{member['id']:04d} 内容不一致")
                        trash_rel = self._unique_dest(
                            f"{INTERNAL_DIR}/trash",
                            f"{member['id']:04d}__{src.name}",
                            member["sha256"][:8],
                        )
                        dst = safe_join(self.root, trash_rel)
                        shutil.move(str(src), str(dst))
                        moved_entries.append({
                            "id": member["id"],
                            "before_rel": member["output_rel_path"],
                            "trash_rel": trash_rel,
                            "sha256": member["sha256"],
                        })
                        self.conn.execute("UPDATE items SET status = 'deleted', updated_at = ? WHERE id = ?", (now, member["id"]))

                label = f"清理重复图片（{len(moved_entries)} 张）"
                self._push_action("cleanup_duplicates", label, {"items": moved_entries})
                self._log_history("cleanup_duplicates", None, f"removed={len(moved_entries)}")
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                for entry in reversed(moved_entries):
                    t_path = safe_join(self.root, entry["trash_rel"])
                    b_path = safe_join(self.root, entry["before_rel"])
                    if t_path.exists() and not b_path.exists():
                        shutil.move(str(t_path), str(b_path))
                raise
            return {"removed_count": len(moved_entries), "version": str(self._revision())}

    def edit_item(self, item_id: int, ops: Any, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (int(item_id),)).fetchone()
            require(row is not None, "找不到该有效图片")
            before = dict(row)
            src = safe_join(self.root, before["output_rel_path"])
            require(src.is_file() and sha256_file(src) == before["sha256"], "图片不存在或内容与记录不一致")

            img_bytes, thumb_bytes, new_w, new_h, summary = apply_edit_ops(src, before["format"], ops)
            new_sha = hashlib.sha256(img_bytes).hexdigest()

            self.edit_backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            bak_img_rel = f"{INTERNAL_DIR}/edit_backup/{stamp}__{before['id']:04d}__{src.name}"
            shutil.copy2(src, safe_join(self.root, bak_img_rel))
            thumb_path = self.thumbs_dir / f"{before['id']:04d}.jpg"
            bak_thumb_rel = ""
            old_thumb_bytes = None
            if thumb_path.is_file():
                bak_thumb_rel = f"{INTERNAL_DIR}/edit_backup/{stamp}__{before['id']:04d}__thumb.jpg"
                shutil.copy2(thumb_path, safe_join(self.root, bak_thumb_rel))
                old_thumb_bytes = thumb_path.read_bytes()
            old_img_bytes = src.read_bytes()

            wrote_img = False
            wrote_thumb = False
            try:
                atomic_write(src, img_bytes)
                wrote_img = True
                atomic_write(thumb_path, thumb_bytes)
                wrote_thumb = True
                (self.previews_dir / f"{before['id']:04d}.jpg").unlink(missing_ok=True)

                now = _now()
                self.conn.execute(
                    """
                    UPDATE items
                    SET size_bytes = ?, width = ?, height = ?, sha256 = ?, duplicate_group = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (len(img_bytes), new_w, new_h, new_sha, now, before["id"]),
                )
                label = f"#{before['id']:04d} {summary}"
                self._push_action("edit", label, {
                    "id": before["id"],
                    "before": {
                        "size_bytes": before["size_bytes"],
                        "width": before["width"],
                        "height": before["height"],
                        "sha256": before["sha256"],
                        "duplicate_group": before["duplicate_group"],
                    },
                    "after_sha256": new_sha,
                    "backup_img": bak_img_rel,
                    "backup_thumb": bak_thumb_rel,
                })
                self._log_history("edit", before["id"], summary)
                self._bump_revision()
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                if wrote_img:
                    atomic_write(src, old_img_bytes)
                if wrote_thumb:
                    if old_thumb_bytes is not None:
                        atomic_write(thumb_path, old_thumb_bytes)
                    else:
                        thumb_path.unlink(missing_ok=True)
                raise
            return {
                "id": before["id"],
                "width": new_w,
                "height": new_h,
                "size_bytes": len(img_bytes),
                "sha256": new_sha,
                "version": str(self._revision()),
            }

    def undo(self, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            self._check_version(version)
            act = self.conn.execute("SELECT * FROM actions ORDER BY seq DESC LIMIT 1").fetchone()
            require(act is not None, "没有可撤销的操作")
            kind = act["kind"]
            payload = json.loads(act["payload"])
            now = _now()

            if kind == "merge":
                from .merge_transaction import undo_merge
                return undo_merge(self, act["seq"], payload)

            if kind == "classify":
                row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (payload["id"],)).fetchone()
                require(row is not None and row["output_rel_path"] == payload["after_rel"], "记录已变化，无法撤销")
                src = safe_join(self.root, payload["after_rel"])
                require(src.is_file() and sha256_file(src) == payload["sha256"], "图片内容已变化，无法撤销")
                before_cat = payload["before_category"]
                if before_cat:
                    require(
                        self.conn.execute("SELECT 1 FROM categories WHERE name = ?", (before_cat,)).fetchone() is not None,
                        f"原分类「{before_cat}」已被删除或改名，无法撤销",
                    )
                dst_folder = before_cat or UNSORTED_DIR
                safe_join(self.root, dst_folder).mkdir(exist_ok=True)
                dst_rel = payload["before_rel"]
                if safe_join(self.root, dst_rel).exists():
                    dst_rel = self._unique_dest(dst_folder, src.name, payload["sha256"][:8])
                dst = safe_join(self.root, dst_rel)
                shutil.move(str(src), str(dst))
                try:
                    self.conn.execute(
                        "UPDATE items SET category = ?, output_rel_path = ?, updated_at = ? WHERE id = ?",
                        (before_cat, dst_rel, now, payload["id"]),
                    )
                    self.conn.execute("DELETE FROM actions WHERE seq = ?", (act["seq"],))
                    self._log_history("undo", payload["id"], act["label"])
                    self._bump_revision()
                    self.conn.commit()
                except BaseException:
                    self.conn.rollback()
                    shutil.move(str(dst), str(src))
                    raise
                return {"id": payload["id"], "kind": kind, "version": str(self._revision())}

            if kind == "rename":
                row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (payload["id"],)).fetchone()
                require(row is not None and row["output_rel_path"] == payload["after_rel"], "记录已变化，无法撤销")
                src = safe_join(self.root, payload["after_rel"])
                require(src.is_file() and sha256_file(src) == payload["sha256"], "图片内容已变化，无法撤销")
                dst = safe_join(self.root, payload["before_rel"])
                moved = False
                if payload["before_rel"] != payload["after_rel"]:
                    require(not dst.exists(), "原文件名已被占用，无法撤销")
                    shutil.move(str(src), str(dst))
                    moved = True
                try:
                    self.conn.execute(
                        "UPDATE items SET custom_name = ?, output_rel_path = ?, updated_at = ? WHERE id = ?",
                        (payload["before_custom"], payload["before_rel"], now, payload["id"]),
                    )
                    self.conn.execute("DELETE FROM actions WHERE seq = ?", (act["seq"],))
                    self._log_history("undo", payload["id"], act["label"])
                    self._bump_revision()
                    self.conn.commit()
                except BaseException:
                    self.conn.rollback()
                    if moved:
                        shutil.move(str(dst), str(src))
                    raise
                return {"id": payload["id"], "kind": kind, "version": str(self._revision())}

            if kind == "delete":
                row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'deleted'", (payload["id"],)).fetchone()
                require(row is not None, "记录已变化，无法撤销")
                src = safe_join(self.root, payload["trash_rel"])
                require(src.is_file() and sha256_file(src) == payload["sha256"], "回收站文件不存在或已变化，无法撤销")
                dst_rel = payload["before_rel"]
                safe_join(self.root, str(Path(dst_rel).parent).replace("\\", "/")).mkdir(exist_ok=True)
                if safe_join(self.root, dst_rel).exists():
                    dst_rel = self._unique_dest(str(Path(dst_rel).parent).replace("\\", "/"), Path(dst_rel).name, payload["sha256"][:8])
                dst = safe_join(self.root, dst_rel)
                shutil.move(str(src), str(dst))
                try:
                    self.conn.execute(
                        "UPDATE items SET status = 'active', output_rel_path = ?, updated_at = ? WHERE id = ?",
                        (dst_rel, now, payload["id"]),
                    )
                    self.conn.execute("DELETE FROM actions WHERE seq = ?", (act["seq"],))
                    self._log_history("undo", payload["id"], act["label"])
                    self._bump_revision()
                    self.conn.commit()
                except BaseException:
                    self.conn.rollback()
                    shutil.move(str(dst), str(src))
                    raise
                return {"id": payload["id"], "kind": kind, "version": str(self._revision())}

            if kind == "cleanup_duplicates":
                restored: list[tuple[Path, Path]] = []
                try:
                    for entry in payload["items"]:
                        row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'deleted'", (entry["id"],)).fetchone()
                        require(row is not None, f"记录 #{entry['id']:04d} 已变化，无法撤销")
                        src = safe_join(self.root, entry["trash_rel"])
                        require(src.is_file() and sha256_file(src) == entry["sha256"], f"回收站文件 #{entry['id']:04d} 缺失或已变化")
                        dst_rel = entry["before_rel"]
                        safe_join(self.root, str(Path(dst_rel).parent).replace("\\", "/")).mkdir(exist_ok=True)
                        if safe_join(self.root, dst_rel).exists():
                            dst_rel = self._unique_dest(str(Path(dst_rel).parent).replace("\\", "/"), Path(dst_rel).name, entry["sha256"][:8])
                        dst = safe_join(self.root, dst_rel)
                        shutil.move(str(src), str(dst))
                        restored.append((src, dst))
                        self.conn.execute(
                            "UPDATE items SET status = 'active', output_rel_path = ?, updated_at = ? WHERE id = ?",
                            (dst_rel, now, entry["id"]),
                        )
                    self.conn.execute("DELETE FROM actions WHERE seq = ?", (act["seq"],))
                    self._log_history("undo", None, act["label"])
                    self._bump_revision()
                    self.conn.commit()
                except BaseException:
                    self.conn.rollback()
                    for src, dst in reversed(restored):
                        if dst.exists() and not src.exists():
                            shutil.move(str(dst), str(src))
                    raise
                return {"restored_count": len(restored), "kind": kind, "version": str(self._revision())}

            if kind == "edit":
                row = self.conn.execute("SELECT * FROM items WHERE id = ? AND status = 'active'", (payload["id"],)).fetchone()
                require(row is not None and row["sha256"] == payload["after_sha256"], "记录已变化，无法撤销")
                target = safe_join(self.root, row["output_rel_path"])
                require(target.is_file() and sha256_file(target) == payload["after_sha256"], "图片内容已变化，无法撤销")
                bak_img = safe_join(self.root, payload["backup_img"])
                b = payload["before"]
                require(bak_img.is_file() and sha256_file(bak_img) == b["sha256"], "编辑备份不存在或已变化，无法撤销")
                thumb_path = self.thumbs_dir / f"{payload['id']:04d}.jpg"
                bak_thumb = safe_join(self.root, payload["backup_thumb"]) if payload.get("backup_thumb") else None
                cur_img_bytes = target.read_bytes()
                cur_thumb_bytes = thumb_path.read_bytes() if thumb_path.is_file() else None
                try:
                    atomic_write(target, bak_img.read_bytes())
                    if bak_thumb and bak_thumb.is_file():
                        atomic_write(thumb_path, bak_thumb.read_bytes())
                    (self.previews_dir / f"{payload['id']:04d}.jpg").unlink(missing_ok=True)
                    self.conn.execute(
                        """
                        UPDATE items
                        SET size_bytes = ?, width = ?, height = ?, sha256 = ?, duplicate_group = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (b["size_bytes"], b["width"], b["height"], b["sha256"], b["duplicate_group"], now, payload["id"]),
                    )
                    self.conn.execute("DELETE FROM actions WHERE seq = ?", (act["seq"],))
                    self._log_history("undo", payload["id"], act["label"])
                    self._bump_revision()
                    self.conn.commit()
                except BaseException:
                    self.conn.rollback()
                    atomic_write(target, cur_img_bytes)
                    if cur_thumb_bytes is not None:
                        atomic_write(thumb_path, cur_thumb_bytes)
                    raise
                return {"id": payload["id"], "kind": kind, "version": str(self._revision())}

            raise ValueError(f"不支持撤销操作类型：{kind}")

    def ensure_thumb(self, item_id: int) -> Path:
        item = self.get_item(item_id)
        thumb = self.thumbs_dir / f"{item['id']:04d}.jpg"
        if not thumb.is_file():
            src = safe_join(self.root, item["output_rel_path"])
            require(src.is_file(), "原图文件不存在")
            generate_thumbnail(src, thumb)
        return thumb

    def ensure_preview(self, item_id: int) -> Path:
        item = self.get_item(item_id)
        prev = self.previews_dir / f"{item['id']:04d}.jpg"
        if not prev.is_file():
            src = safe_join(self.root, item["output_rel_path"])
            require(src.is_file(), "原图文件不存在")
            generate_preview(src, prev)
        return prev

    def full_image_path(self, item_id: int) -> tuple[Path, str]:
        item = self.get_item(item_id)
        p = safe_join(self.root, item["output_rel_path"])
        require(p.is_file(), "图片文件不存在")
        mime = {
            "JPEG": "image/jpeg",
            "PNG": "image/png",
            "WEBP": "image/webp",
            "GIF": "image/gif",
            "HEIC": "image/heic",
        }.get(item["format"], "application/octet-stream")
        return p, mime

    def get_report(self) -> dict[str, Any]:
        with self.lock:
            st = self.state()
            ts_rows = self.conn.execute(
                "SELECT time_source, COUNT(*) AS cnt FROM items WHERE status='active' GROUP BY time_source"
            ).fetchall()
            tc_rows = self.conn.execute(
                "SELECT time_confidence, COUNT(*) AS cnt FROM items WHERE status='active' GROUP BY time_confidence"
            ).fetchall()
            import_rep_path = self.internal / "import_report.json"
            import_rep = json.loads(import_rep_path.read_text(encoding="utf-8")) if import_rep_path.is_file() else {}
            return {
                "project": self.project,
                "total_active": st["total_active"],
                "total_deleted": st["total_deleted"],
                "unsorted_count": st["unsorted_count"],
                "categories": st["categories"],
                "time_source_counts": {r["time_source"]: r["cnt"] for r in ts_rows},
                "time_confidence_counts": {r["time_confidence"]: r["cnt"] for r in tc_rows},
                "duplicate_groups": self._active_dup_groups(),
                "import_report": import_rep,
            }

    def export_csv(self) -> bytes:
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT * FROM items
                ORDER BY CASE WHEN taken_at IS NULL THEN 1 ELSE 0 END, taken_at ASC, id ASC
                """
            ).fetchall()
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow([
            "id", "拍摄时间", "时间来源", "时间可信度", "原文件名", "显示名",
            "分类", "输出相对路径", "格式", "宽", "高", "字节数", "SHA256", "状态",
        ])
        for r in rows:
            w.writerow([
                f"{r['id']:04d}",
                r["taken_at"] or "",
                r["time_source"],
                r["time_confidence"],
                r["original_name"],
                _display_name(r["original_name"], r["custom_name"]),
                r["category"] or UNSORTED_DIR,
                r["output_rel_path"],
                r["format"],
                r["width"] or "",
                r["height"] or "",
                r["size_bytes"],
                r["sha256"],
                r["status"],
            ])
        return buf.getvalue().encode("utf-8-sig")
