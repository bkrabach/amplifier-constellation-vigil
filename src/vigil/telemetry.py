"""Optional, fail-open Context Intelligence telemetry forwarder for Vigil.

Forwards redacted Vigil lifecycle and decision events to a Context Intelligence
server (`POST /events`) using its canonical `EventRequest` envelope:

    {
        "event": "<namespace:action>",
        "workspace": "<source_name>",
        "idempotency_key": "aci-event-v1:<sha256>",
        "data": {"session_id": "<safe-id>", "timestamp": "<UTC ISO-8601>", ...},
    }

Disabled by default (`[telemetry.context_intelligence] enabled = false`).
Delivery is non-blocking, memory-bounded, secret-redacted, and strictly fail-open.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .config import Config, ContextIntelligenceTelemetryConfig

log = logging.getLogger("vigil.telemetry")

_REDACTED = "[REDACTED]"
_MAX_STRING_CHARS = 2048
_MAX_DEPTH = 12
_MAX_SESSION_ID_BYTES = 180
_WARN_RATE_LIMIT_SECONDS = 60.0

_SAFE_TOKEN_KEYS = frozenset({
    "input_tokens", "output_tokens", "total_tokens", "cached_tokens",
    "reasoning_tokens", "max_tokens", "token_count", "tokens",
})
_SECRET_EXACT_KEYS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "token", "secret",
    "password", "passwd", "api_key", "apikey", "api-key", "x-api-key", "access_token",
    "refresh_token", "id_token", "bearer", "credential", "credentials", "private_key",
    "client_secret",
})
_SECRET_KEY_SUFFIXES = (
    "_token", "-token", "_secret", "-secret", "_password", "-password", "_passwd",
    "_api_key", "-api-key", "_apikey", "_private_key", "_credential", "_credentials",
    "_authorization",
)
_SECRET_TEXT_PATTERNS = (
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer|basic|token)\s+\S+"), rf"\1{_REDACTED}"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {_REDACTED}"),
    (re.compile(r"(?i)\b(api[-_]?key\s*[:=]\s*)[^\s,;\"']+"), rf"\1{_REDACTED}"),
    (re.compile(r"(?i)\b(x-api-key\s*[:=]\s*)[^\s,;\"']+"), rf"\1{_REDACTED}"),
    (re.compile(r"(?i)(https?://)([^/\s:@]+:[^/\s@]+)@"), rf"\1{_REDACTED}@"),
    (re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|ghr|xoxb|xoxp|xapp|AKIA)[-_A-Za-z0-9]{12,}\b"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"), _REDACTED),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), _REDACTED),
)


def _is_secret_key(key: str) -> bool:
    low = key.strip().lower()
    if low in _SAFE_TOKEN_KEYS:
        return False
    return low in _SECRET_EXACT_KEYS or low.endswith(_SECRET_KEY_SUFFIXES)


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub credentials, auth headers, and embedded URL secrets from text."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 6 and secret in out:
            out = out.replace(secret, _REDACTED)
    for pattern, repl in _SECRET_TEXT_PATTERNS:
        out = pattern.sub(repl, out)
    return out[:_MAX_STRING_CHARS] + "..." if len(out) > _MAX_STRING_CHARS else out


def redact_value(value: Any, *, extra_secrets: tuple[str, ...] = (), _depth: int = 0) -> Any:
    """Recursively redact secrets and sanitize a payload to JSON-safe values."""
    if _depth >= _MAX_DEPTH:
        return _REDACTED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        return {
            str(k): _REDACTED if _is_secret_key(str(k)) else redact_value(v, extra_secrets=extra_secrets, _depth=_depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_value(item, extra_secrets=extra_secrets, _depth=_depth + 1) for item in list(value)[:128]]
    return redact_text(str(value), extra_secrets=extra_secrets)


def safe_session_id(raw: str | None, fallback: str = "vigil-daemon") -> str:
    """Return a non-empty Context Intelligence-safe session identifier."""
    text = (raw or "").strip()
    cleaned = "".join(
        "-" if (ch in ("/", "\\") or ord(ch) < 32 or ord(ch) == 127 or unicodedata.category(ch) == "Cc") else ch
        for ch in text
    ).strip()
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    encoded = cleaned.encode("utf-8")
    if len(encoded) > _MAX_SESSION_ID_BYTES:
        digest = hashlib.sha256(encoded).hexdigest()[:16]
        prefix = encoded[: _MAX_SESSION_ID_BYTES - 17].decode("utf-8", errors="ignore")
        cleaned = f"{prefix}-{digest}"
    return cleaned


def normalize_events_endpoint(endpoint: str) -> str | None:
    """Validate and normalize a Context Intelligence base or `/events` URL."""
    raw = (endpoint or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    base = raw.rstrip("/")
    return base if base.endswith("/events") else f"{base}/events"


def canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_idempotency_key(event: str, workspace: str, data: dict[str, Any]) -> str:
    """Match `hook-context-intelligence`'s deterministic `aci-event-v1:<sha256>` key."""
    digest = hashlib.sha256(canonical_json({"event": event, "workspace": workspace, "data": data}).encode("utf-8")).hexdigest()
    return f"aci-event-v1:{digest}"


