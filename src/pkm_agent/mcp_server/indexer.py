"""Source-agnostic multi-format indexer (SQLite FTS5 + CJK substring hybrid).

Supports:
- Any local folder (`vault_root`, plain folder or WizNote Git mirror)
- An explicit list of files (`source_files`, from anywhere on disk)
- Combined folder + file list, or workspace-only mode (for pure Feishu mode)
- Multi-format parsing (.md, .markdown, .txt, .pdf, .docx, .pptx) via parser.py
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any

from pkm_agent.mcp_server.parser import (
    SUPPORTED_EXTENSIONS,
    parse_document,
    parse_frontmatter,
)
from pkm_agent.memory import (
    _enable_wal_mode,
    _get_mirror_thread_lock,
    _run_sqlite_init_with_retry,
)


__all__ = ["NoteRecord", "VaultIndexer", "parse_frontmatter"]

_SCHEMA_VERSION = "3"


def _db_total_size_bytes(db_path: str) -> int:
    if not db_path or db_path == ":memory:":
        return 0
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(slots=True)
class NoteRecord:
    rel_path: str
    title: str
    domain: str
    tags: list[str]
    status: str
    summary: str
    updated: str
    fmt: str
    body: str


class VaultIndexer:
    """In-memory or file-backed SQLite FTS5 + substring hybrid index for multi-source documents."""

    def __init__(
        self,
        vault_root: Path | None = None,
        db_path: str | Path = ":memory:",
        source_files: list[Path] | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self.vault_root: Path | None = vault_root.resolve() if vault_root is not None else None
        self.source_files: list[Path] = [Path(p).resolve() for p in (source_files or [])]
        if workspace_root is not None:
            self.workspace_root = workspace_root.resolve()
        elif self.vault_root is not None:
            self.workspace_root = self.vault_root
        else:
            self.workspace_root = Path(".agent_state/workspace").resolve()

        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self._ephemeral_memory_store: Any = None
        self._file_snapshot: dict[str, tuple[int, int, str]] = {}
        self._virtual_files: dict[str, Path] = {}
        try:
            if self.db_path != ":memory:":
                db_lock = _get_mirror_thread_lock(f"db:{Path(self.db_path).resolve()}")
                with db_lock:
                    self.conn.execute("PRAGMA busy_timeout=5000;")
                    _run_sqlite_init_with_retry(lambda: _enable_wal_mode(self.conn))
                    _run_sqlite_init_with_retry(self._init_schema)
            else:
                self._init_schema()
            self._load_snapshot_from_db()
            self.ensure_fresh()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._ephemeral_memory_store is not None:
            try:
                self._ephemeral_memory_store.close()
            except Exception:
                pass
            self._ephemeral_memory_store = None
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
        ver_row = cur.execute(
            "SELECT value FROM schema_meta WHERE key = 'indexer_schema_version'"
        ).fetchone()
        recreated = ver_row is None or str(ver_row["value"]) != _SCHEMA_VERSION
        if recreated:
            cur.execute("DROP TABLE IF EXISTS notes_meta")
            cur.execute("DROP TABLE IF EXISTS notes_fts")
            cur.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('indexer_schema_version', ?)",
                (_SCHEMA_VERSION,),
            )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS notes_meta (
                rel_path TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                domain TEXT NOT NULL,
                tags TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                updated TEXT NOT NULL,
                format TEXT NOT NULL,
                body TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                file_size INTEGER NOT NULL DEFAULT 0,
                content_hash TEXT NOT NULL DEFAULT '',
                body_hash TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL DEFAULT 'vault',
                indexed_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_notes_content_hash ON notes_meta(content_hash)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_notes_body_hash ON notes_meta(body_hash)"
        )
        cur.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
                rel_path UNINDEXED,
                title,
                tags,
                summary,
                body,
                tokenize = 'unicode61'
            )
            """
        )

        cur_vault_key = str(self.vault_root) if self.vault_root is not None else ""
        vault_row = cur.execute(
            "SELECT value FROM schema_meta WHERE key = 'indexer_vault_root'"
        ).fetchone()
        if vault_row is None:
            cur.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('indexer_vault_root', ?)",
                (cur_vault_key,),
            )
        elif str(vault_row["value"]) != cur_vault_key:
            cur.execute("DELETE FROM notes_meta")
            cur.execute("DELETE FROM notes_fts")
            cur.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('indexer_vault_root', ?)",
                (cur_vault_key,),
            )
        self.conn.commit()

    def _load_snapshot_from_db(self) -> None:
        rows = self.conn.execute(
            "SELECT rel_path, mtime_ns, file_size, content_hash FROM notes_meta"
        ).fetchall()
        self._file_snapshot = {
            str(r["rel_path"]): (int(r["mtime_ns"]), int(r["file_size"]), str(r["content_hash"]))
            for r in rows
        }

    @staticmethod
    def _classify_source_type(rel_posix: str, default_type: str = "vault") -> str:
        if rel_posix.startswith("knowledge/"):
            return "knowledge"
        if rel_posix.startswith("drafts/"):
            return "drafts"
        if rel_posix.startswith("uploads/"):
            return "uploads"
        if rel_posix.startswith("files/"):
            return "files"
        return default_type

    def _collect_entries(self) -> list[tuple[str, Path, str, str]]:
        """Collect (rel_path, abs_path, default_domain, source_type) across all configured sources."""
        entries: list[tuple[str, Path, str, str]] = []
        seen_abs: set[Path] = set()
        virtual_map: dict[str, Path] = {}

        if self.vault_root is not None and self.vault_root.is_dir():
            for file_path in sorted(self.vault_root.rglob("*")):
                if not file_path.is_file():
                    continue
                if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                rel = file_path.relative_to(self.vault_root)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                rel_posix = rel.as_posix()
                if rel_posix == "memory/MEMORY.md":
                    continue
                resolved = file_path.resolve()
                domain = file_path.parent.relative_to(self.vault_root).as_posix()
                src_type = self._classify_source_type(rel_posix, "vault")
                entries.append((rel_posix, resolved, domain, src_type))
                seen_abs.add(resolved)
                virtual_map[rel_posix] = resolved

        # Also index workspace knowledge/, drafts/, and uploads/ when running without vault_root
        if self.vault_root is None:
            for sub_name in ("knowledge", "drafts", "uploads"):
                sub_dir = self.workspace_root / sub_name
                if sub_dir.is_dir():
                    for file_path in sorted(sub_dir.rglob("*")):
                        if not file_path.is_file() or file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                            continue
                        rel = file_path.relative_to(self.workspace_root)
                        if any(part.startswith(".") for part in rel.parts):
                            continue
                        resolved = file_path.resolve()
                        if resolved in seen_abs:
                            continue
                        rel_posix = rel.as_posix()
                        domain = (
                            file_path.parent.relative_to(sub_dir).as_posix()
                            if sub_name == "knowledge" and file_path.parent != sub_dir
                            else sub_name
                        )
                        entries.append((rel_posix, resolved, domain, sub_name))
                        seen_abs.add(resolved)
                        virtual_map[rel_posix] = resolved

        # Explicit file list (can be anywhere on disk)
        used_names: dict[str, int] = {}
        for src in self.source_files:
            if not src.is_file() or src.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            resolved = src.resolve()
            if resolved in seen_abs:
                continue
            base = resolved.name
            count = used_names.get(base, 0) + 1
            used_names[base] = count
            rel_posix = f"files/{base}" if count == 1 else f"files/{count}_{base}"
            entries.append((rel_posix, resolved, "files", "files"))
            seen_abs.add(resolved)
            virtual_map[rel_posix] = resolved

        self._virtual_files = virtual_map
        return entries

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _index_entry(
        self,
        cur: sqlite3.Cursor,
        rel_path: str,
        abs_path: Path,
        default_domain: str,
        source_type: str = "vault",
        stat_result: Any = None,
        content_hash: str | None = None,
    ) -> tuple[int, int, str] | None:
        try:
            st = stat_result if stat_result is not None else abs_path.stat()
            mtime_ns = int(st.st_mtime_ns)
            file_size = int(st.st_size)
            digest = content_hash if content_hash is not None else _sha256_file(abs_path)
        except OSError:
            return None

        try:
            parsed = parse_document(abs_path)
        except Exception as exc:
            parsed_title = abs_path.stem
            parsed_body = f"[解析失败: {type(exc).__name__}: {exc}]"
            parsed_meta: dict[str, Any] = {}
            parsed_fmt = abs_path.suffix.lower().lstrip(".")
        else:
            parsed_title = parsed.title
            parsed_body = parsed.body
            parsed_meta = parsed.meta
            parsed_fmt = parsed.fmt

        tags = parsed_meta.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        tags_str = ", ".join(str(t) for t in tags)
        domain = str(parsed_meta.get("domain", default_domain))
        status = str(parsed_meta.get("status", "raw"))
        first_non_empty = next((ln.strip() for ln in parsed_body.splitlines() if ln.strip()), "")
        summary = str(parsed_meta.get("summary", first_non_empty[:120]))
        updated = str(parsed_meta.get("updated", ""))
        indexed_at = _utc_now_iso()
        body_hash = str(parsed_meta.get("content_hash") or "").strip()
        if not body_hash:
            norm_body = parsed_body.strip()
            body_hash = hashlib.sha256(norm_body.encode("utf-8")).hexdigest() if norm_body else digest

        cur.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel_path,))
        cur.execute(
            """
            INSERT OR REPLACE INTO notes_meta (
                rel_path, title, domain, tags, status, summary, updated, format, body,
                mtime_ns, file_size, content_hash, body_hash, source_type, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rel_path,
                parsed_title,
                domain,
                tags_str,
                status,
                summary,
                updated,
                parsed_fmt,
                parsed_body,
                mtime_ns,
                file_size,
                digest,
                body_hash,
                source_type,
                indexed_at,
            ),
        )
        cur.execute(
            "INSERT INTO notes_fts VALUES (?, ?, ?, ?, ?)",
            (rel_path, parsed_title, tags_str, summary, parsed_body),
        )
        return (mtime_ns, file_size, digest)

    def ensure_fresh(self) -> bool:
        """Incrementally update index for added, modified, or removed source files."""
        entries = self._collect_entries()
        current_by_rel: dict[str, tuple[Path, str, str, Any]] = {}
        for rel_path, abs_path, default_domain, source_type in entries:
            try:
                current_by_rel[rel_path] = (abs_path, default_domain, source_type, abs_path.stat())
            except OSError:
                continue

        removed = set(self._file_snapshot.keys()) - set(current_by_rel.keys())
        meta_touched: list[tuple[str, int, int, str]] = []
        changed: list[tuple[str, Path, str, str, Any, str | None]] = []

        for rel_path, (abs_path, default_domain, source_type, st) in current_by_rel.items():
            prev = self._file_snapshot.get(rel_path)
            mtime_ns = int(st.st_mtime_ns)
            file_size = int(st.st_size)
            if prev is not None and prev[0] == mtime_ns and prev[1] == file_size:
                continue
            if prev is not None and prev[2]:
                try:
                    new_hash = _sha256_file(abs_path)
                except OSError:
                    continue
                if new_hash == prev[2]:
                    meta_touched.append((rel_path, mtime_ns, file_size, new_hash))
                    continue
                changed.append((rel_path, abs_path, default_domain, source_type, st, new_hash))
            else:
                changed.append((rel_path, abs_path, default_domain, source_type, st, None))

        if not removed and not meta_touched and not changed:
            return False

        cur = self.conn.cursor()
        for rel_path in removed:
            cur.execute("DELETE FROM notes_meta WHERE rel_path = ?", (rel_path,))
            cur.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel_path,))
            self._file_snapshot.pop(rel_path, None)

        now_iso = _utc_now_iso()
        for rel_path, mtime_ns, file_size, digest in meta_touched:
            cur.execute(
                "UPDATE notes_meta SET mtime_ns = ?, file_size = ?, indexed_at = ? WHERE rel_path = ?",
                (mtime_ns, file_size, now_iso, rel_path),
            )
            self._file_snapshot[rel_path] = (mtime_ns, file_size, digest)

        for rel_path, abs_path, default_domain, source_type, st, digest in changed:
            snap = self._index_entry(
                cur,
                rel_path,
                abs_path,
                default_domain,
                source_type=source_type,
                stat_result=st,
                content_hash=digest,
            )
            if snap is not None:
                self._file_snapshot[rel_path] = snap

        self.conn.commit()
        return True

    def rebuild(self) -> int:
        """Scan all configured sources and refresh SQLite tables."""
        cur = self.conn.cursor()
        cur.execute("DELETE FROM notes_meta")
        cur.execute("DELETE FROM notes_fts")

        entries = self._collect_entries()
        new_snapshot: dict[str, tuple[int, int, str]] = {}
        count = 0

        for rel_path, abs_path, default_domain, source_type in entries:
            snap = self._index_entry(cur, rel_path, abs_path, default_domain, source_type=source_type)
            if snap is not None:
                new_snapshot[rel_path] = snap
                count += 1

        self.conn.commit()
        self._file_snapshot = new_snapshot
        return count

    def find_by_hash(self, content_hash: str) -> list[dict[str, str]]:
        digest = str(content_hash or "").strip()
        if not digest:
            return []
        self.ensure_fresh()
        rows = self.conn.execute(
            "SELECT rel_path, title, domain, status, format, source_type, content_hash, body_hash "
            "FROM notes_meta WHERE content_hash = ? OR body_hash = ? ORDER BY rel_path ASC",
            (digest, digest),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_stats(self) -> dict[str, Any]:
        self.ensure_fresh()
        total_row = self.conn.execute("SELECT COUNT(*) AS cnt FROM notes_meta").fetchone()
        total_docs = int(total_row["cnt"]) if total_row else 0

        def _group(col: str) -> dict[str, int]:
            rows = self.conn.execute(
                f"SELECT {col} AS k, COUNT(*) AS cnt FROM notes_meta GROUP BY {col} ORDER BY cnt DESC, k ASC"
            ).fetchall()
            return {str(r["k"]): int(r["cnt"]) for r in rows}

        dup_row = self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM ("
            "  SELECT content_hash FROM notes_meta WHERE content_hash != '' "
            "  GROUP BY content_hash HAVING COUNT(*) > 1"
            ")"
        ).fetchone()
        db_size = _db_total_size_bytes(self.db_path)

        return {
            "total_documents": total_docs,
            "by_format": _group("format"),
            "by_domain": _group("domain"),
            "by_status": _group("status"),
            "by_source": _group("source_type"),
            "duplicate_groups": int(dup_row["cnt"]) if dup_row else 0,
            "db_path": self.db_path,
            "db_size_bytes": db_size,
        }

    def list_notes(
        self,
        dir_prefix: str = "",
        status: str = "",
        domain: str = "",
        limit: int = 50,
    ) -> list[dict[str, str]]:
        self.ensure_fresh()
        clauses = ["1=1"]
        params: list[Any] = []
        if dir_prefix:
            clauses.append("rel_path LIKE ? ESCAPE '\\'")
            params.append(f"{self._escape_like(dir_prefix.lstrip('/'))}%")
        if status:
            clauses.append("status = ?")
            params.append(status)
        if domain:
            clauses.append("domain = ?")
            params.append(domain)
        params.append(limit)

        sql = (
            "SELECT rel_path, title, domain, tags, status, summary, updated, format "
            f"FROM notes_meta WHERE {' AND '.join(clauses)} "
            "ORDER BY updated DESC, rel_path ASC LIMIT ?"
        )
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def search_notes(
        self,
        query: str,
        domain: str = "",
        top_k: int = 8,
    ) -> list[dict[str, str]]:
        """Hybrid search: FTS5 BM25 first, then CJK-friendly substring fallback."""
        self.ensure_fresh()
        tokens = [t.strip() for t in re.split(r"\s+", query.strip()) if t.strip()]
        if not tokens:
            return self.list_notes(domain=domain, limit=top_k)

        hits: dict[str, dict[str, str]] = {}

        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in tokens)
        try:
            sql = """
                SELECT m.rel_path, m.title, m.domain, m.tags, m.status, m.summary, m.format,
                       snippet(notes_fts, 4, '[', ']', '...', 24) AS snippet
                FROM notes_fts
                JOIN notes_meta m ON m.rel_path = notes_fts.rel_path
                WHERE notes_fts MATCH ?
            """
            params: list[Any] = [fts_query]
            if domain:
                sql += " AND m.domain = ?"
                params.append(domain)
            sql += " ORDER BY bm25(notes_fts) LIMIT ?"
            params.append(top_k)
            for row in self.conn.execute(sql, params).fetchall():
                hits[row["rel_path"]] = dict(row)
        except sqlite3.OperationalError:
            pass

        if len(hits) < top_k:
            like_clauses = []
            params = []
            for tok in tokens:
                like_val = f"%{self._escape_like(tok)}%"
                like_clauses.append(
                    "(title LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' "
                    "OR summary LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')"
                )
                params.extend([like_val, like_val, like_val, like_val])
            sql = (
                "SELECT rel_path, title, domain, tags, status, summary, format, substr(body, 1, 220) AS snippet "
                f"FROM notes_meta WHERE ({' OR '.join(like_clauses)})"
            )
            if domain:
                sql += " AND domain = ?"
                params.append(domain)
            sql += " ORDER BY updated DESC LIMIT ?"
            params.append(top_k)
            for row in self.conn.execute(sql, params).fetchall():
                hits.setdefault(row["rel_path"], dict(row))

        return list(hits.values())[:top_k]

    def _resolve_readable_path(self, rel_path: str) -> Path:
        self.ensure_fresh()
        clean = rel_path.lstrip("/")
        if clean in self._virtual_files:
            return self._virtual_files[clean]

        # Check vault_root with strict path traversal and dotfile protection
        if self.vault_root is not None:
            candidate = (self.vault_root / rel_path).resolve()
            if not candidate.is_relative_to(self.vault_root):
                raise PermissionError(f"Access denied outside vault root: {rel_path}")
            if any(part.startswith(".") for part in candidate.relative_to(self.vault_root).parts):
                raise PermissionError(f"Access denied to hidden path: {rel_path}")
            if candidate.is_file():
                return candidate

        # Check workspace_root (e.g. drafts/ or exports/) with dotfile protection
        ws_candidate = (self.workspace_root / rel_path).resolve()
        if not ws_candidate.is_relative_to(self.workspace_root):
            raise PermissionError(f"Access denied outside workspace root: {rel_path}")
        if any(part.startswith(".") for part in ws_candidate.relative_to(self.workspace_root).parts):
            raise PermissionError(f"Access denied to hidden path: {rel_path}")
        if ws_candidate.is_file():
            return ws_candidate

        raise FileNotFoundError(f"Note not found: {rel_path}")

    def read_note(self, rel_path: str) -> str:
        """Read document content (raw for .md/.txt, parsed Markdown for .pdf/.docx/.pptx)."""
        target = self._resolve_readable_path(rel_path)
        suffix = target.suffix.lower()
        if suffix in {".md", ".markdown", ".txt"}:
            return target.read_text(encoding="utf-8", errors="replace")

        parsed = parse_document(target)
        header = f"# {parsed.title}\n\n> Source: `{rel_path}` | Format: `{parsed.fmt}` | Backend: `{parsed.backend}`\n"
        if parsed.warnings:
            header += "\n> Warnings: " + "; ".join(parsed.warnings) + "\n"
        return f"{header}\n{parsed.body}".strip()


def read_knowledge_stats(db_path: Path | str) -> dict[str, Any]:
    """Read-only summary of indexed documents in knowledge.db without schema leakage."""
    db_file = Path(db_path)
    doc_stats: dict[str, Any] = {
        "total_documents": 0,
        "by_format": {},
        "by_domain": {},
        "by_status": {},
        "by_source": {},
        "duplicate_groups": 0,
        "db_path": str(db_file),
        "db_size_bytes": _db_total_size_bytes(str(db_file)),
    }
    if not db_file.is_file():
        return doc_stats

    conn: sqlite3.Connection | None = None
    try:
        ro_uri = f"{db_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")

        has_notes = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notes_meta'"
        ).fetchone()
        if has_notes:
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM notes_meta").fetchone()
            doc_stats["total_documents"] = int(total_row["cnt"]) if total_row else 0
            for key, col in (
                ("by_format", "format"),
                ("by_domain", "domain"),
                ("by_status", "status"),
                ("by_source", "source_type"),
            ):
                try:
                    rows = conn.execute(
                        f"SELECT {col} AS k, COUNT(*) AS cnt FROM notes_meta "
                        f"GROUP BY {col} ORDER BY cnt DESC, k ASC"
                    ).fetchall()
                    doc_stats[key] = {str(r["k"]): int(r["cnt"]) for r in rows}
                except sqlite3.OperationalError:
                    pass
            try:
                dup_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM ("
                    "  SELECT content_hash FROM notes_meta WHERE content_hash != '' "
                    "  GROUP BY content_hash HAVING COUNT(*) > 1"
                    ")"
                ).fetchone()
                doc_stats["duplicate_groups"] = int(dup_row["cnt"]) if dup_row else 0
            except sqlite3.OperationalError:
                pass
    except sqlite3.Error as exc:
        doc_stats["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return doc_stats
