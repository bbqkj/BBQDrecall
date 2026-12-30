"""SQLite 元数据层。

约定：向量永远不进 SQLite。frames.id 同时是向量存储里的槽位号
（AUTOINCREMENT 保证 id 不复用，所以删掉的槽位不会被后来的数据覆盖）。
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    source   TEXT    NOT NULL,
    path     TEXT    NOT NULL UNIQUE,
    kind     TEXT    NOT NULL,
    ext      TEXT    NOT NULL DEFAULT '',
    size     INTEGER NOT NULL DEFAULT 0,
    mtime    REAL    NOT NULL DEFAULT 0,
    status   TEXT    NOT NULL DEFAULT 'pending',
    err      TEXT,
    n_frames INTEGER NOT NULL DEFAULT 0,
    added_at REAL    NOT NULL DEFAULT 0,
    done_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_source ON files(source);
CREATE INDEX IF NOT EXISTS idx_files_size_mtime ON files(size, mtime);

CREATE TABLE IF NOT EXISTS frames (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    ts      REAL,
    phash   TEXT
);
CREATE INDEX IF NOT EXISTS idx_frames_file ON frames(file_id);

CREATE TABLE IF NOT EXISTS index_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- 目录 mtime 缓存（2026-10-14）：扫描提速用。纯缓存，随时可以整表丢掉重建。
-- NTFS 语义（已实测）：目录里「新建/删除/改名」任何直接子项 → 该目录 mtime 变；
-- 深层变化只影响那一层的目录，父目录不动。于是「mtime 没变」⇒ 这个目录的直接
-- 子项集合没变 ⇒ 它的媒体文件清单也没变，可以不 scandir、不逐个 stat 直接跳过。
-- 这正好绕开慢盘（机械硬盘上逐个 stat 25.8 万个文件要 100s 量级）。
-- 唯一盲区：文件**内容原地改写**（路径/大小变了但目录条目没变）——所以留了
-- 「全量重扫」（ingest.scan(full=True)）作为兜底，忽略本表逐文件真比对。
--
-- children 存「直接子目录」的下标来源：遍历时不再查库、也不靠 parent 反查 ——
-- 来源目录互相嵌套时，一个目录可能同时属于两个来源，靠 parent 单值会被覆盖。
CREATE TABLE IF NOT EXISTS dirs (
    path     TEXT NOT NULL PRIMARY KEY,
    mtime    REAL NOT NULL DEFAULT 0,
    files    TEXT NOT NULL DEFAULT '[]',   -- 直属于该目录的媒体文件 JSON: [[path, kind], ...]
    children TEXT NOT NULL DEFAULT '[]'    -- 直接子目录 JSON: [path, ...]
);
"""

# 后加的列（老库要补），用 ALTER TABLE 幂等加：SQLite 没有 IF NOT EXISTS 写法
MIGRATIONS = (
    ("files", "dur", "REAL"),        # 视频时长（秒）。ffprobe 一次要 ~0.8s（进程启动占大头），
                                     # 所以**必须存下来**：同一目录第二次看就是 0 成本。
)


def connect(path: Path) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=60.0, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    # dirs 是纯缓存表，今天刚加、结构改过一次（parent → children）。旧结构的表直接
    # 重建，比 ALTER 干净，代价只是下次扫描多走一遍目录（缓存本来就会自愈）。
    cols = {str(r[1]) for r in con.execute("PRAGMA table_info(dirs)")}
    if cols and "children" not in cols:
        con.execute("DROP TABLE dirs")
        con.executescript(SCHEMA)
    # 老库补列（幂等）：已经存在的列会抛 duplicate column，忽略即可
    for table, col, typ in MIGRATIONS:
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        except sqlite3.OperationalError:
            pass
    con.commit()
    return con


# ---------- index_meta ----------

