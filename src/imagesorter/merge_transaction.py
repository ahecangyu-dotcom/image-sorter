"""Recoverable file transfers across independent WAL databases.

Commit the donor first and the target last. Both transactions write the same
operation id. If only the donor committed, its before-images are in the ledger.
"""
import errno
import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path

from .fs import (INVALID_CHARS_RE, UNSORTED_DIR, atomic_write, require,
                 safe_join, sha256_file, validate_category_name)
from .media import IMAGE_EXTS
from .merge import DB, empty_dirs, identify, identity, protected, revision
from .scanner import build_base_filename

LEDGER = ".imagesorter/merge_pending.json"
COLUMNS = ("id", "source_rel_path", "original_name", "format", "size_bytes", "width",
           "height", "taken_at", "time_source", "time_confidence", "sha256",
           "duplicate_group", "category", "custom_name", "output_rel_path",
           "status", "created_at", "updated_at")


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def insert(db, row):
    db.execute(f"INSERT INTO items({','.join(COLUMNS)}) VALUES ({','.join('?' for _ in COLUMNS)})",
               [row[k] for k in COLUMNS])


def choose_name(root, folder, name, digest, reserved):
    directory = safe_join(root, folder)
    if directory not in reserved:
        reserved[directory] = {p.name.casefold() for p in directory.iterdir()} if directory.exists() else set()
    names = reserved[directory]
    stem, ext = os.path.splitext(name)
    result = name
    i = 1
    while result.casefold() in names:
        result = stem + "__" + digest[:8] + (f"__{i}" if i > 1 else "") + ext
        i += 1
    names.add(result.casefold())
    return f"{folder}/{result}"


def filename(c):
    name = Path(c["path"]).name
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)__.+", name)
    if match and len(name) <= 200:
        try:
            datetime.strptime(match[1], "%Y-%m-%d_%H-%M-%S")
            return name
        except ValueError:
            if name.startswith("9999-99-99_00-00-00__时间未知__"):
                return name
    original = c["original_name"]
    desc = INVALID_CHARS_RE.sub("_", c["custom_name"] or Path(original).stem).strip(" .")
    return build_base_filename(c["taken_at"], (desc or "图片") + Path(name).suffix, c["sha256"][:8])


def make_plan(store, job, keep):
    totals = job.totals(keep)
    plan = dict(job=job.id, identity=job.identity, target=str(store.root), donor=str(job.donor), kind=job.kind,
                source_version=job.source_version, moves=[], added=[], categories=totals["new_categories"],
                created_dirs=[], cleaned=[], original=[], donor_rows=[], refreshed=[])
    reserved = {}
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    next_id = store.conn.execute("SELECT COALESCE(MAX(id),0) FROM items").fetchone()[0]
    rows = {side: {r["id"]: r for r in items} for side, items in job.rows.items()}
    for n, (key, c) in enumerate(job.candidates.items(), 1):
        job.progress = dict(checking=n, total=len(job.candidates), current_path=c["path"])
        side, rel, digest = c["side"], c["path"], c["sha256"]
        root = store.root if side == "target" else job.donor
        path = safe_join(root, rel)
        require(path.is_file() and sha256_file(path) == digest, f"文件已变化，请重新扫描：{rel}")
        row = rows.get(side, {}).get(c["item_id"])
        trash = "group_id" in c and key not in keep
        if side == "target":
            refresh = row["duplicate_group"] is not None or row["sha256"] != digest
            if refresh:
                plan["refreshed"].append([row["id"], digest])
            if trash or refresh:
                plan["original"].append(row)
        elif row:
            plan["donor_rows"].append(row)
        if trash:
            destination = side
            if row:
                folder = ".imagesorter/trash"
                name = f"{row['id']:04d}__{path.name}"
            else:
                folder = "_删除回收站"
                name = f"merge_{stamp}__{key}__{path.name}"
            name = name if len(name) <= 210 else name[:190] + "__" + digest[:8] + path.suffix
        elif side == "donor":
            destination = "target"
            folder = c["category"] or UNSORTED_DIR
            name = filename(c)
        else:
            continue
        dest_root = store.root if destination == "target" else job.donor
        if os.name == "nt" and len(str(dest_root / folder / name)) > 230:
            name = build_base_filename(c["taken_at"], digest[:16] + path.suffix, digest[:8])
            if trash:
                name = ("merge_" + stamp if not row else str(row["id"])) + "__" + digest[:16] + path.suffix
        dest = choose_name(dest_root, folder, name, digest, reserved)
        safe_join(dest_root, dest)
        if not (dest_root / folder).exists() and [destination, folder] not in plan["created_dirs"]:
            plan["created_dirs"].append([destination, folder])
        plan["moves"].append(dict(side=side, src=rel, destination=destination, dst=dest,
                                  sha=digest, item_id=c["item_id"], trash=trash))
        if not trash:
            next_id += 1
            item = {k: c[k] for k in COLUMNS if k in c}
            item.update(id=next_id, source_rel_path=rel, output_rel_path=dest, duplicate_group=None,
                        status="active", created_at=now(), updated_at=now())
            plan["added"].append(item)
    return plan


