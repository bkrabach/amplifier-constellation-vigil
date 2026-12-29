"""Typed decisions: fast, non-generative answers to closed questions.

A decision model takes some state and a set of typed questions and scores only the
supplied options in one pass. It writes no text, so its answer can steer control flow
without ever becoming a command. Vigil asks several questions per request and uses
the answers for reflexes around the main model: how hard to think, whether memory is
worth reading, which journal entries are worth consolidating, whether unattended work
is really finished.

Unifies onto the `amplifier-lib-decisions` portable contract (`DecisionRequest`,
`DecisionResult`, `Answer`, redacted `decision:request` / `decision:response`
lifecycle hooks, and `SystemOneBackend` when `amplifier-lib-decisions` is installed),
with a contract-identical lightweight built-in fallback when the optional package is
not installed.

Two wire formats cover every provider the Constellation runtime supports:

- ``system_one``: TypeSafe Jev, Microsoft Decision, H2O Lightning, local SystemOne
  servers (``POST .../v1/systemone``).
- ``openai_decisions``: the OpenAI Decisions API (``POST /v1/decisions``).

Answers are advisory. Every caller has a rule-based default for when no backend
answers in time, and no answer here ever grants a permission.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import aiohttp

from .config import Config, DecisionBackend
from .store import Store

try:
    from amplifier_decisions import contracts as _lib_contracts
    from amplifier_decisions import runtime as _lib_runtime

    HAS_LIB_DECISIONS = True
except ImportError:
    _lib_contracts = None
    _lib_runtime = None
    HAS_LIB_DECISIONS = False

QuestionKind = Literal["predicate", "choice", "score", "box"]
AnswerStatus = Literal["answered", "refused", "unavailable", "invalid", "abstained"]

_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

if HAS_LIB_DECISIONS:
    ContractQuestion = _lib_contracts.Question
    ContractAnswer = _lib_contracts.Answer
    DecisionRequest = _lib_contracts.DecisionRequest
    DecisionResult = _lib_contracts.DecisionResult
    DecisionFailure = _lib_runtime.DecisionFailure
else:

    @dataclass(frozen=True)
    class ContractQuestion:  # type: ignore[no-redef]
        name: str
        kind: QuestionKind
        instructions: str
        choices: dict[str, str] = field(default_factory=dict)
        levels: tuple[str, ...] = ()

    @dataclass(frozen=True)
    class DecisionRequest:  # type: ignore[no-redef]
        state: str | dict | list
        questions: tuple[ContractQuestion, ...]
        timeout_seconds: float = 10.0
        images: tuple[Any, ...] = ()
        allow_external_state: bool = False

    @dataclass(frozen=True)
    class ContractAnswer:  # type: ignore[no-redef]
        name: str
        kind: str
        status: AnswerStatus
        value: Any = None
        probabilities: dict[str, float] = field(default_factory=dict)
        confidence: float | None = None
        reason: str | None = None

    @dataclass(frozen=True)
    class DecisionResult:  # type: ignore[no-redef]
        backend: str
        requested_model: str
        reported_model: str | None
        answers: dict[str, ContractAnswer]
        elapsed_ms: float
        usage: dict[str, int] = field(default_factory=dict)
        request_id: str | None = None
        checkpoint: str | None = None
        cost: dict[str, Any] = field(default_factory=dict)

    class DecisionFailure(Exception):  # type: ignore[no-redef]
        """A redacted local outcome; never a provider response or credential."""

        def __init__(self, status: str, reason: str):
            super().__init__(f"{status}:{reason}")
            self.status, self.reason = status, reason


@dataclass
class Question:
    name: str
    kind: str  # "predicate" | "choice" | "score"
    instructions: str
    choices: dict[str, str] | None = None  # value -> description
    levels: list[str] | None = None

    def to_contract(self) -> ContractQuestion:
        return ContractQuestion(
            name=self.name, kind=self.kind, instructions=self.instructions,  # type: ignore[arg-type]
            choices=dict(self.choices or {}), levels=tuple(self.levels or ()),
        )


@dataclass
class Answer:
    name: str
    kind: str
    value: Any = None  # probability | chosen value | score
    probabilities: dict[str, float] | None = None
    refused: bool = False
    status: str | None = None
    reported_confidence: float | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status is None:
            self.status = "refused" if self.refused else "answered"
        elif self.status == "refused":
            self.refused = True

    @classmethod
    def from_contract(cls, answer: ContractAnswer) -> Answer:
        return cls(
            name=answer.name, kind=answer.kind, value=answer.value,
            probabilities=dict(answer.probabilities) if answer.probabilities else None,
            refused=(answer.status == "refused"), status=answer.status,
            reported_confidence=answer.confidence, reason=answer.reason,
        )

    @property
    def confidence(self) -> float:
        """Probability mass behind the reported answer.

        For choices, prefers `probabilities[value]` (preserving calibrated probability
        mass semantics) and falls back to `reported_confidence` only when probability
        mass is absent.
        """
        if self.refused or self.status != "answered":
            return 0.0
        if self.kind == "predicate":
            p = float(self.value or 0.0)
            return max(p, 1.0 - p)
        if self.kind == "choice":
            if self.probabilities and self.value in self.probabilities:
                return float(self.probabilities[self.value])
            if self.reported_confidence is not None:
                return float(self.reported_confidence)
            return 0.0
        if self.reported_confidence is not None:
            return float(self.reported_confidence)
        return 0.0


def predicate(name: str, instructions: str) -> Question:
    return Question(name, "predicate", instructions)


def choice(name: str, instructions: str, choices: dict[str, str]) -> Question:
    return Question(name, "choice", instructions, choices=choices)


def _probability(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("probability invalid")
    p = float(value)
    if not math.isfinite(p) or not 0.0 <= p <= 1.0:
        raise ValueError("probability out of range")
    return p


def _optional_probability(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return _probability(value)
    except (TypeError, ValueError):
        return None


def _finite_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("number invalid")
    n = float(value)
    if not math.isfinite(n):
        raise ValueError("number non-finite")
    return n


def _extract_usage(payload: Any) -> dict[str, int]:
    raw = payload.get("usage", {}) if isinstance(payload, dict) else {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in {"input_tokens", "output_tokens", "total_tokens"} and type(v) is int and v >= 0}


def _wire(backend: DecisionBackend, state: Any, questions: list[Question]) -> dict[str, Any]:
    if backend.provider == "openai_decisions":
        items = []
        for q in questions:
            if q.kind == "predicate":
                items.append({"type": "predicate", "name": q.name, "instructions": q.instructions})
            elif q.kind == "choice":
                items.append({"type": "choice", "name": q.name, "instructions": q.instructions,
                              "choices": [{"value": v, "description": d} for v, d in (q.choices or {}).items()]})
            else:
                items.append({"type": "score", "name": q.name, "instructions": q.instructions,
                              "levels": [{"label": level} for level in q.levels or []]})
        payload = state if isinstance(state, str) else [{"role": "user", "content": [{"type": "input_json", "data": state}]}]
        return {"model": backend.model, "input": payload, "questions": items}
    named: dict[str, Any] = {}
    for q in questions:
        if q.kind == "predicate":
            named[q.name] = {"type": "noul", "instructions": q.instructions}
        elif q.kind == "choice":
            named[q.name] = {"type": "choice", "instructions": q.instructions, "criteria": dict(q.choices or {})}
        else:
            named[q.name] = {"type": "score", "instructions": q.instructions, "criteria": list(q.levels or [])}
    return {"model": backend.model, "state": state, "questions": named}


def _coerce_probabilities_map(raw: Any) -> tuple[Any, bool]:
    """Coerce legacy list-shaped or numeric-string probabilities into float dicts."""
    if isinstance(raw, list):
        coerced: dict[str, float] = {}
        for item in raw:
            if not isinstance(item, dict) or "value" not in item or "probability" not in item:
                return raw, False
            try:
                coerced[str(item["value"])] = _probability(item["probability"])
            except (TypeError, ValueError):
                return raw, False
        return coerced, True
    if isinstance(raw, dict):
        changed = False
        coerced_dict: dict[str, Any] = {}
        for key, val in raw.items():
            if isinstance(val, str):
                try:
                    coerced_dict[str(key)] = _probability(val)
                    changed = True
                except (TypeError, ValueError):
                    coerced_dict[str(key)] = val
            else:
                coerced_dict[str(key)] = val
        return (coerced_dict, True) if changed else (raw, False)
    return raw, False


def _normalize_system_one_payload(
    questions: tuple[ContractQuestion, ...], payload: Any,
) -> tuple[Any, set[str]]:
    """Normalize legacy-shaped SystemOne response rows for strict codec parity.

    Handles:
    - Omitted `type` on legacy rows that contain the expected value key (`noul`/`choice`/`score`).
    - Numeric-string probabilities, `noul`, `score`, and `confidence`.
    - List-shaped `probabilities` (`[{"value": ..., "probability": ...}]`).
    - Absent, malformed, or out-of-range `confidence` (treated as absent rather than invalid,
      filling a temporary float for `SystemOneCodec` and recording the name in `synthesized` so
      `ContractAnswer.confidence` is restored to `None`).
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        return payload, set()
    q_map = {q.name: q for q in questions}
    answers = dict(payload["answers"])
    synthesized: set[str] = set()
    changed = False
    for name, row in list(answers.items()):
        q = q_map.get(name)
        if not q or not isinstance(row, dict) or row.get("type") == "refusal":
            continue
        new_row = dict(row)
        row_changed = False
        expected = "noul" if q.kind == "predicate" else q.kind
        if new_row.get("type") is None and expected in new_row:
            new_row["type"] = expected
            row_changed = True
        if q.kind == "predicate":
            if isinstance(new_row.get("noul"), str):
                try:
                    new_row["noul"] = _probability(new_row["noul"])
                    row_changed = True
                except (TypeError, ValueError):
                    pass
        elif q.kind in ("choice", "score"):
            probs, probs_changed = _coerce_probabilities_map(new_row.get("probabilities"))
            if probs_changed:
                new_row["probabilities"] = probs
                row_changed = True
            if q.kind == "score" and isinstance(new_row.get("score"), str):
                try:
                    new_row["score"] = _finite_number(new_row["score"])
                    row_changed = True
                except (TypeError, ValueError):
                    pass
            raw_conf = new_row.get("confidence")
            valid_conf = _optional_probability(raw_conf)
            if valid_conf is not None:
                if type(raw_conf) is not float or raw_conf != valid_conf:
                    new_row["confidence"] = valid_conf
                    row_changed = True
            else:
                fallback_conf = 0.0
                if isinstance(probs, dict) and probs:
                    chosen = new_row.get("choice")
                    cand = probs.get(chosen) if q.kind == "choice" and isinstance(chosen, str) else max(
                        (v for v in probs.values() if isinstance(v, (int, float)) and not isinstance(v, bool)),
                        default=None,
                    )
                    if (parsed_cand := _optional_probability(cand)) is not None:
                        fallback_conf = parsed_cand
                new_row["confidence"] = fallback_conf
                synthesized.add(name)
                row_changed = True
        if row_changed:
            answers[name] = new_row
            changed = True
    return ({**payload, "answers": answers} if changed else payload), synthesized