def meta_get(con: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = con.execute("SELECT value FROM index_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(con: sqlite3.Connection, key: str, value: Any) -> None:
    con.execute(
        "INSERT INTO index_meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


# ---------- files ----------

def upsert_file(
    con: sqlite3.Connection,
    source: str,
    path: str,
    kind: str,
    ext: str,
    size: int,
    mtime: float,
    status: str = "pending",
    err: Optional[str] = None,
) -> tuple:
    """登记或更新一个文件，返回 (file_id, action)。

    action: new 首次登记 / changed 内容变了(旧帧作废，重新排队) / same 没动 /
            status 仅状态需要修正（例如视频开关刚打开） / missing 之前不存在现在回来了
    """
    now = time.time()
    row = con.execute(
        "SELECT id, size, mtime, status, kind, n_frames FROM files WHERE path=?", (path,)
    ).fetchone()

    if row is None:
        cur = con.execute(
            "INSERT INTO files(source,path,kind,ext,size,mtime,status,err,added_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (source, path, kind, ext, size, mtime, status, err, now),
        )
        return int(cur.lastrowid), "new"

    if row["size"] != size or abs(row["mtime"] - mtime) > 0.5:
        con.execute("DELETE FROM frames WHERE file_id=?", (row["id"],))
        con.execute(
            "UPDATE files SET source=?, kind=?, ext=?, size=?, mtime=?, status=?, "
            "err=?, n_frames=0, done_at=NULL WHERE id=?",
            (source, kind, ext, size, mtime, status, err, row["id"]),
        )
        return int(row["id"]), "changed"

    if row["status"] == "missing":
        # 文件回来了（回收站还原 / 又拷了回来）：帧与向量都还在（n_frames>0）就原位恢复成
        # done，**不重新编码** —— 重排一次队列会再插一批帧，同一个文件就会被检索出两遍。
        back = "done" if int(row["n_frames"]) > 0 else status
        con.execute(
            "UPDATE files SET status=?, err=?, source=? WHERE id=?",
            (back, None if back == "done" else err, source, row["id"]),
        )
        return int(row["id"]), "missing"

    # 内容没变，但状态需要修正（比如视频开关刚打开）
    if row["status"] != status and row["status"] != "done":
        con.execute(
            "UPDATE files SET status=?, err=?, source=? WHERE id=?", (status, err, source, row["id"])
        )
        return int(row["id"]), "status"

    return int(row["id"]), "same"


def find_moved(
    con: sqlite3.Connection,
    size: int,
    mtime: float,
    name: str,
    kind: Optional[str] = None,
    tol: float = 0.5,
) -> list:
    """找「疑似被移动/改名」的旧记录：同大小、同修改时间，且旧路径已不在磁盘上。

    不要求文件名一致——改名 + 换目录也要能认出来（同一文件重复抽帧纯属浪费）。
    安全性靠两条：① 旧路径必须已从磁盘消失（还在的就是复制出来的副本，副本应当
    正常重新编码）；② kind 必须一致（视频不会被当成图片认领）。
    多个候选时优先取文件名也相同的那个。
    """
    rows = con.execute(
        "SELECT id, path, status, n_frames, kind FROM files"
        " WHERE size=? AND mtime BETWEEN ? AND ?",
        (int(size), float(mtime) - tol, float(mtime) + tol),
    ).fetchall()
    same: list = []
    other: list = []
    for r in rows:
        if kind and str(r["kind"]) != str(kind):
            continue
        p = Path(str(r["path"]))
        try:
            if p.exists():
                continue
        except OSError:
            pass
        (same if p.name.lower() == str(name).lower() else other).append(r)
    return same + other


def move_file(
    con: sqlite3.Connection,
    file_id: int,
    new_path: str,
    source: str,
    size: int,
    mtime: float,
    status: str,
    err: Optional[str],
) -> None:
    """把一条记录改挂到新路径上（帧与向量槽位保持不变，不重新编码）。"""
    con.execute(
        "UPDATE files SET path=?, source=?, size=?, mtime=?, status=?, err=? WHERE id=?",
        (new_path, source, int(size), float(mtime), status, err, file_id),
    )


def delete_file(con: sqlite3.Connection, file_id: int) -> None:
    con.execute("DELETE FROM files WHERE id=?", (file_id,))


def mark_done(con: sqlite3.Connection, file_id: int, n_frames: int) -> None:
    con.execute(
        "UPDATE files SET status='done', err=NULL, n_frames=?, done_at=? WHERE id=?",
        (n_frames, time.time(), file_id),
    )


def mark_error(con: sqlite3.Connection, file_id: int, err: str) -> None:
    con.execute(
        "UPDATE files SET status='error', err=?, done_at=? WHERE id=?",
        (err[:400], time.time(), file_id),
    )


def set_duration(con: sqlite3.Connection, file_id: int, dur) -> None:
    """记下这个文件的时长（秒）。已经有了就不覆盖（时长不会变，省一次写）。

    为什么要存：ffprobe 单次调用 0.8s（进程启动占大头），而「时长相同 = 同一个视频」
    这个判断要拿时长比 —— 不存的话每次点「找出时长相同的」都要现场探一遍，
    用户那边就是「卡死」。
    """
    try:
        d = float(dur)
    except (TypeError, ValueError):
        return
    if not (d > 0):
        return
    con.execute("UPDATE files SET dur=? WHERE id=? AND (dur IS NULL OR dur<=0)", (d, file_id))


def durations_of(con: sqlite3.Connection, paths) -> dict:
    """按路径批量取**已存**的时长：{路径: 秒}；没存过的不出现在结果里。

    ⚠️ 大小写：索引里的路径是小写的（`order.indexed_frames` 的键），files 表里存的是
    原始大小写，所以按 lower(path) 比；返回时两种写法都塞进去，调用方用哪个键都能命中。
    """
    out: dict = {}
    ps = [str(p) for p in (paths or []) if str(p or "").strip()]
    for i in range(0, len(ps), 400):
        chunk = ps[i: i + 400]
        ph = ",".join("?" * len(chunk))
        for r in con.execute(
            f"SELECT path, dur FROM files WHERE dur IS NOT NULL AND lower(path) IN ({ph})",
            [c.lower() for c in chunk],
        ):
            try:
                d = float(r["dur"])
            except (TypeError, ValueError):
                continue
            if d > 0:
                out[str(r["path"])] = d
                out[str(r["path"]).lower()] = d
    return out


def add_frame(con: sqlite3.Connection, file_id: int, ts: Optional[float], phash: Optional[str]) -> int:
    """插入一帧，返回的 id 就是向量槽位号。"""
    cur = con.execute(
        "INSERT INTO frames(file_id, ts, phash) VALUES(?,?,?)", (file_id, ts, phash)
    )
    return int(cur.lastrowid)


def delete_frames(con: sqlite3.Connection, file_id: int) -> None:
    con.execute("DELETE FROM frames WHERE file_id=?", (file_id,))


def frames_high_water(con: sqlite3.Connection) -> int:
    """frames 已用过的最大 id（含已删除的），用来决定向量表要开多大。"""
    row = con.execute(
        "SELECT seq FROM sqlite_sequence WHERE name='frames'"
    ).fetchone()
    return int(row["seq"]) if row else 0


# ---------- dirs（扫描提速用的目录 mtime 缓存） ----------

def dir_get(con: sqlite3.Connection, path: str):
    return con.execute(
        "SELECT path, mtime, files, children FROM dirs WHERE path=?", (path,)
    ).fetchone()


def dir_put(con: sqlite3.Connection, path: str, mtime: float,
            files_json: str, children_json: str) -> None:
    con.execute(
        "INSERT INTO dirs(path,mtime,files,children) VALUES(?,?,?,?) "
        "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime,"
        " files=excluded.files, children=excluded.children",
        (path, float(mtime), files_json, children_json),
    )


def dir_forget(con: sqlite3.Connection, root: Optional[str] = None) -> int:
    """丢掉目录缓存：root 为空＝全清；否则只清 root 及其子树。

    什么时候必须调：任何「绕过扫描直接改 files 表」的操作（清空来源、清理失效、
    清空索引、拖入文件夹更新索引）—— 否则缓存还认为「这目录没变」，会把删掉的行
    当成还在、或漏掉刚登记的新文件。宁可下次慢一次，也不能错。
    """
    if not root:
        cur = con.execute("DELETE FROM dirs")
        return int(cur.rowcount or 0)
    prefix = like_under(root)
    cur = con.execute(
        "DELETE FROM dirs WHERE path=? OR path LIKE ? ESCAPE '!'", (root, prefix)
    )
    return int(cur.rowcount or 0)


def dir_forget_exact(con: sqlite3.Connection, paths) -> int:
    """只丢掉这几个目录自己的缓存行（不含子树）：它们下次会被重新枚举一遍。"""
    n = 0
    for p in (paths or []):
        cur = con.execute("DELETE FROM dirs WHERE path=?", (str(p),))
        n += int(cur.rowcount or 0)
    return n


def dirs_count(con: sqlite3.Connection) -> int:
    return int(con.execute("SELECT COUNT(*) FROM dirs").fetchone()[0])


def like_under(root: str) -> str:
    """SQL LIKE 模式：该目录及其子目录下的所有路径（! 作转义符，防路径里的 _ % 误配）。

    单一实现，ingest 的「单目录/单文件夹范围过滤」也用这一份，免得两处口径漂移。
    """
    s = str(root).rstrip("\\/") + os.sep
    return s.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def next_vec_slot(con: sqlite3.Connection) -> int:
    return frames_high_water(con) + 1


def stats(con: sqlite3.Connection) -> dict:
    def one(sql: str, *args) -> int:
        r = con.execute(sql, args).fetchone()
        return int(r[0]) if r and r[0] is not None else 0

    by_status = {
        r["status"]: int(r["c"])
        for r in con.execute("SELECT status, COUNT(*) c FROM files GROUP BY status")
    }
    by_kind = {
        r["kind"]: int(r["c"])
        for r in con.execute("SELECT kind, COUNT(*) c FROM files GROUP BY kind")
    }
    return {
        "files": one("SELECT COUNT(*) FROM files"),
        "frames": one("SELECT COUNT(*) FROM frames"),
        "images": by_kind.get("image", 0),
        "videos": by_kind.get("video", 0),
        "by_status": by_status,
        "pending": by_status.get("pending", 0),
        "done": by_status.get("done", 0),
        "error": by_status.get("error", 0),
        "skipped": by_status.get("skipped", 0),
        "missing": by_status.get("missing", 0),
    }