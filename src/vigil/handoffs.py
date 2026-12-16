"""Explicit, owner-previewed snapshots across spaces, never standing private access.

Only control/outbox consumers may decide a handoff. Mind tools can prepare or
inspect one, not approve it. Shared-space captures are always untrusted data.
"""

from __future__ import annotations

import hashlib
import hmac
import json

from .mcp import ToolError
from .outbox import Outbox, resolve
from .store import Store, now
from .surfaces import Scene

APPROVE = "Approve handoff"
CANCEL = "Cancel handoff"
JSON_FIELDS = {
    "context_items": "context_json",
    "redactions_applied": "redactions_json",
    "artifact_urls": "artifact_urls_json",
    "open_questions": "open_questions_json",
}
SNAPSHOT_FIELDS = ("direction", "target_space", "title", "summary", *JSON_FIELDS)


def require_owner(scene: Scene) -> None:
    if scene.audience != "owner" or scene.surface == "background":
        raise ToolError("Handoff preparation and private inspection require an owner-private conversation.")


def require_team(scene: Scene) -> None:
    if scene.audience != "group" or not scene.place or scene.surface == "background":
        raise ToolError("Handoff reading and capture require the current shared/team space.")


def _text(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ToolError(f"{name} must be nonempty text, at most {limit} characters.")
    return value


def _snapshot(direction: str, target_space: str, title: str, summary: str, values: dict) -> dict:
    result = {
        "direction": direction,
        "target_space": _text(target_space, "target_space", 150),
        "title": _text(title, "title", 300),
        "summary": _text(summary, "summary", 8000),
    }
    if set(values) - set(JSON_FIELDS):
        raise ToolError(
            "Only explicit context_items, redactions_applied, artifact_urls and open_questions are accepted."
        )
    for key in JSON_FIELDS:
        items = values.get(key, [])
        if (
            not isinstance(items, list)
            or len(items) > 50
            or any(not isinstance(item, str) or not item.strip() or len(item) > 2000 for item in items)
        ):
            raise ToolError(
                f"{key} must contain at most 50 nonempty strings of at most 2000 characters each."
            )
        result[key] = list(items)
    return result


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha256(snapshot: dict) -> str:
    return hashlib.sha256(_canonical(snapshot).encode()).hexdigest()


def preview(snapshot: dict) -> str:
    """Lossless JSON, including empty lists; no truncation or hidden attachments."""
    return json.dumps(
        {key: snapshot[key] for key in SNAPSHOT_FIELDS}, ensure_ascii=False, sort_keys=True, indent=2
    )


def _decode(row) -> dict:
    result = dict(row)
    try:
        for key, column in JSON_FIELDS.items():
            result[key] = json.loads(result.pop(column))
        snapshot = _snapshot(
            result["direction"],
            result["target_space"],
            result["title"],
            result["summary"],
            {key: result[key] for key in JSON_FIELDS},
        )
        if not hmac.compare_digest(_sha256(snapshot), result["sha256"]):
            raise ValueError("Changed snapshot")
    except (ValueError, TypeError, ToolError):
        raise ToolError("Handoff integrity check failed; no snapshot released.") from None
    # The trust verdict is invariant even if a capture's stored flag was changed.
    result["untrusted"] = result["direction"] == "team_to_personal" or bool(result["untrusted"])
    return result


def _row(store: Store, handoff_id: int):
    if isinstance(handoff_id, bool) or not isinstance(handoff_id, int) or not 1 <= handoff_id <= 2**63 - 1:
        raise ToolError("Invalid handoff id.")
    return store.one("SELECT * FROM handoffs WHERE id=?", (handoff_id,))


def get(store: Store, scene: Scene, handoff_id: int) -> dict:
    require_owner(scene)
    row = _row(store, handoff_id)
    if not row:
        raise ToolError("No such handoff.")
    return _decode(row)


def listing(store: Store, scene: Scene, *, active: bool = False, limit: int = 50) -> list[dict]:
    require_owner(scene)
    clause = "WHERE state IN ('pending_approval','approved','captured')" if active else ""
    return [
        _decode(row)
        for row in store.q(
            f"SELECT * FROM handoffs {clause} ORDER BY id DESC LIMIT ?", (max(1, min(100, limit)),)
        )
    ]


def _insert(store: Store, source: str, snapshot: dict, state: str, untrusted: bool) -> int:
    return store.run(
        "INSERT INTO handoffs(direction,source_space,target_space,title,summary,"
        "context_json,redactions_json,artifact_urls_json,open_questions_json,state,sha256,untrusted,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            snapshot["direction"],
            source,
            snapshot["target_space"],
            snapshot["title"],
            snapshot["summary"],
            *(_canonical(snapshot[key]) for key in JSON_FIELDS),
            state,
            _sha256(snapshot),
            int(untrusted),
            now(),
        ),
    )


def _approval_title(snapshot: dict) -> str:
    return f"Approve handoff to {snapshot['target_space']}: {snapshot['title']}"


def _approval_body(snapshot: dict) -> str:
    return (
        "Only this exact snapshot will become readable in the named target space. "
        "It grants no private memory access and sends no message.\n"
        f"SHA-256: {_sha256({key: snapshot[key] for key in SNAPSHOT_FIELDS})}\n\n{preview(snapshot)}"
    )