def _strip_synthesized_confidence(result: DecisionResult, synthesized: set[str]) -> DecisionResult:
    if not synthesized:
        return result
    updated: dict[str, ContractAnswer] = {}
    changed = False
    for name, ans in result.answers.items():
        if name in synthesized and ans.status == "answered" and ans.confidence is not None:
            updated[name] = dataclasses.replace(ans, confidence=None)
            changed = True
        else:
            updated[name] = ans
    return dataclasses.replace(result, answers=updated) if changed else result


def _parse_probabilities(raw: Any) -> dict[str, float]:
    if isinstance(raw, list):
        return {str(p["value"]): _probability(p["probability"]) for p in raw}
    if isinstance(raw, dict):
        return {str(k): _probability(v) for k, v in raw.items()}
    return {}


def _parse_single_answer(provider: str, q: ContractQuestion, row: Any) -> ContractAnswer:
    if not isinstance(row, dict):
        raise ValueError(f"answer for {q.name} missing")
    if row.get("type") == "refusal":
        return ContractAnswer(q.name, q.kind, "refused", reason="provider_refusal")
    if provider != "openai_decisions":
        expected = "noul" if q.kind == "predicate" else q.kind
        if row.get("type") != expected:
            raise ValueError("answer_type")
        if q.kind == "predicate":
            return ContractAnswer(q.name, "predicate", "answered", _probability(row["noul"]))
        raw_probs = row.get("probabilities")
        if not isinstance(raw_probs, dict):
            raise ValueError("probability_shape")
        probs = {str(k): _probability(v) for k, v in raw_probs.items()}
        keys = set(q.choices) if q.kind == "choice" else {str(i) for i in range(len(q.levels))}
        if set(probs) != keys or abs(sum(probs.values()) - 1.0) > 0.001:
            raise ValueError("probability_distribution")
        conf = _optional_probability(row.get("confidence"))
        if q.kind == "choice":
            chosen = row.get("choice")
            if not isinstance(chosen, str) or chosen not in keys or probs[chosen] < max(probs.values()) - 1e-6:
                raise ValueError(f"{q.name}: invalid choice")
            return ContractAnswer(q.name, "choice", "answered", chosen, probs, conf)
        val = _finite_number(row["score"])
        if not 0.0 <= val <= len(q.levels) - 1 or abs(val - sum(int(k) * p for k, p in probs.items())) > 0.001:
            raise ValueError(f"{q.name}: inconsistent score")
        return ContractAnswer(q.name, "score", "answered", val, probs, conf)
    if q.kind == "predicate":
        return ContractAnswer(q.name, "predicate", "answered", _probability(row["probability"]))
    probs = _parse_probabilities(row.get("probabilities"))
    conf = _optional_probability(row.get("confidence"))
    if q.kind == "choice":
        chosen = row.get("choice")
        if not isinstance(chosen, str) or chosen not in q.choices:
            raise ValueError(f"{q.name}: unknown option")
        return ContractAnswer(q.name, "choice", "answered", chosen, probs, conf)
    return ContractAnswer(q.name, "score", "answered", _finite_number(row["score"]), probs, conf)


