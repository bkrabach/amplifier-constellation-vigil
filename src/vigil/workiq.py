"""Operator-owned WorkIQ starter; source text never chooses tools or arguments."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

READ_ONLY_TOOLS = ("fetch", "retrieve")
TIMEZONE = "America/Los_Angeles"


def preset(url: str) -> tuple[str, dict]:
    """Return TOML plus a private descriptor. No account query or credential read.

    Uses deterministic read-only Graph-style `fetch` entity paths with `$select`
    and `$top`, comparing `/results/0/data/value` so unchanged inbox, calendar,
    and Teams lists hash identically instead of drifting like semantic `retrieve`.
    """
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.scheme not in {"http", "https"}
            or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"})):
        raise ValueError("WorkIQ URL must use loopback HTTP or HTTPS without credentials or query.")
    descriptor = {"type": "http", "url": url, "headers": [],
                  "bearer_secret": "workiq-bridge-auth", "read_only_tools": list(READ_ONLY_TOOLS)}
    paths = [
        ("inbox", 30, "/me/mailFolders/inbox/messages?$select=id,subject,from,receivedDateTime,isRead&$top=15&$orderby=receivedDateTime desc"),
        ("calendar", 30, "/me/events?$select=id,subject,start,end,organizer,isCancelled,lastModifiedDateTime&$top=15&$orderby=lastModifiedDateTime desc"),
        ("teams", 30, "/me/chats?$select=id,topic,chatType,lastUpdatedDateTime&$top=15"),
    ]
    blocks = []
    for name, interval, entity_url in paths:
        blocks.append(
            f'\n[[monitors]]\nid = "workiq-{name}"\ninterval_minutes = {interval}\n'
            f'timezone = "{TIMEZONE}"\nsource_secret = "workiq-source"\ntool = "fetch"\n'
            'result_format = "json"\ncompared_path = "/results/0/data/value"\n'
            'kind = "briefing"\nnotify_on_first = false\ndraft = false\n'
            'untrusted = true\n'
            f'arguments = {{ entityUrls = [{json.dumps(entity_url)}] }}\n')
    return "".join(blocks), descriptor
