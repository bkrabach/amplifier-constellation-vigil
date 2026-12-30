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
import ipaddress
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
from .oscompat import private_file_readable

log = logging.getLogger("vigil.telemetry")

_REDACTED = "[REDACTED]"
_MAX_STRING_CHARS = 2048
_MAX_REDACT_INPUT_CHARS = 4096
_MAX_DEPTH = 12
_MAX_SESSION_ID_BYTES = 180
_WARN_RATE_LIMIT_SECONDS = 60.0
_MAX_RETRIES = 3
_BASE_BACKOFF_SECONDS = 0.5
_MAX_BACKOFF_SECONDS = 30.0

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")

_SAFE_TOKEN_KEYS = frozenset({
    "input_tokens", "output_tokens", "total_tokens", "cached_tokens",
    "reasoning_tokens", "max_tokens", "token_count", "tokens",
    "prompt_tokens", "completion_tokens",
})
_SECRET_EXACT_KEYS = frozenset({
    "authorization", "proxy_authorization", "auth", "cookie", "set_cookie",
    "token", "secret", "secret_key", "secret_access_key", "password", "passwd",
    "passphrase", "pwd", "api_key", "apikey", "x_api_key", "access_token",
    "refresh_token", "id_token", "bearer", "credential", "credentials",
    "private_key", "client_secret",
})
_SECRET_KEY_SUFFIXES = (
    "_token", "_secret", "_secret_key", "_secret_access_key", "_password",
    "_passwd", "_passphrase", "_pwd", "_api_key", "_apikey", "_private_key",
    "_credential", "_credentials", "_authorization", "_auth",
)

_CRED_NAMES = (
    r"api[_-]?key|secret[_-]?access[_-]?key|secret[_-]?key|private[_-]?key|"
    r"password|passwd|passphrase|pwd|token|secret|credentials?|auth"
)
_CRED_KEY_RE = rf"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]*(?:{_CRED_NAMES})"
_URL_SCHEME_RE = r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]*://)"

_SECRET_TEXT_PATTERNS = (
    # PEM private key blocks (complete or truncated)
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), _REDACTED),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*$"), _REDACTED),
    # Authorization / Proxy-Authorization headers and standalone Bearer/Basic tokens
    (re.compile(r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*)(?:bearer|basic|token)\s+\S+"), rf"\1{_REDACTED}"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {_REDACTED}"),
    # Embedded URL credentials (scheme://user:pass@host, scheme://:pass@host, or unterminated non-port userinfo)
    (re.compile(rf"{_URL_SCHEME_RE}([^/\s:@]*:[^/\s@]+)@"), rf"\1{_REDACTED}@"),
    (re.compile(rf"{_URL_SCHEME_RE}(?:[^/\s:@\[\]]+:(?![0-9]{{1,5}}\Z)|:)[^/\s@]+\Z"), rf"\1{_REDACTED}"),
    # Query-string secrets (?token=..., &github_token=..., &openai_api_key=..., etc.)
    (re.compile(rf"(?i)([?&][A-Za-z0-9_-]*(?:{_CRED_NAMES})=)[^&\s#\"']+"), rf"\1{_REDACTED}"),
    # Quoted credential assignments (terminated or unterminated to end-of-text; linear O(n))
    (re.compile(rf"(?i)({_CRED_KEY_RE}['\"]?\s*[:=]\s*)(['\"])(?:\\[\s\S]|(?!\2)[^\\])*\2"), rf"\1\2{_REDACTED}\2"),
    (re.compile(rf"(?i)({_CRED_KEY_RE}['\"]?\s*[:=]\s*)(['\"])(?:\\[\s\S]|(?!\2)[^\\])*\\?\Z"), rf"\1\2{_REDACTED}"),
    # Unquoted credential assignments (DB_PASSWORD=..., api_key: ..., sessionToken=...)
    (re.compile(rf"(?i)({_CRED_KEY_RE}['\"]?\s*[:=]\s*)(?!\[REDACTED\])[^\s,;\"'&]+"), rf"\1{_REDACTED}"),
    # JWTs (header.payload.signature)
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), _REDACTED),
    # Provider/platform tokens with strict delimiters (no false positives on ordinary words)
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b"), _REDACTED),
    (re.compile(r"\bgh[opusr]_[A-Za-z0-9]{12,}\b"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"), _REDACTED),
    (re.compile(r"\b(?:xox[aboprs]-|xoxe[-.]|xapp-)[A-Za-z0-9._-]{10,}\b"), _REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), _REDACTED),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), _REDACTED),
)