def _normalize(backend: DecisionBackend, questions: list[Question], body: dict[str, Any]) -> dict[str, Answer]:
    contract_qs = tuple(q.to_contract() for q in questions)
    synthesized: set[str] = set()
    if backend.provider != "openai_decisions":
        body, synthesized = _normalize_system_one_payload(contract_qs, body)
    raw = body.get("answers")
    if backend.provider == "openai_decisions":
        if not isinstance(raw, list):
            raise ValueError("answers missing")
        by_name = {a.get("name"): a for a in raw if isinstance(a, dict)}
    else:
        if not isinstance(raw, dict):
            raise ValueError("answers missing")
        by_name = raw
    out: dict[str, Answer] = {}
    for q in contract_qs:
        ans = _parse_single_answer(backend.provider, q, by_name.get(q.name))
        if q.name in synthesized and ans.status == "answered":
            ans = dataclasses.replace(ans, confidence=None)
        out[q.name] = Answer.from_contract(ans)
    return out


class _HookAction:
    def __init__(self, action: str = "continue"):
        self.action = action


class _HookDispatcher:
    def __init__(self, emit_fn: Callable[[str, dict[str, Any]], Any]):
        self._emit_fn = emit_fn

    async def emit(self, event_name: str, payload: dict[str, Any]) -> _HookAction:
        outcome = self._emit_fn(event_name, payload)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if isinstance(outcome, _HookAction):
            return outcome
        return _HookAction(outcome) if isinstance(outcome, str) else _HookAction("continue")