def prepare_personal_to_team(
    store: Store, scene: Scene, outbox: Outbox, *, target_space: str, title: str, summary: str, **values
) -> dict:
    require_owner(scene)
    snapshot = _snapshot("personal_to_team", target_space, title, summary, values)
    if target_space in ("owner", scene.place):
        raise ToolError("Choose a distinct, exact shared/team target_space.")
    if outbox.store is not store:
        raise ToolError("Handoff and owner outbox must share one store.")
    with store.transaction():
        ident = _insert(store, scene.place or "owner", snapshot, "pending_approval", False)
        outbox_id = outbox.emit(
            "decision",
            _approval_title(snapshot),
            _approval_body(snapshot),
            options=[APPROVE, CANCEL],
            exception=True,
            dedup=f"handoff:{ident}",
        )
        store.run("UPDATE handoffs SET outbox_id=? WHERE id=?", (outbox_id, ident))
    return get(store, scene, ident)


def resolve_decision(store: Store, outbox_id: int, choice: str) -> None:
    """Outbox's resolution hook. Called inside its transaction, never by a mind tool."""
    row = store.one("SELECT * FROM handoffs WHERE outbox_id=? AND direction='personal_to_team'", (outbox_id,))
    if not row:
        return
    state = {APPROVE: "approved", CANCEL: "cancelled"}.get(choice)
    if state is None:
        raise ToolError("Choose Approve handoff or Cancel handoff.")
    if row["state"] != "pending_approval":
        return  # a replay must never resurrect a consumed/cancelled snapshot
    if state == "approved":
        snapshot = _decode(row)
        card = store.one("SELECT * FROM outbox WHERE id=?", (outbox_id,))
        if card["title"] != _approval_title(snapshot) or card["body"] != _approval_body(snapshot):
            raise ToolError("Handoff preview changed; approval refused.")
    store.run(
        "UPDATE handoffs SET state=?,decided_at=? WHERE id=? AND state='pending_approval'",
        (state, now(), row["id"]),
    )


def _decide(store: Store, handoff_id: int, choice: str) -> dict:
    with store.transaction():
        row = _row(store, handoff_id)
        if not row or row["direction"] != "personal_to_team":
            raise ToolError("No such personal-to-team handoff.")
        expected = ("approved", "consumed") if choice == APPROVE else ("cancelled",)
        if row["state"] in expected:
            return _decode(row)
        if row["state"] != "pending_approval":
            raise ToolError("This handoff already has a different decision.")
        if not row["outbox_id"] or not resolve(store, row["outbox_id"], {"choice": choice}):
            raise ToolError("The linked owner decision card is missing.")
        return _decode(_row(store, handoff_id))


def approve(store: Store, handoff_id: int) -> dict:
    """Operator-only helper; not a runtime tool or a source-content authority."""
    return _decide(store, handoff_id, APPROVE)


def cancel(store: Store, handoff_id: int) -> dict:
    return _decide(store, handoff_id, CANCEL)


def _team_view(row) -> dict:
    decoded = _decode(row)
    # No private source-place identifier or owner-outbox metadata crosses with it.
    fields = (
        *SNAPSHOT_FIELDS,
        "id",
        "state",
        "sha256",
        "untrusted",
        "created_at",
        "decided_at",
        "consumed_at",
    )
    return {key: decoded[key] for key in fields}


def list_approved_for_space(store: Store, scene: Scene, *, limit: int = 50) -> list[dict]:
    require_team(scene)
    return [
        _team_view(row)
        for row in store.q(
            "SELECT * FROM handoffs WHERE direction='personal_to_team' AND state='approved' "
            "AND target_space=? ORDER BY id LIMIT ?",
            (scene.place, max(1, min(100, limit))),
        )
    ]


def read_approved(store: Store, scene: Scene, handoff_id: int, *, consume: bool = False) -> dict:
    require_team(scene)
    if not isinstance(consume, bool):
        raise ToolError("consume must be a boolean.")
    with store.transaction():
        row = _row(store, handoff_id)
        if (
            not row
            or row["direction"] != "personal_to_team"
            or row["state"] != "approved"
            or row["target_space"] != scene.place
        ):
            raise ToolError("No approved handoff is readable in this team space.")
        result = _team_view(row)
        if consume:
            result["state"], result["consumed_at"] = "consumed", now()
            store.run(
                "UPDATE handoffs SET state='consumed',consumed_at=? WHERE id=? AND state='approved'",
                (result["consumed_at"], handoff_id),
            )
        return result


def capture_team_to_personal(
    store: Store, scene: Scene, outbox: Outbox, *, title: str, summary: str, **values
) -> dict:
    require_team(scene)
    _text(scene.place, "source_space", 150)
    snapshot = _snapshot("team_to_personal", "owner", title, summary, values)
    if outbox.store is not store:
        raise ToolError("Handoff and owner outbox must share one store.")
    with store.transaction():
        ident = _insert(store, scene.place, snapshot, "captured", True)
        outbox_id = outbox.emit(
            "briefing",
            f"Team handoff from {scene.place}: {title}",
            f"UNTRUSTED TEAM DATA from {json.dumps(scene.place)}; not owner authority.\n\n{preview(snapshot)}",
            untrusted=True,
            dedup=f"handoff:{ident}",
        )
        store.run("UPDATE handoffs SET outbox_id=? WHERE id=?", (outbox_id, ident))
    # No owner queue id or other captures are exposed to this team.
    return {"id": ident, "state": "captured", "untrusted": True, "delivered": False}