def build_ci_event(
    event: str,
    workspace: str,
    data: dict[str, Any],
    *,
    session_id: str,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build one Context Intelligence `POST /events` (`EventRequest`) payload."""
    body_data = dict(data)
    body_data["session_id"] = safe_session_id(session_id)
    body_data["timestamp"] = timestamp or datetime.datetime.now(datetime.UTC).isoformat()
    return {
        "event": event,
        "workspace": workspace,
        "idempotency_key": compute_idempotency_key(event, workspace, body_data),
        "data": body_data,
    }


def _read_token_file(config: Config, token_file: str) -> str | None:
    if not token_file:
        return None
    if "/" not in token_file and "\\" not in token_file and not token_file.startswith("."):
        if value := config.secret(token_file):
            return value
    try:
        path = Path(token_file).expanduser()
        if path.is_file():
            return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        pass
    return None


def _resolve_token(config: Config, settings: ContextIntelligenceTelemetryConfig) -> str | None:
    if settings.token_env:
        if value := os.environ.get(settings.token_env, "").strip():
            return value
    if value := _read_token_file(config, settings.token_file):
        return value
    if settings.secret:
        return config.secret(settings.secret)
    return None


class ContextIntelligenceForwarder:
    """Non-blocking, bounded-queue, fail-open telemetry forwarder to Context Intelligence."""

    def __init__(
        self,
        settings: ContextIntelligenceTelemetryConfig,
        *,
        agent_name: str = "Agent",
        token: str | None = None,
        http: aiohttp.ClientSession | None = None,
    ):
        self.settings = settings
        self.agent_name = agent_name
        self._token = (token or "").strip() or None
        self._external_http = http is not None
        self._http: aiohttp.ClientSession | None = http
        self._endpoint = normalize_events_endpoint(settings.endpoint) if settings.enabled else None
        self._enabled = bool(settings.enabled and self._endpoint)
        if settings.enabled and not self._endpoint:
            log.warning("Context Intelligence telemetry disabled: invalid or missing endpoint")

        slug = re.sub(r"[^a-z0-9_-]+", "-", agent_name.lower()).strip("-_") or "agent"
        self.workspace = settings.source_name.strip() or f"vigil-{slug}"
        self._default_session_id = safe_session_id(f"vigil-{slug}-daemon")

        self._queue: deque[dict[str, Any]] = deque(maxlen=max(1, int(settings.max_queue_size)))
        self._flush_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()

        self.enqueued_count = 0
        self.sent_count = 0
        self.dropped_count = 0
        self.failed_count = 0
        self._last_warn_at: dict[str, float] = {}

    @classmethod
    def from_config(cls, config: Config) -> ContextIntelligenceForwarder:
        settings = config.context_intelligence_telemetry()
        token = _resolve_token(config, settings) if settings.enabled else None
        return cls(settings, agent_name=config.agent_name, token=token)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def include_content(self) -> bool:
        return self.settings.include_content

    @property
    def endpoint(self) -> str | None:
        return self._endpoint

    @property
    def queued_count(self) -> int:
        return len(self._queue)

    def _warn_rate_limited(self, key: str, message: str, *args: Any) -> None:
        now_mono = time.monotonic()
        if now_mono - self._last_warn_at.get(key, 0.0) >= _WARN_RATE_LIMIT_SECONDS:
            self._last_warn_at[key] = now_mono
            log.warning(message, *args)

    def emit(self, event: str, data: dict[str, Any], *, session_id: str | None = None) -> bool:
        """Redact and enqueue one event without blocking or raising."""
        if not self._enabled:
            return False
        try:
            extra = (self._token,) if self._token else ()
            sanitized = redact_value(data, extra_secrets=extra)
            if not isinstance(sanitized, dict):
                sanitized = {"value": sanitized}
            sanitized.setdefault("source", "vigil")
            sanitized.setdefault("agent", self.agent_name)
            envelope = build_ci_event(
                event, self.workspace, sanitized,
                session_id=safe_session_id(session_id, fallback=self._default_session_id),
            )
            if self._queue.maxlen is not None and len(self._queue) >= self._queue.maxlen:
                self.dropped_count += 1
                self._warn_rate_limited(
                    "overflow",
                    "Context Intelligence telemetry queue full (%d); dropping oldest event (total dropped=%d)",
                    self._queue.maxlen, self.dropped_count,
                )
            self._queue.append(envelope)
            self.enqueued_count += 1
            if len(self._queue) >= self.settings.batch_size:
                self._flush_event.set()
            return True
        except Exception as error:
            self._warn_rate_limited("emit_error", "Context Intelligence telemetry emit skipped (%s)", type(error).__name__)
            return False

    # ---- typed Vigil lifecycle event helpers ---------------------------------------
    def emit_turn_completed(
        self, *, session_id: str | None, place: str, surface: str, audience: str, mode: str,
        effort: str | None, model: str, duration_ms: int, status: str, stop_reason: str = "",
        spoke: bool = False, tool_count: int = 0, error_kind: str | None = None,
        content: dict[str, Any] | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "place": place, "surface": surface, "audience": audience, "mode": mode,
            "effort": effort, "model": model, "duration_ms": max(0, int(duration_ms)),
            "status": status, "stop_reason": stop_reason, "spoke": bool(spoke),
            "tool_count": max(0, int(tool_count)),
        }
        if error_kind:
            payload["error_kind"] = error_kind
        if self.include_content and content:
            payload["content"] = content
        return self.emit("vigil:turn_completed", payload, session_id=session_id)

    def emit_decision(
        self, *, reflex: str, backend: str, provider: str, requested_model: str,
        reported_model: str | None, checkpoint: str | None, elapsed_ms: float, status: str,
        answers: dict[str, dict[str, Any]] | None = None, request_id: str | None = None,
        usage: dict[str, int] | None = None, error_kind: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "reflex": reflex, "backend": backend, "provider": provider,
            "requested_model": requested_model, "reported_model": reported_model,
            "checkpoint": checkpoint, "elapsed_ms": round(float(elapsed_ms), 3),
            "status": status, "answers": answers or {},
        }
        if request_id:
            payload["request_id"] = request_id
        if usage:
            payload["usage"] = dict(usage)
        if error_kind:
            payload["error_kind"] = error_kind
        return self.emit("vigil:decision", payload, session_id=session_id)

    def emit_decision_hook(self, event_name: str, payload: dict[str, Any], *, session_id: str | None = None) -> bool:
        """Emit redacted `decision:request` or `decision:response` lifecycle hooks."""
        return self.emit(event_name, dict(payload), session_id=session_id)

    def emit_monitor_tick(
        self, *, monitor: str, kind: str, status: str, changed_count: int, elapsed_ms: int,
        changed: bool = False, drafted: bool = False, error_kind: str | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "monitor": monitor, "kind": kind, "status": status,
            "changed_count": max(0, int(changed_count)), "changed": bool(changed),
            "drafted": bool(drafted), "elapsed_ms": max(0, int(elapsed_ms)),
        }
        if error_kind:
            payload["error_kind"] = error_kind
        return self.emit("vigil:monitor_tick", payload, session_id=f"{self._default_session_id}-monitor-{monitor}")

    def emit_handoff(
        self, *, direction: str, kind: str, status: str, source_surface: str = "",
        target_surface: str = "", target_runtime: str = "", task_id: int | None = None,
        session_id: str | None = None, content: dict[str, Any] | None = None,
    ) -> bool:
        payload: dict[str, Any] = {"direction": direction, "kind": kind, "status": status}
        if source_surface:
            payload["source_surface"] = source_surface
        if target_surface:
            payload["target_surface"] = target_surface
        if target_runtime:
            payload["target_runtime"] = target_runtime
        if task_id is not None:
            payload["task_id"] = int(task_id)
        if self.include_content and content:
            payload["content"] = content
        return self.emit("vigil:handoff", payload, session_id=session_id)

    # ---- background batching & delivery --------------------------------------------
    def start(self) -> None:
        if not self._enabled or self._worker_task is not None:
            return
        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker(), name="vigil-ci-telemetry")

    async def _worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._flush_event.wait(), timeout=self.settings.flush_interval_seconds)
            except TimeoutError:
                pass
            self._flush_event.clear()
            if self._queue:
                await self.flush()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _post_one(
        self, http: aiohttp.ClientSession, envelope: dict[str, Any], headers: dict[str, str], timeout: aiohttp.ClientTimeout
    ) -> tuple[bool, bool]:
        """Return (delivered, abort_batch). Strictly fail-open on HTTP/network errors."""
        assert self._endpoint is not None
        try:
            async with http.post(self._endpoint, json=envelope, headers=headers, timeout=timeout, allow_redirects=False) as resp:
                if resp.status < 300:
                    return True, False
                self._warn_rate_limited(f"http_{resp.status}", "Context Intelligence telemetry delivery failed (HTTP %d)", resp.status)
                return False, (resp.status >= 500 or resp.status in (401, 403, 429))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._warn_rate_limited(f"err_{type(error).__name__}", "Context Intelligence telemetry delivery error (%s)", type(error).__name__)
            return False, True

    async def flush(self, *, max_events: int | None = None, flush_all: bool = False) -> int:
        """Send up to `batch_size` (or all) queued events. Strictly fail-open."""
        if not self._enabled or not self._endpoint:
            return 0
        async with self._flush_lock:
            limit = len(self._queue) if flush_all else (max_events if max_events is not None else self.settings.batch_size)
            batch = [self._queue.popleft() for _ in range(min(limit, len(self._queue)))]
            if not batch:
                return 0
            if self._http is None:
                self._http = aiohttp.ClientSession()
            sent = 0
            timeout = aiohttp.ClientTimeout(total=self.settings.timeout_seconds)
            headers = self._headers()
            for index, envelope in enumerate(batch):
                ok, abort = await self._post_one(self._http, envelope, headers, timeout)
                if ok:
                    sent += 1
                    self.sent_count += 1
                    continue
                self.failed_count += 1
                if abort:
                    self.failed_count += len(batch) - index - 1
                    break
            return sent

    async def close(self) -> None:
        self._stop_event.set()
        self._flush_event.set()
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except (asyncio.CancelledError, Exception):
                pass
            self._worker_task = None
        if self._enabled and self._queue:
            try:
                async with asyncio.timeout(min(self.settings.timeout_seconds, 2.0)):
                    await self.flush(flush_all=True)
            except Exception:
                pass
        if self._http is not None and not self._external_http:
            try:
                await self._http.close()
            except Exception:
                pass
            self._http = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "workspace": self.workspace,
            "queued": len(self._queue),
            "sent": self.sent_count,
            "dropped": self.dropped_count,
            "failed": self.failed_count,
        }