def transfer(src, dst, digest, staging=None):
    """No replacement, including races. For EXDEV unlink only after a verified durable copy."""
    require(src.is_file() and not dst.exists(), f"文件缺失或目标已占用：{src.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            src.rename(dst)
        else:
            os.link(src, dst)
            src.unlink()
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise
        # Never expose a partial copy under an image name. Even a failed copy
        # stays in a private, uniquely named file, never replacing a destination.
        staging = staging or dst.parent
        staging.mkdir(parents=True, exist_ok=True)
        stage = staging / (".merge-" + uuid.uuid4().hex + ".part")
        with src.open("rb") as source, stage.open("xb") as output:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        require(sha256_file(stage) == digest == sha256_file(src), "跨卷移动校验失败")
        shutil.copystat(src, stage)
        if os.name == "nt":
            stage.rename(dst)
        else:
            os.link(stage, dst)
            stage.unlink()
        src.unlink()


def endpoints(plan, move, undo):
    side = move["side"]
    require(side in ("target", "donor"), "操作清单来源错误")
    require("\\" not in move["src"], "原路径无效")
    original = safe_join(Path(plan[side]), move["src"])
    require(not move["src"].startswith(("/", ".", "_")) or "/" not in move["src"], "原路径无效")
    require(original.suffix.lower() in IMAGE_EXTS, "图片扩展名无效")
    destination = side if move["trash"] else "target"
    require(destination == move["destination"], "目标不匹配")
    if move["trash"]:
        folder = "_删除回收站" if side == "donor" and plan["kind"] != "workspace" else ".imagesorter/trash"
        require(move["dst"] == folder + "/" + Path(move["dst"]).name, "回收站路径无效")
    else:
        folder, name = move["dst"].split("/", 1)
        require(side == "donor" and Path(name).name == name and "\\" not in name, "目标路径无效")
        if folder != UNSORTED_DIR:
            validate_category_name(folder)
    dest = safe_join(Path(plan[destination]), move["dst"])
    require(dest.suffix.lower() in IMAGE_EXTS, "目标后缀无效")
    return (dest, original) if undo else (original, dest)


def trash_for(plan, side):
    folder = "_删除回收站" if side == "donor" and plan["kind"] != "workspace" else ".imagesorter/trash"
    return safe_join(Path(plan[side]), folder)


def donor_db(plan):
    if plan["kind"] != "workspace":
        return nullcontext(None)
    path = safe_join(Path(plan["donor"]), DB)
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def marker(db):
    row = db.execute("SELECT value FROM meta WHERE key='last_merge'").fetchone()
    return row[0] if row else None


def mark(db, token):
    db.execute("INSERT OR REPLACE INTO meta VALUES ('last_merge',?)", (token,))


def validate_roots(store, plan):
    donor = Path(plan["donor"])
    require(store.root == Path(plan["target"]) and donor.is_absolute() and donor.resolve() == donor
            and identify(store.root, donor) == plan["kind"], "工作区或来源目录已变化")
    require(identity(donor, plan["kind"]) == plan["identity"], "来源目录或清单已被替换")
    return donor


def restore_rows(db, rows):
    for row in rows:
        db.execute("DELETE FROM items WHERE id=?", (row["id"],))
        insert(db, row)


def apply_sql(store, donor, plan, undo):
    db = store.conn
    if undo:
        for item in plan["added"]:
            db.execute("DELETE FROM items WHERE id=?", (item["id"],))
        restore_rows(db, plan["original"])
        if donor:
            restore_rows(donor, plan["donor_rows"])
        for category in plan["categories"]:
            path = safe_join(store.root, validate_category_name(category))
            if not path.exists() or not any(path.iterdir()):
                db.execute("DELETE FROM categories WHERE name=? AND NOT EXISTS "
                           "(SELECT 1 FROM items WHERE category=? AND status='active')", (category, category))
        db.execute("DELETE FROM actions WHERE seq=?", (plan["seq"],))
        store._log_history("undo", None, "撤销合并 " + plan["job"])
    else:
        pos = db.execute("SELECT COALESCE(MAX(position),0) FROM categories").fetchone()[0]
        for i, category in enumerate(plan["categories"], 1):
            db.execute("INSERT INTO categories VALUES (?,?,?)", (category, pos+i, now()))
        for item_id, digest in plan["refreshed"]:
            db.execute("UPDATE items SET duplicate_group=NULL,sha256=? WHERE id=?", (digest, item_id))
        for m in plan["moves"]:
            if m["item_id"] is None:
                continue
            conn = db if m["side"] == "target" else donor
            if m["trash"]:
                conn.execute("UPDATE items SET status='deleted',output_rel_path=?,updated_at=? WHERE id=?",
                             (m["dst"], now(), m["item_id"]))
            else:
                donor.execute("DELETE FROM items WHERE id=?", (m["item_id"],))
        for item in plan["added"]:
            insert(db, item)
        store._push_action("merge", "合并文件夹：" + Path(plan["donor"]).name, plan)
        store._log_history("merge", None, plan["job"])
    if donor:
        donor.execute("UPDATE meta SET value=? WHERE key='revision'", (str(revision(donor)+1),))
    store._bump_revision()


def remove_created(plan):
    for side, rel in reversed(plan["created_dirs"]):
        if rel in plan["categories"]:
            validate_category_name(rel)
        require(side in ("target", "donor") and
                (rel in ("_删除回收站", ".imagesorter/trash", UNSORTED_DIR) or rel in plan["categories"]),
                "目录清单无效")
        try:
            safe_join(Path(plan[side]), rel).rmdir()
        except OSError:
            pass


def recreate(root, rel):
    folder = safe_join(root, rel)
    require(all(not part.startswith((".", "_")) for part in folder.relative_to(root).parts),
            "不能恢复内部目录")
    folder.mkdir(parents=True, exist_ok=True)


def recover(store):
    """Idempotent on open and on exceptions. Keep the ledger on any conflict."""
    path = safe_join(store.root, LEDGER)
    if not path.exists():
        return
    with path.open("rb") as stream:
        ledger = json.loads(stream.readline())
        progress = stream.read()
    plan, undo, token = ledger["plan"], ledger["undo"], ledger["token"]
    if marker(store.conn) != token:
        donor_root = validate_roots(store, plan)
        moves = list(reversed(plan["moves"])) if undo else plan["moves"]
        # A crash may fall between the rename and the completion byte.
        started = progress.count(b">")
        for m in reversed(moves[:started]):
            src, dst = endpoints(plan, m, undo)
            if src.is_file():
                require(sha256_file(src) == m["sha"], "恢复时原路径被占用")
                if dst.is_file() and sha256_file(dst) == m["sha"]:
                    # Interrupted link/copy: keep the extra bytes out of the live tree.
                    trash = safe_join(store.root, ".imagesorter/trash")
                    trash.mkdir(exist_ok=True)
                    transfer(dst, trash / ("partial_" + uuid.uuid4().hex + dst.suffix), sha256_file(dst))
                continue
            require(dst.is_file() and sha256_file(dst) == m["sha"], "恢复时文件缺失或已改变")
            transfer(dst, src, m["sha"], trash_for(plan, m["destination"] if undo else m["side"]))
        with donor_db(plan) as donor:
            if donor:
                donor.execute("BEGIN IMMEDIATE")
                if marker(donor) == token:
                    require(revision(donor) == ledger["revision"] + 1, "来源已变化，不能覆盖")
                    donor.executemany("DELETE FROM items WHERE id=?", [(r["id"],) for r in plan["donor_rows"]])
                    for row in ledger["before"]:
                        insert(donor, row)
                    donor.execute("UPDATE meta SET value=? WHERE key='revision'", (str(ledger["revision"]),))
                    donor.execute("DELETE FROM meta WHERE key='last_merge'")
                    if ledger["previous"]:
                        mark(donor, ledger["previous"])
                    donor.commit()
        if not undo:
            remove_created(plan)
        else:
            for rel in reversed(plan["cleaned"]):
                try:
                    safe_join(donor_root, rel).rmdir()
                except OSError:
                    pass
    elif undo:
        validate_roots(store, plan)
        remove_created(plan)
    path.unlink()


def commit_target(db):
    # Last durable boundary. Its marker decides recovery, even on a torn journal tail.
    db.commit()


def run_transaction(store, job=None, keep=None, inverse=None):
    undo = inverse is not None
    db = store.conn
    path = safe_join(store.root, LEDGER)
    token = uuid.uuid4().hex
    written = False
    db.execute("BEGIN IMMEDIATE")
    try:
        require(not path.exists(), "存在未完成合并，请重新打开工作区")
        if undo:
            plan = inverse
            latest = db.execute("SELECT MAX(seq) FROM actions").fetchone()[0]
            require(latest == plan["seq"], "撤销记录已变化，请刷新")
        else:
            store._check_version(job.version)
            require(identity(job.donor, job.kind) == job.identity, "来源已变化，请重新扫描")
            plan = make_plan(store, job, keep)
        root = validate_roots(store, plan)
        ledger = dict(plan=plan, token=token, undo=undo)
        with donor_db(plan) as donor:
            if donor:
                donor.execute("BEGIN IMMEDIATE")
                require(revision(donor) == plan["source_version"] + int(undo), "来源版本已变化")
                ids = {r["id"] for r in plan["donor_rows"]}
                before = [dict(r) for r in donor.execute("SELECT * FROM items") if r["id"] in ids]
                ledger.update(previous=marker(donor), revision=revision(donor), before=before)
            moves = list(reversed(plan["moves"])) if undo else plan["moves"]
            for m in moves:
                src, dst = endpoints(plan, m, undo)
                require(not dst.exists(), f"目标路径已存在：{dst.name}")
                if undo:
                    require(src.is_file() and sha256_file(src) == m["sha"], f"文件缺失或已更改：{src.name}")
            atomic_write(path, json.dumps(ledger, ensure_ascii=False).encode("utf8") + b"\n")
            written = True
            if undo:
                for rel in plan["cleaned"]:
                    recreate(root, rel)
            else:
                # An earlier undo may have left stale, id-keyed generated previews.
                for item in plan["added"]:
                    for folder in ("thumbs", "previews"):
                        cache = safe_join(store.root, f".imagesorter/{folder}/{item['id']:04d}.jpg")
                        if cache.is_file():
                            transfer(cache, cache.with_name(token + "_" + cache.name), sha256_file(cache))
            added = 0
            with path.open("ab", buffering=0) as journal:
                for i, m in enumerate(moves, 1):
                    src, dst = endpoints(plan, m, undo)
                    require(not dst.exists(), "目标路径已被占用")
                    require(src.is_file() and sha256_file(src) == m["sha"], f"图片内容已变化：{src.name}")
                    journal.write(b">")
                    os.fsync(journal.fileno())
                    transfer(src, dst, m["sha"], trash_for(plan, m["side"] if undo else m["destination"]))
                    journal.write(b"+")
                    added += int(not m["trash"])
                    if job:
                        job.progress = dict(moved=i, total=len(moves), added=added, recycled=i-added,
                                            current_path=m["src"])
                apply_sql(store, donor, plan, undo)
                mark(db, token)
                if donor:
                    mark(donor, token)
                    donor.commit()
                    journal.write(b"D")
                commit_target(db)
    except BaseException:
        db.rollback()
        if written:
            recover_locked(store)
        raise
    if undo:
        remove_created(plan)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # Already committed. A new open recognizes the token and finishes cleanup.
        if job:
            job.warnings.append("合并已提交，请重新打开工作区完成清单清理")
    return plan


def recover_locked(store):
    # Serialize recovery against another instance still performing the moves.
    with store.lock, store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        recover(store)


def execute(store, job, keep):
    with store.lock:
        totals = job.totals(keep)
        plan = run_transaction(store, job, keep)
        job.summary.update(totals, version=str(store._revision()), cleaned=[], cleanup_done=False)
        job.seq = store.conn.execute("SELECT MAX(seq) FROM actions").fetchone()[0]
        job.empty = empty_dirs(Path(plan["donor"]))
        job.summary["empty_count"] = len(job.empty)


def undo_merge(store, seq, plan):
    plan["seq"] = seq
    run_transaction(store, inverse=plan)
    return dict(kind="merge", job_id=plan["job"], version=str(store._revision()))


def action(store, job):
    row = store.conn.execute("SELECT seq,kind,payload FROM actions ORDER BY seq DESC LIMIT 1").fetchone()
    if row and row["kind"] == "merge":
        plan = json.loads(row["payload"])
        if plan["job"] == job.id:
            return row["seq"], plan
    return None


def cleanup(store, job, preview=False):
    with store.lock, store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        require(job.phase == "done", "合并尚未完成")
        row = store.conn.execute(
            "SELECT seq,payload FROM actions WHERE kind='merge' AND seq=?", (job.seq,)).fetchone()
        require(row, "合并已撤销或撤销记录已过期")
        seq, plan = row["seq"], json.loads(row["payload"])
        require(plan["job"] == job.id, "任务与撤销记录不匹配")
        root = validate_roots(store, plan)
        require(root == job.donor, "来源目录不匹配")
        eligible = set(job.empty).difference(plan["cleaned"])
        paths = [p for p in empty_dirs(root) if p in eligible]
        if preview:
            return dict(paths=paths, remaining=len(paths))
        removed = []
        # Persist intent before rmdir. A crash can only cause an extra mkdir on undo.
        original = plan["cleaned"][:]
        plan["cleaned"] = list(dict.fromkeys(original + paths))
        save = "UPDATE actions SET payload=? WHERE seq=?"
        store.conn.execute(save, (json.dumps(plan, ensure_ascii=False), seq))
        store.conn.commit()
        for rel in paths:
            try:
                folder = safe_join(root, rel)
                if not protected(folder):
                    folder.rmdir()
                    removed.append(rel)
            except (OSError, ValueError):
                continue
        plan["cleaned"] = list(dict.fromkeys(original + removed))
        store.conn.execute(save, (json.dumps(plan, ensure_ascii=False), seq))
        remaining = len(eligible.intersection(empty_dirs(root)))
        job.summary.update(cleaned=plan["cleaned"], empty_count=remaining, cleanup_done=not remaining)
        return dict(removed=len(removed), remaining=remaining, paths=removed)