class _CoordinatorBridge:
    """Minimal duck-typed coordinator matching `amplifier_decisions.runtime.SystemOneBackend`."""

    def __init__(self, emit_fn: Callable[[str, dict[str, Any]], Any]):
        self.hooks = _HookDispatcher(emit_fn)

    async def process_hook_result(self, result: Any, _event: str, _provider: str) -> _HookAction:
        return result if isinstance(result, _HookAction) else _HookAction("continue")


def _summarize_answers(answers: dict[str, ContractAnswer]) -> dict[str, dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for name, ans in answers.items():
        entry: dict[str, Any] = {"kind": ans.kind, "status": ans.status}
        if ans.status == "answered":
            entry["value"] = ans.value
            vigil_ans = Answer.from_contract(ans)
            entry["confidence"] = round(vigil_ans.confidence, 6)
            if vigil_ans.reported_confidence is not None:
                entry["reported_confidence"] = round(vigil_ans.reported_confidence, 6)
        elif ans.reason:
            entry["reason"] = ans.reason
        summary[name] = entry
    return summary


def _result_failure_reason(result: DecisionResult) -> str | None:
    for ans in result.answers.values():
        if ans.status in ("unavailable", "invalid"):
            return ans.reason or ans.status
    return None


class Decider:
    """Asks configured decision backends in order using the `amplifier-lib-decisions` contract."""

    def __init__(
        self,
        config: Config,
        store: Store | None = None,
        *,
        telemetry: Any = None,
        on_event: Callable[[str, dict[str, Any]], Any] | None = None,
    ):
        self.config = config
        self.store = store
        self.telemetry = telemetry
        self.on_event = on_event
        self.backends = config.decision_backends()
        self._http: aiohttp.ClientSession | None = None
        #: A backend that just failed is skipped for a short while so a provider outage
        #: costs one timeout, not one per turn.
        self._cooldown: dict[str, float] = {}

    @property
    def available(self) -> bool:
        return bool(self.backends)

    async def close(self) -> None:
        if self._http:
            await self._http.close()
            self._http = None

    def _coordinator(self, purpose: str, backend: DecisionBackend) -> _CoordinatorBridge | None:
        if self.on_event is None:
            return None
        on_event = self.on_event

        def emit_hook(event_name: str, payload: dict[str, Any]) -> Any:
            enriched = {"purpose": purpose, "backend": backend.name, "provider_kind": backend.provider, **payload}
            enriched.setdefault("checkpoint", backend.checkpoint)
            return on_event(event_name, enriched)

        return _CoordinatorBridge(emit_hook)

    def _auth_headers(self, backend: DecisionBackend) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if backend.auth != "none":
            key = self.config.secret(backend.secret)
            if not key:
                raise DecisionFailure("unavailable", "missing_secret")
            headers["api-key" if backend.auth == "api-key" else "Authorization"] = key if backend.auth == "api-key" else f"Bearer {key}"
        return headers

    async def _post_json(self, backend: DecisionBackend, body_bytes: bytes, timeout_seconds: float) -> tuple[dict[str, Any], str | None]:
        if self._http is None:
            self._http = aiohttp.ClientSession()
        headers = self._auth_headers(backend)
        try:
            async with self._http.post(
                backend.endpoint, data=body_bytes, headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise DecisionFailure("invalid" if response.status in {400, 413, 415, 422} else "unavailable", f"http_{response.status}")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > _MAX_RESPONSE_BYTES:
                        raise DecisionFailure("invalid", "response_limit")
                    chunks.append(chunk)
                request_id = response.headers.get("x-request-id") or response.headers.get("apim-request-id")
        except DecisionFailure:
            raise
        except TimeoutError:
            raise DecisionFailure("unavailable", "timeout")
        except (aiohttp.ClientError, OSError):
            raise DecisionFailure("unavailable", "transport_error")
        try:
            parsed = json.loads(b"".join(chunks))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise DecisionFailure("invalid", "response_shape")
        if not isinstance(parsed, dict):
            raise DecisionFailure("invalid", "response_shape")
        return parsed, request_id

    async def _run_system_one(self, purpose: str, backend: DecisionBackend, request: DecisionRequest) -> DecisionResult:
        coordinator = self._coordinator(purpose, backend)
        if HAS_LIB_DECISIONS and _lib_runtime is not None:
            synthesized: set[str] = set()

            async def send(content: bytes, timeout_seconds: float) -> tuple[dict[str, Any], str | None]:
                nonlocal synthesized
                payload, request_id = await self._post_json(backend, content, timeout_seconds)
                normalized, synthesized = _normalize_system_one_payload(request.questions, payload)
                return normalized, request_id

            lib_backend = _lib_runtime.SystemOneBackend(
                backend.name, backend.model, send, coordinator=coordinator, checkpoint=backend.checkpoint,
            )
            try:
                result = await lib_backend.decide(request)
                return _strip_synthesized_confidence(result, synthesized)
            finally:
                await lib_backend.close()
        return await self._run_local_backend(backend, request, coordinator)

    async def _run_local_backend(
        self, backend: DecisionBackend, request: DecisionRequest, coordinator: _CoordinatorBridge | None,
    ) -> DecisionResult:
        if not isinstance(backend.model, str) or not backend.model.strip():
            raise ValueError("An explicit decision model is required")
        started = time.monotonic()

        def make_result(answers: dict[str, ContractAnswer], payload: dict[str, Any] | None = None, request_id: str | None = None) -> DecisionResult:
            payload = payload or {}
            reported = payload.get("model")
            return DecisionResult(
                backend=backend.name, requested_model=backend.model,
                reported_model=reported if isinstance(reported, str) else None,
                answers=answers, elapsed_ms=round((time.monotonic() - started) * 1000, 3),
                usage=_extract_usage(payload), request_id=request_id,
                checkpoint=backend.checkpoint if payload else None, cost={},
            )

        def fail(status: AnswerStatus, reason: str) -> DecisionResult:
            return make_result({q.name: ContractAnswer(q.name, q.kind, status, reason=reason) for q in request.questions})

        if (
            request.allow_external_state is not True
            or not request.questions
            or not isinstance(request.state, (str, dict, list))
            or isinstance(request.timeout_seconds, bool)
            or not isinstance(request.timeout_seconds, (int, float))
            or not math.isfinite(request.timeout_seconds)
            or not 0.01 <= request.timeout_seconds <= 120
        ):
            return fail("invalid", "invalid_or_unsupported_request")

        vigil_qs = [Question(q.name, q.kind, q.instructions, dict(q.choices) or None, list(q.levels) or None) for q in request.questions]
        try:
            wire_bytes = json.dumps(_wire(backend, request.state, vigil_qs), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            return fail("invalid", "invalid_or_unsupported_request")

        if coordinator is not None:
            check = await coordinator.hooks.emit("decision:request", {
                "provider": backend.name, "model": backend.model, "questions": len(request.questions),
            })
            check = await coordinator.process_hook_result(check, "decision:request", backend.name)
            if check.action == "deny":
                return fail("unavailable", "host_denied")

        synthesized: set[str] = set()
        try:
            async with asyncio.timeout(request.timeout_seconds):
                payload, request_id = await self._post_json(backend, wire_bytes, request.timeout_seconds)
            if backend.provider != "openai_decisions":
                payload, synthesized = _normalize_system_one_payload(request.questions, payload)
                rows = payload.get("answers")
                if not isinstance(rows, dict) or set(rows) - {q.name for q in request.questions}:
                    raise DecisionFailure("invalid", "answer_envelope")
                by_name: dict[str, Any] = rows
            else:
                rows = payload.get("answers")
                if not isinstance(rows, list):
                    raise DecisionFailure("invalid", "answer_envelope")
                by_name = {a.get("name"): a for a in rows if isinstance(a, dict)}
            parsed_answers: dict[str, ContractAnswer] = {}
            for q in request.questions:
                try:
                    parsed_answers[q.name] = _parse_single_answer(backend.provider, q, by_name.get(q.name))
                except (KeyError, TypeError, ValueError):
                    parsed_answers[q.name] = ContractAnswer(q.name, q.kind, "invalid", reason="invalid_answer")
            value = _strip_synthesized_confidence(make_result(parsed_answers, payload, request_id), synthesized)
        except TimeoutError:
            value = fail("unavailable", "timeout")
        except DecisionFailure as exc:
            value = fail("invalid" if exc.status == "invalid" else "unavailable", exc.reason)
        except (ValueError, TypeError, RecursionError):
            value = fail("invalid", "response_shape")

        if coordinator is not None:
            await coordinator.hooks.emit("decision:response", {
                "provider": backend.name, "model": value.reported_model,
                "usage": value.usage, "request_id": value.request_id, "elapsed_ms": value.elapsed_ms,
                "statuses": {k: v.status for k, v in value.answers.items()}, "checkpoint": value.checkpoint, "cost": value.cost,
            })
        return value

    def _record_outcome(
        self, purpose: str, backend: DecisionBackend, result: DecisionResult, failure_reason: str | None, session_id: str | None,
    ) -> None:
        elapsed_int = int(round(result.elapsed_ms))
        ok = failure_reason is None
        vigil_answers = {n: Answer.from_contract(a) for n, a in result.answers.items()} if ok else None
        self._log(purpose, backend.name, elapsed_int, ok, vigil_answers, None if ok else failure_reason[:120])
        if self.telemetry is not None:
            try:
                self.telemetry.emit_decision(
                    reflex=purpose, backend=backend.name, provider=backend.provider,
                    requested_model=result.requested_model, reported_model=result.reported_model,
                    checkpoint=result.checkpoint, elapsed_ms=result.elapsed_ms,
                    status="answered" if ok else "error", answers=_summarize_answers(result.answers),
                    request_id=result.request_id, usage=result.usage,
                    error_kind=failure_reason, session_id=session_id,
                )
            except Exception:
                pass

    async def decide(
        self, purpose: str, request: DecisionRequest, *, session_id: str | None = None, _per_backend_timeout: bool = False,
    ) -> DecisionResult | None:
        """Execute a portable `DecisionRequest` across configured backends in order.

        Strictly fail-open: backend configuration errors, recursion/serialization errors,
        or transport errors never raise out of `decide()` and instead log, cool down the
        failing backend, and fall through to the next backend or caller rules.
        """
        if not self.backends or not request.questions or request.allow_external_state is not True:
            return None
        for backend in self.backends:
            if self._cooldown.get(backend.name, 0.0) > time.monotonic():
                continue
            started = time.monotonic()
            try:
                effective_timeout = backend.timeout_seconds if _per_backend_timeout else (request.timeout_seconds or backend.timeout_seconds)
                bound = DecisionRequest(
                    state=request.state, questions=request.questions, timeout_seconds=float(effective_timeout),
                    images=request.images, allow_external_state=request.allow_external_state,
                )
                if backend.provider == "openai_decisions":
                    result = await self._run_local_backend(backend, bound, self._coordinator(purpose, backend))
                else:
                    result = await self._run_system_one(purpose, backend, bound)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                elapsed_ms = round((time.monotonic() - started) * 1000, 3)
                reason = f"backend_error:{type(error).__name__}"
                result = DecisionResult(
                    backend=backend.name, requested_model=backend.model, reported_model=None,
                    answers={q.name: ContractAnswer(q.name, q.kind, "unavailable", reason=reason) for q in request.questions},
                    elapsed_ms=elapsed_ms, usage={}, request_id=None, checkpoint=None, cost={},
                )
            failure_reason = _result_failure_reason(result)
            self._record_outcome(purpose, backend, result, failure_reason, session_id)
            if failure_reason is None:
                return result
            self._cooldown[backend.name] = time.monotonic() + 60.0
        return None

    async def ask(
        self, purpose: str, state: Any, questions: list[Question], timeout: float | None = None, *, session_id: str | None = None,
    ) -> dict[str, Answer] | None:
        """Return answers by question name, or None when no backend could answer."""
        if not self.backends or not questions:
            return None
        request = DecisionRequest(
            state=state, questions=tuple(q.to_contract() for q in questions),
            timeout_seconds=float(timeout if timeout is not None else self.backends[0].timeout_seconds),
            allow_external_state=True,
        )
        result = await self.decide(purpose, request, session_id=session_id, _per_backend_timeout=(timeout is None))
        return None if result is None else {name: Answer.from_contract(ans) for name, ans in result.answers.items()}

    def _log(self, purpose: str, backend: str, ms: int, ok: bool, answers: dict[str, Answer] | None, error: str | None) -> None:
        if not self.store:
            return
        compact = {n: {"v": a.value, "p": a.probabilities, "refused": a.refused} for n, a in answers.items()} if answers else None
        self.store.log_decision(purpose, backend, ms, ok, compact, error)


# ---- the questions Vigil asks ----------------------------------------------------------

EFFORT = choice(
    "effort",
    "How much reasoning does the agent need to respond well to the latest message?",
    {
        "low": "A greeting, thanks, small talk, an acknowledgement, or a simple question answerable in a sentence or two.",
        "medium": "An ordinary question or request that needs some thought, a lookup, or a few tool calls.",
        "high": "A hard or open-ended task: building or debugging something, research, analysis, planning, or long multi-step work.",
    },
)
RECALL = predicate(
    "recall",
    "Responding well to the latest message depends on something the agent may have learned earlier and elsewhere: a past "
    "conversation, a decision, a commitment, a preference, or what someone was working on.",
)


def triage_questions() -> list[Question]:
    return [EFFORT, RECALL]


def salience_questions(count: int) -> list[Question]:
    return [
        predicate(
            f"e{index}",
            f"Entry {index} in the list contains something worth remembering for weeks: a durable fact about a person or project, "
            "a stated preference, a decision, a commitment, or a lesson. Small talk and one-off answers are not worth remembering.",
        )
        for index in range(count)
    ]


FINISHED = choice(
    "finished",
    "The agent was given a goal to complete on its own. Judge its final report against that goal.",
    {
        "done": "The report shows the goal was completed, or completed as far as is possible.",
        "continue": "Work the agent could still do on its own remains: it announced a next step, offered to continue, or listed remaining items.",
        "blocked": "The agent cannot proceed without a person: it needs a decision, an approval, access, or information only a person has.",
    },
)


GAME_TALK = choice(
    "route",
    "The agent is on a voice call and is also a player in a game world right now. Where does the caller's latest remark belong?",
    {
        "game": "It is about what is happening in the game world right now, or asks the agent to do, look at, build, fetch, follow or say something there.",
        "call": "Anything else: work, plans, other places, people, memory, or general conversation.",
    },
)
