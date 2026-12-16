"""Filesystem safety helpers, directory browsing, and recent-projects config."""

from __future__ import annotations

import hashlib
import json
import os
import re
import string
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

INTERNAL_DIR = ".imagesorter"
UNSORTED_DIR = "待分类"
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def require(ok: Any, msg: str) -> None:
    if not ok:
        raise ValueError(msg)


def validate_category_name(name: Any) -> str:
    require(isinstance(name, str), "分类名无效")
    name = name.strip()
    require(1 <= len(name) <= 24, "分类名长度需为 1–24 个字符")
    require(not INVALID_CHARS_RE.search(name), '分类名不能包含非法字符 \\ / : * ? " < > | 或控制字符')
    require(
        name == name.rstrip(" .") and not name.startswith(("_", ".")) and ".." not in name,
        "分类名不能以 _ 或 . 开头，不能以空格或 . 结尾，且不能包含 ..",
    )
    require(
        name.upper() not in RESERVED_NAMES and not Path(name).is_reserved(),
        "分类名不能使用系统保留名称",
    )
    require(
        name.casefold() not in {UNSORTED_DIR.casefold(), INTERNAL_DIR.casefold()},
        f"分类名不能使用保留目录名「{name}」",
    )
    return name


def validate_custom_name(desc: Any) -> str:
    require(isinstance(desc, str), "描述名无效")
    desc = desc.strip()
    if not desc:
        return ""
    require(len(desc) <= 60, "描述名过长（最多 60 字）")
    require(not INVALID_CHARS_RE.search(desc), '描述名不能包含非法字符 \\ / : * ? " < > | 或控制字符')
    require(
        desc == desc.rstrip(" .") and ".." not in desc and desc not in (".", ".."),
        "描述名不能以空格或 . 结尾，且不能包含 ..",
    )
    return desc


def is_link(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        if hasattr(p, "is_junction") and p.is_junction():
            return True
    except OSError:
        return True
    return False


def safe_join(root: Path, rel: str) -> Path:
    root_res = root.resolve()
    p = root_res
    parts = [part for part in rel.replace("\\", "/").split("/") if part != ""]
    require(parts, "路径无效")
    for name in parts:
        require(
            name not in (".", "..")
            and name.rstrip(" .") == name
            and not re.search(r'[:*?"<>|\x00-\x1f]', name)
            and not Path(name).is_reserved(),
            "路径无效",
        )
        p = p / name
        require(not is_link(p), "拒绝链接路径")
    require(p.resolve().is_relative_to(root_res), "路径越界")
    return p


def paths_overlap(a: Path, b: Path) -> bool:
    ra, rb = a.resolve(), b.resolve()
    return ra == rb or ra.is_relative_to(rb) or rb.is_relative_to(ra)


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def list_drives() -> list[str]:
    if os.name == "nt":
        return [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
    return ["/"]


def is_valid_workspace(path: Path) -> bool:
    pj = path / INTERNAL_DIR / "project.json"
    if not pj.is_file():
        return False
    try:
        data = json.loads(pj.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("status") == "ready"
    except Exception:
        return False


def list_directories(path_str: str | None = None) -> dict[str, Any]:
    drives = list_drives()
    if not path_str:
        return {
            "path": "",
            "parent": "",
            "drives": drives,
            "dirs": [{"name": d, "path": d, "is_workspace": False} for d in drives],
            "is_workspace": False,
        }
    target = Path(path_str).expanduser()
    require(target.exists() and target.is_dir(), "目录不存在或无法访问")
    target = target.resolve()
    parent = str(target.parent) if target.parent != target else ""
    dirs: list[dict[str, Any]] = []
    try:
        entries = sorted(target.iterdir(), key=lambda x: x.name.casefold())
    except PermissionError:
        raise ValueError("没有权限访问该目录")
    for entry in entries:
        try:
            if not entry.is_dir() or is_link(entry):
                continue
            dirs.append({
                "name": entry.name,
                "path": str(entry),
                "is_workspace": is_valid_workspace(entry),
            })
        except OSError:
            continue
    return {
        "path": str(target),
        "parent": parent,
        "drives": drives,
        "dirs": dirs,
        "is_workspace": is_valid_workspace(target),
    }


def recent_config_path() -> Path:
    override = os.environ.get("IMAGESORTER_CONFIG_DIR")
    if override:
        return Path(override) / "recent.json"
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "ImageSorter" / "recent.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "imagesorter" / "recent.json"


def load_recent() -> list[dict[str, Any]]:
    cfg = recent_config_path()
    if not cfg.is_file():
        return []
    try:
        items = json.loads(cfg.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            return []
    except Exception:
        return []
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        p = Path(item["path"])
        entry = dict(item)
        entry["exists"] = p.is_dir() and is_valid_workspace(p)
        result.append(entry)
    return result


def save_recent(items: list[dict[str, Any]]) -> None:
    cfg = recent_config_path()
    clean = [{k: v for k, v in it.items() if k != "exists"} for it in items[:20]]
    atomic_write(cfg, json.dumps(clean, ensure_ascii=False, indent=2).encode("utf-8"))


def add_recent(workspace: Path, name: str, item_count: int) -> None:
    ws_str = str(workspace.resolve())
    items = [it for it in load_recent() if Path(it["path"]).resolve() != workspace.resolve()]
    items.insert(0, {
        "path": ws_str,
        "name": name,
        "item_count": item_count,
        "last_opened": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    save_recent(items)


def remove_recent(path_str: str) -> None:
    target = path_str.strip().lower()
    items = [it for it in load_recent() if it["path"].strip().lower() != target]
    save_recent(items)