# Constructs severed by the input cap or upstream ellipsis clip: redact to end of text.
_TRUNCATED_TAIL_PATTERNS = (
    (re.compile(rf"{_URL_SCHEME_RE}[^/\s:@\[\]]*:[^/\s@]*\Z"), rf"\1{_REDACTED}"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+\Z"), rf"\1 {_REDACTED}"),
    (re.compile(r"\b(?:eyJ|sk-|gh[opusr]_|github_pat_|xox[aboprs]-|xoxe[-.]|xapp-|AKIA|ASIA|AIza)[A-Za-z0-9._-]*\Z"), _REDACTED),
)


def _normalize_key(key: str) -> str:
    step = _CAMEL_RE.sub(r"\1_\2", key.strip())
    return step.lower().replace("-", "_")


def _is_secret_key(key: str) -> bool:
    norm = _normalize_key(key)
    if norm in _SAFE_TOKEN_KEYS:
        return False
    return norm in _SECRET_EXACT_KEYS or norm.endswith(_SECRET_KEY_SUFFIXES)


def _find_truncated_secret_prefix(buf: str, secret: str, end: int | None = None) -> int:
    """Return the earliest index where `buf[:end]` ends with a >=6-char strict prefix of `secret`, or -1."""
    limit = len(buf) if end is None else end
    if limit < 6 or len(secret) < 6:
        return -1
    head = secret[:6]
    pos = buf.find(head, max(0, limit - len(secret) + 1), limit)
    while pos != -1:
        if secret.startswith(buf[pos:limit]):
            return pos
        pos = buf.find(head, pos + 1, limit)
    return -1


def _redact_extra_secrets(text: str, out: str, extra_secrets: tuple[str, ...], *, truncated: bool) -> str:
    if not extra_secrets:
        return out
    if truncated:
        cut_at = _MAX_REDACT_INPUT_CHARS
        for secret in extra_secrets:
            if not secret or len(secret) < 6:
                continue
            w0 = max(0, _MAX_REDACT_INPUT_CHARS - len(secret) + 1)
            w1 = _MAX_REDACT_INPUT_CHARS + len(secret) - 1
            idx = text.find(secret, w0, w1)
            if idx != -1:
                cut_at = min(cut_at, idx)
            elif len(text) < w1:
                prefix_idx = _find_truncated_secret_prefix(text, secret, _MAX_REDACT_INPUT_CHARS)
                if prefix_idx != -1:
                    cut_at = min(cut_at, prefix_idx)
        if cut_at < _MAX_REDACT_INPUT_CHARS:
            out = out[:cut_at] + _REDACTED
    for secret in extra_secrets:
        if not secret or len(secret) < 6:
            continue
        if secret in out:
            out = out.replace(secret, _REDACTED)
        ellipsis = "\u2026" if out.endswith("\u2026") else ("..." if out.endswith("...") else "")
        if ellipsis:
            prefix_limit = len(out) - len(ellipsis)
            prefix_idx = _find_truncated_secret_prefix(out, secret, prefix_limit)
            if prefix_idx != -1:
                out = out[:prefix_idx] + _REDACTED + ellipsis
    return out


def _apply_truncated_tail_patterns(text: str) -> str:
    out = text
    for pattern, repl in _TRUNCATED_TAIL_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub credentials, auth headers, and embedded URL secrets from text."""
    truncated = len(text) > _MAX_REDACT_INPUT_CHARS
    out = text[:_MAX_REDACT_INPUT_CHARS] if truncated else text
    out = _redact_extra_secrets(text, out, extra_secrets, truncated=truncated)
    for pattern, repl in _SECRET_TEXT_PATTERNS:
        out = pattern.sub(repl, out)
    if truncated:
        out = _apply_truncated_tail_patterns(out)
    ellipsis = "\u2026" if out.endswith("\u2026") else ("..." if out.endswith("...") else "")
    if ellipsis:
        out = _apply_truncated_tail_patterns(out[: -len(ellipsis)]) + ellipsis
    if len(out) > _MAX_STRING_CHARS:
        return out[:_MAX_STRING_CHARS] + "..."
    return out + "..." if truncated else out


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


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    low = host.strip().lower().rstrip(".")
    if low == "localhost" or low.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def normalize_events_endpoint(endpoint: str) -> str | None:
    """Validate and normalize a Context Intelligence base or `/events` URL."""
    raw = (endpoint or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        _ = parts.port  # validate numeric port in [0, 65535]
    except ValueError:
        return None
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
        return config.secret(token_file)
    path = Path(token_file).expanduser()
    if not private_file_readable(path):
        log.warning("Context Intelligence telemetry token_file is missing or not private (expected owner-only regular file)")
        return None
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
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
        elif self._enabled and self._token and self._endpoint:
            try:
                parts = urlsplit(self._endpoint)
            except ValueError:
                parts = None
            if parts is None or (parts.scheme == "http" and not _is_loopback_host(parts.hostname)):
                self._enabled = False
                self._endpoint = None
                log.warning(
                    "Context Intelligence telemetry disabled: refusing to send bearer token over plain HTTP to non-loopback host"
                )

        slug = re.sub(r"[^a-z0-9_-]+", "-", agent_name.lower()).strip("-_") or "agent"
        self.workspace = settings.source_name.strip() or f"vigil-{slug}"
        source_slug = re.sub(r"[^a-z0-9_-]+", "-", self.workspace.lower()).strip("-_") or "vigil"
        self._session_prefix = source_slug if slug in source_slug.split("-") else f"{source_slug}-{slug}"
        self._default_session_id = safe_session_id(f"{self._session_prefix}-daemon")

        self._queue: deque[dict[str, Any]] = deque(maxlen=max(1, int(settings.max_queue_size)))
        self._retry_counts: dict[str, int] = {}
        self._flush_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()

        self.enqueued_count = 0
        self.sent_count = 0
        self.dropped_count = 0
        self.failed_count = 0
        self._consecutive_failures = 0
        self._backoff_until = 0.0
        self._last_warn_at: dict[str, float] = {}

    @classmethod
    def from_config(cls, config: Config) -> ContextIntelligenceForwarder:
        try:
            settings = config.context_intelligence_telemetry()
            token = _resolve_token(config, settings) if settings.enabled else None
            return cls(settings, agent_name=config.agent_name, token=token)
        except Exception as error:
            log.warning("Context Intelligence telemetry disabled: configuration error (%s)", type(error).__name__)
            return cls(ContextIntelligenceTelemetryConfig(enabled=False), agent_name=getattr(config, "agent_name", "Agent"))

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

    def synthetic_session_id(self, suffix: str) -> str:
        """Return an agent/source-scoped synthetic session ID to prevent cross-agent collisions."""
        return safe_session_id(f"{self._session_prefix}-{suffix}", fallback=self._default_session_id)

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
                evicted = self._queue[0]
                self._retry_counts.pop(evicted.get("idempotency_key", ""), None)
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
        return self.emit("vigil:monitor_tick", payload, session_id=self.synthetic_session_id(f"monitor-{monitor}"))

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
            remaining_backoff = self._backoff_until - time.monotonic()
            if remaining_backoff > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=remaining_backoff)
                    break
                except TimeoutError:
                    pass
            try:
                await asyncio.wait_for(self._flush_event.wait(), timeout=self.settings.flush_interval_seconds)
            except TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            self._flush_event.clear()
            if self._queue:
                try:
                    await self.flush()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._warn_rate_limited(
                        "worker_flush_error",
                        "Context Intelligence telemetry worker flush error (%s)",
                        type(error).__name__,
                    )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _requeue_front(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        if self._queue.maxlen is not None:
            available = max(0, self._queue.maxlen - len(self._queue))
            if len(items) > available:
                overflow = len(items) - available
                for dropped_env in items[:overflow]:
                    self._retry_counts.pop(dropped_env.get("idempotency_key", ""), None)
                self.dropped_count += overflow
                items = items[overflow:]
        if items:
            self._queue.extendleft(reversed(items))

    async def _post_one(
        self, http: aiohttp.ClientSession, envelope: dict[str, Any], headers: dict[str, str], timeout: aiohttp.ClientTimeout
    ) -> str:
        """Return 'ok' | 'transient' | 'auth' | 'permanent'. Strictly fail-open on HTTP/network errors."""
        assert self._endpoint is not None
        try:
            async with http.post(self._endpoint, json=envelope, headers=headers, timeout=timeout, allow_redirects=False) as resp:
                if resp.status < 300:
                    return "ok"
                self._warn_rate_limited(f"http_{resp.status}", "Context Intelligence telemetry delivery failed (HTTP %d)", resp.status)
                if resp.status in (401, 403):
                    return "auth"
                if resp.status == 429 or resp.status >= 500:
                    return "transient"
                return "permanent"
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._warn_rate_limited(f"err_{type(error).__name__}", "Context Intelligence telemetry delivery error (%s)", type(error).__name__)
            return "transient"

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
                key = envelope.get("idempotency_key", "")
                try:
                    outcome = await self._post_one(self._http, envelope, headers, timeout)
                except asyncio.CancelledError:
                    self._requeue_front(batch[index:])
                    raise
                if outcome == "ok":
                    sent += 1
                    self.sent_count += 1
                    self._consecutive_failures = 0
                    self._backoff_until = 0.0
                    self._retry_counts.pop(key, None)
                    continue
                self.failed_count += 1
                if outcome == "permanent":
                    self._retry_counts.pop(key, None)
                    continue
                self._consecutive_failures += 1
                delay = min(_MAX_BACKOFF_SECONDS, _BASE_BACKOFF_SECONDS * (2 ** min(self._consecutive_failures - 1, 6)))
                self._backoff_until = time.monotonic() + delay
                if outcome == "transient":
                    attempts = self._retry_counts.get(key, 0) + 1
                    if attempts < _MAX_RETRIES:
                        self._retry_counts[key] = attempts
                        self._requeue_front(batch[index:])
                    else:
                        self._retry_counts.pop(key, None)
                        self.dropped_count += 1
                        self._requeue_front(batch[index + 1 :])
                else:
                    # Auth failure: drop failed item, keep unsent items for potential recovery after backoff.
                    self._retry_counts.pop(key, None)
                    self.dropped_count += 1
                    self._requeue_front(batch[index + 1 :])
                break
            return sent

    @staticmethod
    async def _cancel_task(task: asyncio.Task[None]) -> None:
        if task.done():
            return
        task.cancel()
        try:
            await task
        except BaseException:
            pass

    async def _stop_worker(self, drain_budget: float) -> None:
        task = self._worker_task
        self._worker_task = None
        if task is None:
            return
        try:
            async with asyncio.timeout(drain_budget):
                await task
        except TimeoutError:
            await self._cancel_task(task)
        except asyncio.CancelledError:
            await self._cancel_task(task)
            raise
        except Exception:
            pass

    async def close(self) -> None:
        self._stop_event.set()
        self._flush_event.set()
        drain_budget = min(max(self.settings.timeout_seconds, 0.2), 2.0)
        try:
            await self._stop_worker(drain_budget)
            if self._enabled and self._queue:
                try:
                    async with asyncio.timeout(drain_budget):
                        await self.flush(flush_all=True)
                except (TimeoutError, Exception):
                    pass
        finally:
            if self._queue:
                self.dropped_count += len(self._queue)
                self._queue.clear()
                self._retry_counts.clear()
            if self._http is not None and not self._external_http:
                http = self._http
                self._http = None
                try:
                    await http.close()
                except Exception:
                    pass

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "workspace": self.workspace,
            "queued": len(self._queue),
            "sent": self.sent_count,
            "dropped": self.dropped_count,
            "failed": self.failed_count,
        }
