"""Pi-inspired branchable tree JSONL session store (id + parent_id in one append-only file)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
import uuid


@dataclass(slots=True)
class SessionNode:
    id: str
    parent_id: str | None
    ts: str
    message: dict[str, Any]


class SessionTree:
    """Append-only JSONL tree allowing non-destructive /fork and rewind across branches."""

    def __init__(self, session_file: Path, session_id: str) -> None:
        self.session_file = session_file
        self.session_id = session_id
        self.nodes: dict[str, SessionNode] = {}
        self.children: dict[str | None, list[str]] = {}
        self.head_id: str | None = None

        if self.session_file.is_file():
            self._load()
        else:
            self._init_file()

    def _init_file(self) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        header = {
            "type": "header",
            "version": 1,
            "session_id": self.session_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self.session_file.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(header, ensure_ascii=False) + "\n")

    def _load(self) -> None:
        last_id: str | None = None
        for raw_line in self.session_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("type") != "node":
                continue
            node = SessionNode(
                id=obj["id"],
                parent_id=obj.get("parent_id"),
                ts=obj.get("ts", ""),
                message=obj["message"],
            )
            self.nodes[node.id] = node
            self.children.setdefault(node.parent_id, []).append(node.id)
            last_id = node.id
        self.head_id = last_id

    def append(self, message: dict[str, Any]) -> str:
        """Append a message node under the current head_id and advance head_id."""
        node_id = uuid.uuid4().hex[:8]
        ts = datetime.now(timezone.utc).isoformat()
        node = SessionNode(id=node_id, parent_id=self.head_id, ts=ts, message=message)
        self.nodes[node_id] = node
        self.children.setdefault(node.parent_id, []).append(node_id)
        self.head_id = node_id

        record = {
            "type": "node",
            "id": node.id,
            "parent_id": node.parent_id,
            "ts": node.ts,
            "message": node.message,
        }
        with self.session_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return node_id

    def fork(self, from_node_id: str | None) -> str | None:
        """Move head_id to an earlier node (or None for root) so future appends create a new branch."""
        if from_node_id is not None and from_node_id not in self.nodes:
            raise KeyError(f"Session node not found: {from_node_id}")
        self.head_id = from_node_id
        return self.head_id

    def get_branch_messages(self, node_id: str | None = None) -> list[dict[str, Any]]:
        """Walk parent_id links from node_id (default head_id) to root and return ordered messages."""
        cursor = self.head_id if node_id is None else node_id
        if cursor is None:
            return []
        if cursor not in self.nodes:
            raise KeyError(f"Session node not found: {cursor}")

        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        while cursor is not None:
            if cursor in seen:
                raise RuntimeError(f"Cycle detected in session tree at {cursor}")
            seen.add(cursor)
            node = self.nodes[cursor]
            chain.append(node.message)
            cursor = node.parent_id
        chain.reverse()
        return chain

    def render_tree(self) -> str:
        """Return a concise ASCII tree view of all branches in this session."""
        lines = [f"Session: {self.session_id} ({len(self.nodes)} nodes, head={self.head_id})"]

        def _walk(parent_id: str | None, depth: int) -> None:
            for nid in self.children.get(parent_id, []):
                node = self.nodes[nid]
                marker = "*" if nid == self.head_id else " "
                role = node.message.get("role", "?")
                preview = str(node.message.get("content") or "").replace("\n", " ")[:48]
                if not preview and node.message.get("tool_calls"):
                    names = [tc["function"]["name"] for tc in node.message["tool_calls"]]
                    preview = f"[tool_calls: {', '.join(names)}]"
                indent = "  " * depth
                lines.append(f"{marker} {indent}[{nid}] ({role}) {preview}")
                _walk(nid, depth + 1)

        _walk(None, 0)
        return "\n".join(lines)
