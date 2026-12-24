"""Source-agnostic multi-format indexer (SQLite FTS5 + CJK substring hybrid).

Supports:
- Any local folder (`vault_root`, plain folder or WizNote Git mirror)
- An explicit list of files (`source_files`, from anywhere on disk)
- Combined folder + file list, or workspace-only mode (for pure Feishu mode)
- Multi-format parsing (.md, .markdown, .txt, .pdf, .docx, .pptx) via parser.py
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
from typing import Any

from pkm_agent.mcp_server.parser import (
    SUPPORTED_EXTENSIONS,
    parse_document,
    parse_frontmatter,
)


__all__ = ["NoteRecord", "VaultIndexer", "parse_frontmatter"]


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
        db_path: str = ":memory:",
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

        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._file_snapshot: dict[str, int] = {}
        self._virtual_files: dict[str, Path] = {}
        self._init_schema()
        self.rebuild()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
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
                body TEXT NOT NULL
            )
            """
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
        self.conn.commit()

    def _collect_entries(self) -> list[tuple[str, Path, str]]:
        """Collect (rel_path, abs_path, default_domain) across vault_root, workspace drafts, and explicit source_files."""
        entries: list[tuple[str, Path, str]] = []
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
                resolved = file_path.resolve()
                domain = file_path.parent.relative_to(self.vault_root).as_posix()
                entries.append((rel_posix, resolved, domain))
                seen_abs.add(resolved)
                virtual_map[rel_posix] = resolved

        # Also index workspace drafts/ and uploads/ when running without vault_root
        if self.vault_root is None:
            for sub_name in ("drafts", "uploads"):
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
                        entries.append((rel_posix, resolved, sub_name))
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
            entries.append((rel_posix, resolved, "files"))
            seen_abs.add(resolved)
            virtual_map[rel_posix] = resolved

        self._virtual_files = virtual_map
        return entries

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _index_entry(self, cur: sqlite3.Cursor, rel_path: str, abs_path: Path, default_domain: str) -> int | None:
        try:
            mtime_ns = abs_path.stat().st_mtime_ns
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

        cur.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel_path,))
        cur.execute(
            "INSERT OR REPLACE INTO notes_meta VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rel_path, parsed_title, domain, tags_str, status, summary, updated, parsed_fmt, parsed_body),
        )
        cur.execute(
            "INSERT INTO notes_fts VALUES (?, ?, ?, ?, ?)",
            (rel_path, parsed_title, tags_str, summary, parsed_body),
        )
        return mtime_ns

    def ensure_fresh(self) -> bool:
        """Incrementally update index for added, modified, or removed source files."""
        entries = self._collect_entries()
        current_by_rel: dict[str, tuple[Path, str, int]] = {}
        for rel_path, abs_path, default_domain in entries:
            try:
                current_by_rel[rel_path] = (abs_path, default_domain, abs_path.stat().st_mtime_ns)
            except OSError:
                continue

        removed = set(self._file_snapshot.keys()) - set(current_by_rel.keys())
        changed = [
            (rel_path, abs_path, default_domain)
            for rel_path, (abs_path, default_domain, mtime_ns) in current_by_rel.items()
            if self._file_snapshot.get(rel_path) != mtime_ns
        ]
        if not removed and not changed:
            return False

        cur = self.conn.cursor()
        for rel_path in removed:
            cur.execute("DELETE FROM notes_meta WHERE rel_path = ?", (rel_path,))
            cur.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel_path,))
            self._file_snapshot.pop(rel_path, None)

        for rel_path, abs_path, default_domain in changed:
            mtime_ns = self._index_entry(cur, rel_path, abs_path, default_domain)
            if mtime_ns is not None:
                self._file_snapshot[rel_path] = mtime_ns

        self.conn.commit()
        return True

    def rebuild(self) -> int:
        """Scan all configured sources and refresh SQLite tables."""
        cur = self.conn.cursor()
        cur.execute("DELETE FROM notes_meta")
        cur.execute("DELETE FROM notes_fts")

        entries = self._collect_entries()
        new_snapshot: dict[str, int] = {}
        count = 0

        for rel_path, abs_path, default_domain in entries:
            mtime_ns = self._index_entry(cur, rel_path, abs_path, default_domain)
            if mtime_ns is not None:
                new_snapshot[rel_path] = mtime_ns
                count += 1

        self.conn.commit()
        self._file_snapshot = new_snapshot
        return count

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
