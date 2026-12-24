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
        self._compactions: list[dict[str, Any]] = []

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

    def _append_record(self, record: dict[str, Any]) -> None:
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        with self.session_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _load(self) -> None:
        last_head: str | None = None
        for raw_line in self.session_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rec_type = obj.get("type")
            if rec_type == "node":
                node = SessionNode(
                    id=obj["id"],
                    parent_id=obj.get("parent_id"),
                    ts=obj.get("ts", ""),
                    message=obj["message"],
                )
                self.nodes[node.id] = node
                self.children.setdefault(node.parent_id, []).append(node.id)
                last_head = node.id
            elif rec_type == "head":
                head_val = obj.get("head_id")
                if head_val is None or head_val in self.nodes:
                    last_head = head_val
            elif rec_type == "compaction":
                self._compactions.append(
                    {
                        "at_node_id": obj.get("at_node_id"),
                        "first_kept_node_id": obj.get("first_kept_node_id"),
                        "summary": obj.get("summary"),
                    }
                )
        self.head_id = last_head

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
        self._append_record(record)
        return node_id

    def fork(self, from_node_id: str | None) -> str | None:
        """Move head_id to an earlier node (or None for root) and persist it so future reloads keep the branch."""
        if from_node_id is not None and from_node_id not in self.nodes:
            raise KeyError(f"Session node not found: {from_node_id}")
        self.head_id = from_node_id
        self._append_record(
            {
                "type": "head",
                "head_id": from_node_id,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
        )
        return self.head_id

    def _get_branch_nodes(self, node_id: str | None = None) -> list[SessionNode]:
        cursor = self.head_id if node_id is None else node_id
        if cursor is None:
            return []
        if cursor not in self.nodes:
            raise KeyError(f"Session node not found: {cursor}")

        chain: list[SessionNode] = []
        seen: set[str] = set()
        while cursor is not None:
            if cursor in seen:
                raise RuntimeError(f"Cycle detected in session tree at {cursor}")
            seen.add(cursor)
            node = self.nodes[cursor]
            chain.append(node)
            cursor = node.parent_id
        chain.reverse()
        return chain

    def record_compaction(self, summary_message: dict[str, Any], keep_recent_count: int) -> None:
        """Persist a compaction marker for the active branch without altering full history nodes."""
        branch_nodes = self._get_branch_nodes()
        if not branch_nodes:
            return
        keep = max(0, min(keep_recent_count, len(branch_nodes)))
        first_kept_id = branch_nodes[len(branch_nodes) - keep].id if keep > 0 else None
        entry = {
            "type": "compaction",
            "at_node_id": self.head_id,
            "first_kept_node_id": first_kept_id,
            "summary": dict(summary_message),
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self._compactions.append(
            {
                "at_node_id": entry["at_node_id"],
                "first_kept_node_id": entry["first_kept_node_id"],
                "summary": entry["summary"],
            }
        )
        self._append_record(entry)

    def get_branch_messages(self, node_id: str | None = None) -> list[dict[str, Any]]:
        """Walk parent_id links from node_id (default head_id) to root and return ordered messages."""
        return [node.message for node in self._get_branch_nodes(node_id)]

    def get_active_context_messages(self, node_id: str | None = None) -> list[dict[str, Any]]:
        """Return messages for LLM context, applying the latest persisted compaction on the active branch."""
        branch_nodes = self._get_branch_nodes(node_id)
        if not branch_nodes:
            return []
        node_ids = [n.id for n in branch_nodes]
        node_index = {nid: idx for idx, nid in enumerate(node_ids)}
        for comp in reversed(self._compactions):
            at_id = comp.get("at_node_id")
            if at_id not in node_index:
                continue
            first_kept_id = comp.get("first_kept_node_id")
            summary = comp.get("summary")
            if not isinstance(summary, dict):
                continue
            if first_kept_id is None:
                kept = branch_nodes[node_index[at_id] + 1 :]
                return [dict(summary), *[dict(n.message) for n in kept]]
            if first_kept_id in node_index:
                kept = branch_nodes[node_index[first_kept_id] :]
                return [dict(summary), *[dict(n.message) for n in kept]]
        return [dict(n.message) for n in branch_nodes]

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
