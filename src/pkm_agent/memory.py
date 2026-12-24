"""Cross-session long-term memory store backed by SQLite FTS5 + Markdown mirror (`memory/MEMORY.md`).

Design goals:
- Zero third-party dependencies (pure Python stdlib sqlite3 + hashlib + json).
- Source of truth stays human-readable: whenever memories mutate, a clean `MEMORY.md`
  mirror is updated. If `knowledge.db` is deleted, `MemoryStore` transparently restores
  all records from `MEMORY.md`.
- Deduplication by SHA-256 of `(category, normalized_content)` merges tags and keeps the
  highest importance instead of creating duplicates.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
import uuid


VALID_MEMORY_CATEGORIES: tuple[str, ...] = (
    "preference",
    "fact",
    "project",
    "decision",
    "insight",
)

_MEMORY_COMMENT_RE = re.compile(r"<!--\s*mem:(\{(?:(?!-->).)*\})\s*-->\s*$")
_MIRROR_THREAD_LOCKS: dict[str, threading.Lock] = {}
_MIRROR_THREAD_LOCKS_GUARD = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _safe_importance(value: Any, default: int = 3) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return max(1, min(int(value), 5))
    except (TypeError, ValueError):
        return default


def _normalize_tags(tags: list[str] | str | None) -> list[str]:
    if not tags:
        return []
    if isinstance(tags, str):
        raw_items: list[Any] = [tags]
    elif isinstance(tags, (list, tuple, set)):
        raw_items = list(tags)
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        if item is None or isinstance(item, (dict, list, tuple, set)):
            continue
        for part in str(item).split(","):
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                result.append(clean)
    return result


def _get_mirror_thread_lock(resolved_key: str) -> threading.Lock:
    with _MIRROR_THREAD_LOCKS_GUARD:
        lock = _MIRROR_THREAD_LOCKS.get(resolved_key)
        if lock is None:
            lock = threading.Lock()
            _MIRROR_THREAD_LOCKS[resolved_key] = lock
        return lock


@contextmanager
def _mirror_file_lock(mirror_path: Path) -> Iterator[None]:
    """Cross-thread and cross-process exclusive lock guarding MEMORY.md mirror reads/writes."""
    mirror_path.parent.mkdir(parents=True, exist_ok=True)
    resolved = mirror_path.resolve()
    resolved_key = str(resolved)
    thread_lock = _get_mirror_thread_lock(resolved_key)

    lock_dir = Path(tempfile.gettempdir()) / "pkm-agent-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(resolved_key.encode("utf-8")).hexdigest()[:32]
    lock_path = lock_dir / f"mirror-{digest}.lock"

    with thread_lock:
        fh = lock_path.open("a+b")
        locked = False
        try:
            if os.name == "nt":
                try:
                    import msvcrt

                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"0")
                        fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    locked = True
                except OSError:
                    locked = False
            else:
                try:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                    locked = True
                except OSError:
                    locked = False
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()


def _run_sqlite_init_with_retry(fn: Callable[[], None], retries: int = 15) -> None:
    """Retry transient SQLite locked/busy errors during concurrent DB initialization."""
    for attempt in range(retries):
        try:
            fn()
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt + 1 < retries:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise


def _enable_wal_mode(conn: sqlite3.Connection) -> None:
    """Switch SQLite connection to WAL only if not already in WAL mode."""
    row = conn.execute("PRAGMA journal_mode;").fetchone()
    if row is not None and str(row[0]).lower() == "wal":
        return
    conn.execute("PRAGMA journal_mode=WAL;")


class MemoryStore:
    """Persistent cross-session memory backed by SQLite FTS5 and a lossless Markdown mirror."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        mirror_path: Path | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self.mirror_path: Path | None = Path(mirror_path).resolve() if mirror_path is not None else None
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        try:
            if self.db_path != ":memory:":
                db_lock = _get_mirror_thread_lock(f"db:{Path(self.db_path).resolve()}")
                with db_lock:
                    self.conn.execute("PRAGMA busy_timeout=5000;")
                    _run_sqlite_init_with_retry(lambda: _enable_wal_mode(self.conn))
                    _run_sqlite_init_with_retry(self._init_schema)
                    self._sync_mirror_metadata()
            else:
                self._init_schema()
                self._sync_mirror_metadata()
        except Exception:
            self.close()
            raise

    def _sync_mirror_metadata(self) -> None:
        if self.mirror_path is None:
            return
        cur_mirror = str(self.mirror_path)
        meta_row = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'memory_mirror_path'"
        ).fetchone()
        stored_mirror = str(meta_row["value"]) if meta_row is not None else ""
        if self._count_rows() == 0 and self.mirror_path.is_file():
            self.sync_from_markdown()
        elif stored_mirror and stored_mirror != cur_mirror and self.mirror_path.is_file():
            self.sync_from_markdown()
        if stored_mirror != cur_mirror:
            def _upsert_meta() -> None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('memory_mirror_path', ?)",
                    (cur_mirror,),
                )
                self.conn.commit()

            _run_sqlite_init_with_retry(_upsert_meta)

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                content TEXT NOT NULL,
                tags TEXT NOT NULL,
                source TEXT NOT NULL,
                content_hash TEXT NOT NULL UNIQUE,
                importance INTEGER NOT NULL DEFAULT 3,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                id UNINDEXED,
                category,
                tags,
                content,
                tokenize = 'unicode61'
            )
            """
        )
        self.conn.commit()

    def _count_rows(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM memories").fetchone()
        return int(row["cnt"]) if row else 0

    @staticmethod
    def _compute_hash(category: str, content: str) -> str:
        norm = f"{category}:{content.strip()}"
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        tags = _normalize_tags(str(row["tags"] or ""))
        return {
            "id": str(row["id"]),
            "category": str(row["category"]),
            "content": str(row["content"]),
            "tags": tags,
            "source": str(row["source"]),
            "content_hash": str(row["content_hash"]),
            "importance": int(row["importance"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def _upsert_fts(self, cur: sqlite3.Cursor, mem_id: str, category: str, tags_str: str, content: str) -> None:
        cur.execute("DELETE FROM memories_fts WHERE id = ?", (mem_id,))
        cur.execute(
            "INSERT INTO memories_fts VALUES (?, ?, ?, ?)",
            (mem_id, category, tags_str, content),
        )

    def remember(
        self,
        content: str,
        category: str = "fact",
        tags: list[str] | str | None = None,
        source: str = "",
        importance: int = 3,
    ) -> dict[str, Any]:
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("Memory content cannot be empty.")

        norm_cat = str(category or "fact").strip().lower()
        if norm_cat not in VALID_MEMORY_CATEGORIES:
            norm_cat = "fact"
        if isinstance(importance, bool):
            raise ValueError("importance must be an integer")
        clamped_imp = _safe_importance(importance, default=3)
        new_tags = _normalize_tags(tags)
        clean_source = str(source or "").strip()
        content_hash = self._compute_hash(norm_cat, clean_content)
        now_iso = _utc_now_iso()

        cur = self.conn.cursor()
        existing = cur.execute(
            "SELECT * FROM memories WHERE content_hash = ?",
            (content_hash,),
        ).fetchone()

        if existing is not None:
            merged_tags = _normalize_tags(_normalize_tags(existing["tags"]) + new_tags)
            tags_str = ", ".join(merged_tags)
            merged_imp = max(int(existing["importance"]), clamped_imp)
            merged_src = str(existing["source"] or clean_source)
            cur.execute(
                """
                UPDATE memories
                SET tags = ?, source = ?, importance = ?, updated_at = ?
                WHERE id = ?
                """,
                (tags_str, merged_src, merged_imp, now_iso, existing["id"]),
            )
            self._upsert_fts(cur, str(existing["id"]), norm_cat, tags_str, clean_content)
            self.conn.commit()
            self._write_markdown_mirror()
            updated_row = cur.execute("SELECT * FROM memories WHERE id = ?", (existing["id"],)).fetchone()
            assert updated_row is not None
            return {"status": "updated_existing", "memory": self._row_to_dict(updated_row)}

        mem_id = f"mem_{uuid.uuid4().hex[:8]}"
        tags_str = ", ".join(new_tags)
        cur.execute(
            """
            INSERT INTO memories (id, category, content, tags, source, content_hash, importance, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (mem_id, norm_cat, clean_content, tags_str, clean_source, content_hash, clamped_imp, now_iso, now_iso),
        )
        self._upsert_fts(cur, mem_id, norm_cat, tags_str, clean_content)
        self.conn.commit()
        self._write_markdown_mirror()
        inserted = cur.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        assert inserted is not None
        return {"status": "remembered", "memory": self._row_to_dict(inserted)}

    def recall(
        self,
        query: str = "",
        category: str = "",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        norm_cat = str(category or "").strip().lower()
        lim = max(1, min(int(limit), 100))
        tokens = [t.strip() for t in re.split(r"\s+", str(query or "").strip()) if t.strip()]

        if not tokens:
            clauses = ["1=1"]
            params: list[Any] = []
            if norm_cat:
                clauses.append("category = ?")
                params.append(norm_cat)
            params.append(lim)
            rows = self.conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(clauses)} "
                "ORDER BY importance DESC, updated_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

        hits: dict[str, dict[str, Any]] = {}
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in tokens)
        try:
            sql = """
                SELECT m.*
                FROM memories_fts
                JOIN memories m ON m.id = memories_fts.id
                WHERE memories_fts MATCH ?
            """
            params = [fts_query]
            if norm_cat:
                sql += " AND m.category = ?"
                params.append(norm_cat)
            sql += " ORDER BY bm25(memories_fts), m.importance DESC LIMIT ?"
            params.append(lim)
            for row in self.conn.execute(sql, params).fetchall():
                hits[str(row["id"])] = self._row_to_dict(row)
        except sqlite3.OperationalError:
            pass

        if len(hits) < lim:
            like_clauses: list[str] = []
            params = []
            for tok in tokens:
                like_val = f"%{_escape_like(tok)}%"
                like_clauses.append(
                    "(content LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\')"
                )
                params.extend([like_val, like_val, like_val])
            sql = f"SELECT * FROM memories WHERE ({' OR '.join(like_clauses)})"
            if norm_cat:
                sql += " AND category = ?"
                params.append(norm_cat)
            sql += " ORDER BY importance DESC, updated_at DESC LIMIT ?"
            params.append(lim)
            for row in self.conn.execute(sql, params).fetchall():
                hits.setdefault(str(row["id"]), self._row_to_dict(row))

        return list(hits.values())[:lim]

    def forget(self, memory_id: str) -> bool:
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        cur = self.conn.cursor()
        cur.execute("DELETE FROM memories WHERE id = ?", (mid,))
        deleted = cur.rowcount > 0
        if deleted:
            cur.execute("DELETE FROM memories_fts WHERE id = ?", (mid,))
            self.conn.commit()
            if self.mirror_path is not None and self.mirror_path.is_file():
                self._write_markdown_mirror()
        return deleted

    def stats(self) -> dict[str, Any]:
        total = self._count_rows()
        by_cat: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM memories GROUP BY category ORDER BY cnt DESC, category ASC"
        ).fetchall():
            by_cat[str(row["category"])] = int(row["cnt"])
        return {
            "total_memories": total,
            "by_category": by_cat,
            "mirror_path": str(self.mirror_path) if self.mirror_path is not None else "",
        }

    def build_prompt_summary(self, limit: int = 12, max_chars: int = 1600) -> str:
        items = self.recall(limit=limit)
        if not items:
            return ""
        header = "\n已积累的长期记忆（跨会话有效，如需更多请调用 recall_memory）："
        lines = [header]
        used = len(header)
        for item in items:
            display = item["content"].replace("\n", " / ")
            tags_suffix = f" [tags: {', '.join(item['tags'])}]" if item["tags"] else ""
            line = f"- [{item['category']}] {display}{tags_suffix}"
            if used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines) if len(lines) > 1 else ""

    def _write_markdown_mirror(self) -> None:
        if self.mirror_path is None:
            return
        with _mirror_file_lock(self.mirror_path):
            self._write_markdown_mirror_locked()

    def _write_markdown_mirror_locked(self) -> None:
        assert self.mirror_path is not None
        rows = self.conn.execute(
            "SELECT * FROM memories ORDER BY category ASC, importance DESC, updated_at DESC, id ASC"
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            item = self._row_to_dict(row)
            grouped.setdefault(item["category"], []).append(item)

        lines: list[str] = [
            "---",
            'title: "长期记忆索引"',
            "domain: memory",
            "status: evergreen",
            f'updated: "{_utc_now_iso()}"',
            "---",
            "",
            "# 长期记忆（MEMORY.md）",
            "",
            "> 本文件由 `pkm-agent` 自动同步生成，可纳入 Git 版本管理；若 `knowledge.db` 删除，启动时会从此文件无损恢复。",
            "",
        ]
        for cat in VALID_MEMORY_CATEGORIES:
            cat_items = grouped.get(cat) or []
            if not cat_items:
                continue
            lines.append(f"## {cat}")
            lines.append("")
            for it in cat_items:
                display = re.sub(r"\r\n|\r|\n", " / ", it["content"]).replace("<!--", "< !--").replace("-->", "-- >")
                meta_payload: dict[str, Any] = {
                    "id": it["id"],
                    "category": it["category"],
                    "tags": it["tags"],
                    "source": it["source"],
                    "importance": it["importance"],
                    "created_at": it["created_at"],
                    "updated_at": it["updated_at"],
                }
                if any(tok in it["content"] for tok in ("\n", "\r", " / ", "<!--", "-->")):
                    meta_payload["content"] = it["content"]
                comment = (
                    json.dumps(meta_payload, ensure_ascii=False, separators=(",", ":"))
                    .replace("<!--", "\\u003c!--")
                    .replace("-->", "--\\u003e")
                )
                lines.append(f"- {display} <!-- mem:{comment} -->")
            lines.append("")

        self.mirror_path.parent.mkdir(parents=True, exist_ok=True)
        rendered = "\n".join(lines).rstrip() + "\n"
        tmp_file = self.mirror_path.parent / f".{self.mirror_path.name}.{uuid.uuid4().hex}.tmp"
        try:
            tmp_file.write_text(rendered, encoding="utf-8")
            os.replace(tmp_file, self.mirror_path)
        except Exception:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def sync_from_markdown(self) -> int:
        if self.mirror_path is None or not self.mirror_path.is_file():
            return 0
        with _mirror_file_lock(self.mirror_path):
            if not self.mirror_path.is_file():
                return 0
            raw_text = self.mirror_path.read_text(encoding="utf-8", errors="replace")
        cur_cat = "fact"
        loaded = 0
        now_iso = _utc_now_iso()
        cur = self.conn.cursor()

        for raw_line in raw_text.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("## "):
                cand = stripped[3:].strip().lower()
                if cand in VALID_MEMORY_CATEGORIES:
                    cur_cat = cand
                continue
            if not stripped.startswith("- "):
                continue
            body_part = stripped[2:].strip()
            meta: dict[str, Any] = {}
            m = _MEMORY_COMMENT_RE.search(body_part)
            if m:
                try:
                    decoded = json.loads(m.group(1))
                    if isinstance(decoded, dict):
                        meta = decoded
                except json.JSONDecodeError:
                    meta = {}
                body_part = body_part[: m.start()].strip()

            content = str(meta.get("content") if "content" in meta else body_part).strip()
            if not content:
                continue
            category = str(meta.get("category") or cur_cat).strip().lower()
            if category not in VALID_MEMORY_CATEGORIES:
                category = "fact"
            tags = _normalize_tags(meta.get("tags"))
            tags_str = ", ".join(tags)
            source = str(meta.get("source") or "").strip()
            importance = _safe_importance(meta.get("importance"), default=3)
            content_hash = self._compute_hash(category, content)
            mem_id = str(meta.get("id") or f"mem_{uuid.uuid4().hex[:8]}")
            created_at = str(meta.get("created_at") or now_iso)
            updated_at = str(meta.get("updated_at") or created_at)

            prev_row = cur.execute(
                "SELECT id FROM memories WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
            if prev_row is not None and str(prev_row["id"]) != mem_id:
                cur.execute("DELETE FROM memories_fts WHERE id = ?", (str(prev_row["id"]),))

            cur.execute(
                """
                INSERT OR REPLACE INTO memories
                (id, category, content, tags, source, content_hash, importance, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (mem_id, category, content, tags_str, source, content_hash, importance, created_at, updated_at),
            )
            self._upsert_fts(cur, mem_id, category, tags_str, content)
            loaded += 1

        self.conn.commit()
        return loaded


def read_memory_stats(
    db_path: Path | str,
    mirror_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only summary of persisted memories without opening a write connection."""
    stats: dict[str, Any] = {
        "total_memories": 0,
        "by_category": {},
        "mirror_path": str(mirror_path) if mirror_path is not None else "",
    }
    db_file = Path(db_path)
    if not db_file.is_file():
        return stats

    conn: sqlite3.Connection | None = None
    try:
        ro_uri = f"{db_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        has_mem = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if has_mem:
            mt_row = conn.execute("SELECT COUNT(*) AS cnt FROM memories").fetchone()
            stats["total_memories"] = int(mt_row["cnt"]) if mt_row else 0
            by_cat: dict[str, int] = {}
            for row in conn.execute(
                "SELECT category, COUNT(*) AS cnt FROM memories "
                "GROUP BY category ORDER BY cnt DESC, category ASC"
            ).fetchall():
                by_cat[str(row["category"])] = int(row["cnt"])
            stats["by_category"] = by_cat
    except sqlite3.Error as exc:
        stats["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return stats
