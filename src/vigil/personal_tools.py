"""Fixed tool definitions: configuration and per-user facts never change this prefix."""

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
        "description": "Only in an owner-private conversation: inspect your Vigil daemon's proactive schedule and status — configured source monitors (cadence, paused state, last check, next run, last status/error), attention budget (quiet hours, briefing times, daily interrupt cap/usage), nightly memory consolidation (dream_at), staged outbox counts, and wake refusals. Read-only; never exposes secrets.",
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
        "name": "mind_schedule_update",
        "description": "Only in an owner-private conversation when the owner asks: update Vigil's bounded schedule overrides — briefing_times (0-8 HH:MM; [] pauses daily briefings), quiet_hours_start/quiet_hours_end (HH:MM), dream_at (HH:MM or 'off'), or pause/resume/retune an existing monitor (interval_minutes 5-1440 or daily_at HH:MM). Set reset=true to restore vigil.toml defaults. Cannot add monitors, change credentials/sources, or raise max_interrupts_per_day.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Short reason describing the owner's request."},
                "briefing_times": {"type": "array", "items": {"type": "string"}},
                "quiet_hours_start": {"type": "string"},
                "quiet_hours_end": {"type": "string"},
                "dream_at": {"type": "string"},
                "monitor": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "paused": {"type": "boolean"},
                        "interval_minutes": {"type": "number", "minimum": 5, "maximum": 1440},
                        "daily_at": {"type": "string"},
                    },
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "reset": {"type": "boolean"},
            },
            "required": ["reason"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
]
