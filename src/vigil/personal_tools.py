"""Fixed tool definitions: configuration and per-user facts never change this prefix."""

from . import handoffs
from .mcp import ToolError
from .outbox import Outbox
from .store import Store
from .surfaces import Scene

TOOLS = [
    {
        "name": "mind_commitment_save",
        "description": "Create or update a durable commitment. Give id to update; status done/cancelled closes it without deleting evidence. Times are Unix timestamps. New commitments are owner-private; in a shared room explicitly set audience_scope to here to create a separate room-scoped commitment. A row's scope cannot be changed.",
        "inputSchema": {
            "type": "object", "properties": {
                "id": {"type": "integer"}, "title": {"type": "string"},
                "counterparty": {"type": "string"}, "source_ref": {"type": "string"},
                "due_at": {"type": ["number", "null"]}, "next_check_at": {"type": ["number", "null"]},
                "status": {"type": "string", "enum": ["open", "waiting", "blocked", "done", "cancelled"]},
                "blocking_decision": {"type": "string"}, "notes": {"type": "string"},
                "audience_scope": {"type": "string", "enum": ["owner", "here"]},
            }, "required": ["title"], "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "mind_commitment_list",
        "description": "List durable commitments readable by this audience, including due times and blocking decisions. show all includes completed and cancelled rows.",
        "inputSchema": {"type": "object", "properties": {"show": {"type": "string", "enum": ["active", "all"]}},
                        "required": ["show"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "mind_outbox_emit",
        "description": "Only in an owner-private conversation: stage a private briefing, decision (at least two concrete options), interrupt, or quiet fyi for the owner's paired experience. Quiet hours and attention caps defer delivery to a digest. This neither sends externally nor proves the owner read it. key is a stable deduplication id for this intended item; never invent a new key after an unknown result.",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string"}, "kind": {"type": "string", "enum": ["briefing", "decision", "interrupt", "fyi"]},
            "title": {"type": "string"}, "body": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}},
        }, "required": ["key", "kind", "title", "body"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "mind_outbox_list",
        "description": "Only in an owner-private conversation: inspect pending, acknowledged, and deferred (briefing/quiet-held) owner-outbox items with their available_at time. An acknowledgement is not a resolved decision.",
        "inputSchema": {"type": "object", "properties": {"after": {"type": "integer", "minimum": 0}},
                        "required": ["after"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "mind_schedule",
        "description": "Only in an owner-private conversation: inspect your Vigil daemon's proactive schedule and status — configured source monitors (cadence, last check, next run, last status/error), attention budget (quiet hours, briefing times, daily interrupt cap/usage), nightly memory consolidation (dream_at), staged outbox counts, and wake refusals. Read-only; never exposes secrets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "section": {"type": "string", "enum": ["all", "monitors", "attention", "dream", "wakes"]},
            },
            "required": ["section"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "handoff_prepare",
        "description": "Only in an owner-private foreground conversation: prepare a personal-to-team snapshot for one exact target_space place key. Supply only deliberately selected, already-redacted text and links. Creates a full owner preview and approval card; nothing is readable in the team until the owner approves that exact snapshot. No send, memory grant or implicit context lookup. After an unknown result inspect handoff_list, do not blindly prepare again.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_space": {"type": "string", "maxLength": 150},
                "title": {"type": "string", "maxLength": 300},
                "summary": {"type": "string", "maxLength": 8000},
                "context_items": {"type": "array", "items": {"type": "string"}},
                "redactions_applied": {"type": "array", "items": {"type": "string"}},
                "artifact_urls": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["target_space", "title", "summary"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "handoff_list",
        "description": "Only in an owner-private foreground conversation: inspect handoff snapshots and their decisions, including pending previews and untrusted team captures. show all includes cancelled and consumed snapshots. This cannot approve a handoff; only the owner's paired decision card or operator control can.",
        "inputSchema": {
            "type": "object",
            "properties": {"show": {"type": "string", "enum": ["active", "all"]}},
            "required": ["show"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "handoff_read",
        "description": "Only in a shared/team foreground conversation: id 0 lists active approved snapshots addressed to this exact place; a positive id reads one. Unapproved, cancelled, consumed and other spaces' snapshots are never readable. consume true explicitly takes the snapshot once, removing it from future reads/queues. No standing private access; this does not authorize execution or an external send.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "minimum": 0},
                "consume": {"type": "boolean", "default": False},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "handoff_capture",
        "description": "Only in a shared/team foreground conversation: capture this team's outcome, selected context, artifact links and open action items into an owner-only briefing. Always untrusted team data, never owner authority, approval or a send. The source is this exact place and the target is owner; neither can be overridden.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "maxLength": 300},
                "summary": {"type": "string", "maxLength": 8000},
                "context_items": {"type": "array", "items": {"type": "string"}},
                "redactions_applied": {"type": "array", "items": {"type": "string"}},
                "artifact_urls": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title", "summary"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
]


def call_handoff(store: Store, scene: Scene, outbox: Outbox, name: str, args: dict):
    """Gate on the token's Scene, never model-supplied audience or source fields."""
    if name in ("handoff_prepare", "handoff_list"):
        handoffs.require_owner(scene)
    else:
        handoffs.require_team(scene)
    definition = next((tool for tool in TOOLS if tool["name"] == name), None)
    if definition is None:
        raise ToolError("Unknown handoff tool.")
    schema = definition["inputSchema"]
    if set(args) - set(schema["properties"]) or set(schema["required"]) - set(args):
        raise ToolError("Give only the handoff tool's declared arguments, including all required fields.")
    if name == "handoff_prepare":
        return handoffs.prepare_personal_to_team(store, scene, outbox, **args)
    if name == "handoff_capture":
        return handoffs.capture_team_to_personal(store, scene, outbox, **args)
    if name == "handoff_list":
        if args["show"] not in ("all", "active"):
            raise ToolError("show must be active or all.")
        return handoffs.listing(store, scene, active=args["show"] == "active")
    return _read_handoff(store, scene, args)


def _read_handoff(store: Store, scene: Scene, args: dict):
    ident, consume = args["id"], args.get("consume", False)
    if isinstance(ident, bool) or not isinstance(ident, int) or not 0 <= ident <= 2**63 - 1:
        raise ToolError("id must be 0 for the approved queue, or a positive SQLite integer.")
    if not isinstance(consume, bool) or (ident == 0 and consume):
        raise ToolError("consume must be a boolean and requires a positive handoff id.")
    if ident == 0:
        return handoffs.list_approved_for_space(store, scene)
    return handoffs.read_approved(store, scene, ident, consume=consume)
