"""Audience-filtered responsibility ledger. A commitment is not a completed action."""

from __future__ import annotations

import math
from typing import Any

from .mcp import ToolError
from .store import Store, now
from .surfaces import Scene

STATUSES = ("open", "waiting", "blocked", "done", "cancelled")
FIELDS = ("title", "counterparty", "source_ref", "due_at", "next_check_at", "status",
          "blocking_decision", "notes", "audience_scope")


def visible(scene: Scene, row: Any) -> bool:
    """A place grant is explicit; owner-private rows never follow overlapping people."""
    return scene.audience == "owner" or (
        scene.audience == "group" and row["audience_scope"] == f"place:{scene.place}")


def listing(store: Store, scene: Scene, *, active: bool = True, limit: int = 20) -> list[dict]:
    scope, args = ("1", []) if scene.audience == "owner" else (
        "audience_scope=? AND ?='group'", [f"place:{scene.place}", scene.audience])
    status = "AND status NOT IN ('done','cancelled')" if active else ""
    return [dict(row) for row in store.q(
        f"SELECT * FROM commitments WHERE {scope} {status} "
        "ORDER BY CASE WHEN status='blocked' THEN 0 ELSE 1 END, COALESCE(due_at,1e20), id LIMIT ?",
        [*args, max(1, min(100, limit))])]


def save(store: Store, scene: Scene, values: dict) -> dict:
    ident = values.get("id", 0)
    if isinstance(ident, bool) or not isinstance(ident, int) or ident < 0 or ident > 2**63 - 1:
        raise ToolError("id must be a positive SQLite integer, or omitted for a new commitment.")
    old = store.one("SELECT * FROM commitments WHERE id=?", (ident,)) if ident else None
    if ident and (not old or not visible(scene, old)):
        raise ToolError("No such commitment is readable here.")
    if scene.audience not in ("owner", "group"):
        raise ToolError("An owner-private or explicitly shared place is required.")
    if scene.audience == "group" and not scene.place:
        raise ToolError("A shared commitment needs a verified destination place.")
    data = dict(old) if old else dict.fromkeys(FIELDS, "")
    data.update({k: values[k] for k in FIELDS if k in values})
    if not old:
        data["status"] = values.get("status", "open")
        data["audience_scope"] = values.get("audience_scope", "owner")
        data["due_at"], data["next_check_at"] = values.get("due_at"), values.get("next_check_at")
    if not isinstance(data["title"], str) or not data["title"].strip() or len(data["title"]) > 500:
        raise ToolError("Give a title of 1–500 characters.")
    if data["status"] not in STATUSES:
        raise ToolError("Unknown commitment status.")
    # No implicit widening or moving between places, even in an owner-private turn:
    # previewable handoff envelopes belong to a separate contract.
    allowed_scope = "owner" if scene.audience == "owner" else f"place:{scene.place}"
    if data["audience_scope"] != (old["audience_scope"] if old else allowed_scope):
        raise ToolError("Create a separately scoped commitment in its destination; implicit sharing is refused.")
    for key in ("due_at", "next_check_at"):
        value = data[key]
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            raise ToolError(f"{key} must be a finite Unix timestamp or null.")
    for key in ("counterparty", "source_ref", "blocking_decision", "notes"):
        if not isinstance(data[key], str) or len(data[key]) > 8000:
            raise ToolError(f"{key} must be text, at most 8000 characters.")
    if old:
        store.run(f"UPDATE commitments SET {','.join(k+'=?' for k in FIELDS)},updated=? WHERE id=?",
                  [*(data[k] for k in FIELDS), now(), ident])
    else:
        ident = store.run(f"INSERT INTO commitments({','.join(FIELDS)},created,updated) VALUES({','.join('?' for _ in range(len(FIELDS)+2))})",
                          [*(data[k] for k in FIELDS), now(), now()])
    return dict(store.one("SELECT * FROM commitments WHERE id=?", (ident,)))
