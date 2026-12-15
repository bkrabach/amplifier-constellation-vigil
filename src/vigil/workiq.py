"""Operator-owned WorkIQ starter; source text never chooses tools or arguments."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

READ_ONLY_TOOLS = ("fetch", "retrieve")
TIMEZONE = "America/Los_Angeles"


def preset(url: str) -> tuple[str, dict]:
    """Return TOML plus a private descriptor. No account query or credential read.

    The inspected bridge's retrieve(query,timeZone) is usable without guessing
    tenant-specific entity URLs. fetch is allowlisted for reviewed structured
    replacements, not invoked with invented Graph/OData shapes.
    """
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.scheme not in {"http", "https"}
            or (parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"})):
        raise ValueError("WorkIQ URL must use loopback HTTP or HTTPS without credentials or query.")
    descriptor = {"type": "http", "url": url, "headers": [],
                  "bearer_secret": "workiq-bridge-auth", "read_only_tools": list(READ_ONLY_TOOLS)}
    queries = [
        ("inbox", 30, "List up to 25 recent inbox messages needing my attention. Return stable message IDs, "
         "sender, subject, received time, and unread status. Sort by received time. Do not include a generated "
         "summary, current request time or commentary."),
        ("calendar", 30, "List my calendar events in the next 24 hours. Return stable event IDs, subject, "
         "start/end, location and organizer, sorted by start. Do not include current request time or commentary."),
        ("teams", 30, "List up to 25 recent Teams mentions directed at me. Return stable message IDs, "
         "sender, conversation, sent time and a short excerpt, sorted by sent time. "
         "Do not include current request time or commentary."),
    ]
    blocks = []
    for name, interval, query in queries:
        blocks.append(
            f'\n[[monitors]]\nid = "workiq-{name}"\ninterval_minutes = {interval}\n'
            f'timezone = "{TIMEZONE}"\nsource_secret = "workiq-source"\ntool = "retrieve"\n'
            'result_format = "text"\nkind = "briefing"\nnotify_on_first = false\ndraft = false\n'
            'untrusted = true\n'
            f'arguments = {{ query = {json.dumps(query)}, timeZone = "{TIMEZONE}" }}\n')
    return "".join(blocks), descriptor
