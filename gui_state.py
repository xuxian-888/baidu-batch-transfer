"""GUI 使用的 SQLite 状态库。"""
from __future__ import annotations

import sqlite3
from datetime import datetime

TERMINAL = {
    "转存成功", "链接失效", "密码错误", "空分享",
    "已跳过", "提取码不完整",
    "仅目录", "文件不全", "目录不存在",
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect(path: str = "gui_state.db") -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            key TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            pwd TEXT DEFAULT '',
            name TEXT DEFAULT '',
            target TEXT DEFAULT '',
            source_rows TEXT DEFAULT '',
            status TEXT DEFAULT '已导入',
            detail TEXT DEFAULT '',
            dest TEXT DEFAULT '',
            files_ok INTEGER DEFAULT 0,
            files_exists INTEGER DEFAULT 0,
            files_failed INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT ''
        )
        """
    )
    conn.commit()
    return conn


def upsert_items(conn: sqlite3.Connection, items: list[dict]) -> int:
    sql = """
        INSERT INTO items (key, url, pwd, name, target, source_rows, status, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, '已导入', ?)
        ON CONFLICT(key) DO UPDATE SET
            url=excluded.url,
            pwd=CASE WHEN excluded.pwd != '' THEN excluded.pwd ELSE items.pwd END,
            name=CASE WHEN excluded.name != '' THEN excluded.name ELSE items.name END,
            target=CASE WHEN excluded.target != '' THEN excluded.target ELSE items.target END,
            source_rows=excluded.source_rows,
            updated_at=excluded.updated_at
    """
    rows = []
    ts = now_iso()
    for item in items:
        rows.append((
            item["key"], item["url"], item.get("pwd", ""), item.get("name", ""),
            item.get("target", ""), item.get("source_rows", ""), ts,
        ))
    conn.executemany(sql, rows)
    conn.commit()
    return len(rows)


def load_items(conn: sqlite3.Connection) -> list[dict]:
    cur = conn.execute("SELECT * FROM items ORDER BY rowid")
    return [dict(r) for r in cur.fetchall()]


def get_item(conn: sqlite3.Connection, key: str) -> dict | None:
    cur = conn.execute("SELECT * FROM items WHERE key=?", (key,))
    row = cur.fetchone()
    return dict(row) if row else None


ALLOWED_UPDATE_COLUMNS = frozenset({
    "url", "pwd", "name", "target", "source_rows", "status", "detail",
    "dest", "files_ok", "files_exists", "files_failed", "updated_at",
})


def update_item(conn: sqlite3.Connection, key: str, touch: bool = True, **fields) -> None:
    if touch:
        fields["updated_at"] = now_iso()
    if not fields:
        return
    unknown = set(fields) - ALLOWED_UPDATE_COLUMNS
    if unknown:
        raise ValueError(f"非法字段名: {sorted(unknown)}")
    cols = ", ".join(f"{k}=?" for k in fields)
    values = list(fields.values()) + [key]
    conn.execute(f"UPDATE items SET {cols} WHERE key=?", values)
    conn.commit()


def clear_items(conn: sqlite3.Connection) -> int:
    cur = conn.execute("DELETE FROM items")
    conn.commit()
    return cur.rowcount


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    result: dict[str, int] = {}
    for row in conn.execute("SELECT status, COUNT(*) c FROM items GROUP BY status"):
        result[row["status"]] = row["c"]
    return result


def reset_items(conn: sqlite3.Connection, statuses: tuple[str, ...]) -> int:
    placeholders = ",".join("?" for _ in statuses)
    cur = conn.execute(
        f"UPDATE items SET status='已导入', detail='', files_ok=0, files_exists=0, "
        f"files_failed=0, updated_at=? WHERE status IN ({placeholders})",
        [now_iso(), *statuses],
    )
    conn.commit()
    return cur.rowcount
