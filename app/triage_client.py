"""Service A -> Service B triage client.

Written against contracts/service-b-triage.yaml (a copy of Service B's generated contract,
ai-services PR #8). Do not hand-edit the contract copy. When B changes it, copy the new file
over and run the tests.

How it fits the design:
- The ticket row and the outbox row are written in one transaction (not in this file).
- build_triage_request() runs ONCE when the ticket is created. Store request_id in the outbox
  row so every retry reuses it. B treats request_id as an idempotency key.
- The create-ticket handler calls triage(..., mode="sync") once. It waits about 1 second at most.
  Any result that is not ok means: return 201 with triage empty and leave the outbox row pending.
- The outbox worker calls triage(..., mode="outbox") later and waits between attempts with
  backoff_delay(). That delay is never shorter than 10 seconds, because B's own deadline is 8.
- Nothing in here raises for a B failure. Service A must never fail a ticket create because of B.
  build_triage_request() can raise a pydantic ValidationError if the ticket itself is too big for
  B. Catch that too, save the ticket without triage, and do not retry it.

Routing: use response.status, not confidence. B's contract says confidence measures retrieval
quality, not whether the category is right. A correct network.vpn ticket measured 0.19 in B's
testing, so a numeric threshold in A would send good answers to humans. See needs_human.

What each result means for A (reason -> retry? -> counts toward the breaker?):
- ok            200. Look at response.status (ok / ungrounded / degraded) before using it.
- at_capacity   429. Retry after retry_after_s. B is healthy, so it does NOT count as a failure.
- unavailable   503. Retry later with backoff. Counts as a failure.
- deadline_exceeded 504. Retry once. Counts as a failure.
- timeout       A's own timer fired before B answered. Counts as a failure.
- network       Could not connect. Counts as a failure.
- conflict      409. request_id was reused for different content. A bug in A. Never retry the
                same id. Allocate a new request_id. Does not count as a failure.
- unauthorized  401. Wrong or missing API key. Do not retry. Alert someone. No breaker count.
- rejected      Any other 4xx (for example 422). A sent something B refuses. Do not retry.
- server_error  Any other 5xx. B should never send these. Counts as a failure.
- bad_response  200 but the body breaks the contract. Counts as a failure.
- circuit_open  The breaker is open, so no call was made.
"""

from __future__ import annotations

import logging
import os
import random
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, List, Literal, Optional

import httpx
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator

log = logging.getLogger("triage_client")

TRIAGE_PATH = "/v1/triage"

# B enforces an 8 second deadline and answers 504 itself. A's patient timeout must be longer than
# that, and A's retry interval must be longer than that too (see backoff_delay).
SYNC_TIMEOUT_S = 1.0
OUTBOX_TIMEOUT_S = 10.0
MIN_RETRY_INTERVAL_S = 10.0

# Same caps as B. Checking them here means a too-big ticket fails inside A, where there is a
# ticket to attach the problem to. B rejects these with a 422 that is never worth retrying.
MAX_MESSAGES = 50
MAX_TOTAL_CHARS = 60_000
# A's own subject limit is stricter than B's 500 on purpose (the contract asks for this).
MAX_SUBJECT_CHARS = 200


# ---- Contract models (mirror contracts/service-b-triage.yaml) --------------------------------


class Category(str, Enum):
    # Closed set. Adding a member is a contract change that both services agree on first.
    network_vpn = "network.vpn"
    access_password = "access.password"
    hardware_laptop = "hardware.laptop"
    finance_systems = "finance.systems"
    other = "other"


class Priority(str, Enum):
    p1 = "p1"
    p2 = "p2"
    p3 = "p3"
    p4 = "p4"


class TriageStatus(str, Enum):
    ok = "ok"  # grounded in the knowledge base
    ungrounded = "ungrounded"  # correct refusal: category other, no reply, questions for a human
    degraded = "degraded"  # partial result: provisional, do not auto-route on it


class Message(BaseModel):
    author_type: Literal["customer", "agent", "system"]
    body: str = Field(min_length=1, max_length=20_000)
    created_at: AwareDatetime  # must carry a timezone


class Requester(BaseModel):
    # Non-identifying only. No name, email or internal IDs ever cross to B.
    department: str
    region: str
    tenure_days: int = Field(ge=0)
    prior_ticket_count: int = Field(ge=0)


class TriageRequest(BaseModel):
    request_id: uuid.UUID  # 36 characters as a string. Idempotency key.
    ticket_ref: str  # for B's logs only, for example TKT-10432
    subject: str = Field(min_length=1, max_length=MAX_SUBJECT_CHARS)
    messages: List[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    requester: Requester
    hints: Dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _within_total_size(self) -> "TriageRequest":
        total = len(self.subject) + sum(len(m.body) for m in self.messages)
        if total > MAX_TOTAL_CHARS:
            raise ValueError(f"ticket is {total} characters; the limit is {MAX_TOTAL_CHARS}")
        return self


class Citation(BaseModel):
    chunk_id: str
    doc_title: str
    score: float = Field(ge=0, le=1)  # a rank-fusion value, NOT a percentage. Do not show it as one.


class TriageResponse(BaseModel):
    request_id: uuid.UUID
    status: TriageStatus = TriageStatus.ok
    received_at: AwareDatetime  # B's clock (UTC)
    completed_at: AwareDatetime  # B's clock (UTC)
    category: Category
    priority: Priority
    confidence: float = Field(ge=0, le=1)
    suggested_reply: Optional[str] = None
    clarifying_questions: List[str] = Field(default_factory=list)
    citations: List[Citation] = Field(default_factory=list)
    model: str  # store this with the ticket
    prompt_version: str  # store this with the ticket
    latency_ms: int
    replayed: bool = False  # True when B answered from either of its caches
    token_cost_usd: float  # 0.0 on a replay, so summing it gives real spend

    @property
    def needs_human(self) -> bool:
        """True unless B fully grounded its answer. Route on this, not on confidence."""
        return self.status != TriageStatus.ok


def build_triage_request(
    *,
    ticket_ref: str,
    subject: str,
    messages: List[Message],
    department: str,
    region: str,
    tenure_days: int,
    prior_ticket_count: int,
    request_id: Optional[uuid.UUID] = None,
    hints: Optional[Dict[str, str]] = None,
) -> TriageRequest:
    """Call once at ticket creation. Persist request_id in the outbox row.

    Raises pydantic.ValidationError if the ticket is too big for B. Catch it, save the ticket
    without triage, and do not retry: sending the same ticket again will fail the same way.
    """
    return TriageRequest(
        request_id=request_id or uuid.uuid4(),
        ticket_ref=ticket_ref,
        subject=subject,
        messages=messages,
        requester=Requester(
            department=department,
            region=region,
            tenure_days=tenure_days,
            prior_ticket_count=prior_ticket_count,
        ),
        hints=hints or {},
    )


# ---- Circuit breaker -------------------------------------------------------------------------


class CircuitBreaker:
    """Opens after `failure_threshold` consecutive failures, half-opens after `reset_after_s`."""

    def __init__(
        self,
        failure_threshold: int = 5,
        reset_after_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self._clock = clock
        self._failures = 0
        self._opened_at: Optional[float] = None
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self._clock() - self._opened_at >= self.reset_after_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        state = self.state
        if state == "closed":
            return True
        if state == "half_open" and not self._probe_in_flight:
            self._probe_in_flight = True  # let exactly one request through to test B
            return True
        return False

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._probe_in_flight = False
        self._failures += 1
        if self._failures >= self.failure_threshold or self._opened_at is not None:
            self._opened_at = self._clock()  # (re)open

    def record_neutral(self) -> None:
        """The call told us nothing about B's health (429, 409, 401, 422...).

        Do not count it as a failure or a success. If it was the half-open probe, free the probe
        slot, otherwise the breaker would stay half-open and block every later call.
        """
        self._probe_in_flight = False


# ---- Client ----------------------------------------------------------------------------------


@dataclass
class TriageResult:
    reason: str  # see the table in the module docstring
    response: Optional[TriageResponse] = None
    retryable: bool = True
    retry_after_s: Optional[float] = None

    @property
    def ok(self) -> bool:
        return self.response is not None


class TriageClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        sync_timeout_s: float = SYNC_TIMEOUT_S,
        outbox_timeout_s: float = OUTBOX_TIMEOUT_S,
        client: Optional[httpx.AsyncClient] = None,
        breaker: Optional[CircuitBreaker] = None,
    ) -> None:
        # Fail fast if the address or key is missing. Never fall back to a hardcoded default.
        resolved_url = base_url or os.environ.get("SERVICE_B_URL")
        if not resolved_url:
            raise RuntimeError("SERVICE_B_URL is not set")
        resolved_key = api_key or os.environ.get("SERVICE_B_API_KEY")
        if not resolved_key:
            raise RuntimeError("SERVICE_B_API_KEY is not set")
        self.base_url = resolved_url.rstrip("/")
        self._api_key = resolved_key
        self._timeouts = {"sync": sync_timeout_s, "outbox": outbox_timeout_s}
        self._client = client or httpx.AsyncClient()
        self.breaker = breaker or CircuitBreaker()

    def __repr__(self) -> str:  # never print the key
        return f"TriageClient(base_url={self.base_url!r})"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def triage(self, request: TriageRequest, *, mode: Literal["sync", "outbox"]) -> TriageResult:
        """mode="sync": ticket creation, fail fast (about 1 s). mode="outbox": background, patient (10 s)."""
        if not self.breaker.allow():
            return TriageResult(reason="circuit_open")

        try:
            http_response = await self._client.post(
                self.base_url + TRIAGE_PATH,
                json=request.model_dump(mode="json"),
                headers={"X-API-Key": self._api_key, "X-Request-ID": str(request.request_id)},
                timeout=self._timeouts[mode],
            )
        except httpx.TimeoutException:
            self.breaker.record_failure()
            return TriageResult(reason="timeout")
        except httpx.HTTPError:
            self.breaker.record_failure()
            return TriageResult(reason="network")

        status = http_response.status_code

        if status == 200:
            try:
                parsed = TriageResponse.model_validate(http_response.json())
            except (ValueError, ValidationError):
                self.breaker.record_failure()
                return TriageResult(reason="bad_response")
            if parsed.request_id != request.request_id:
                self.breaker.record_failure()
                return TriageResult(reason="bad_response")
            self.breaker.record_success()
            return TriageResult(reason="ok", response=parsed)

        retry_after = _retry_after(http_response)

        if status == 429:
            # B shed load on purpose and is healthy. Not a failure.
            self.breaker.record_neutral()
            return TriageResult(reason="at_capacity", retry_after_s=retry_after)

        if status == 503:
            self.breaker.record_failure()
            return TriageResult(reason="unavailable", retry_after_s=retry_after)

        if status == 504:
            self.breaker.record_failure()
            return TriageResult(reason="deadline_exceeded", retry_after_s=retry_after)

        if status >= 500:
            self.breaker.record_failure()
            return TriageResult(reason="server_error", retry_after_s=retry_after)

        # 4xx: A sent something B refuses, or A is not allowed in. B is healthy.
        self.breaker.record_neutral()
        if status == 409:
            log.error("service_b.conflict request_id=%s: id reused for different content", request.request_id)
            return TriageResult(reason="conflict", retryable=False)
        if status == 401:
            log.error("service_b.unauthorized: API key missing or wrong")
            return TriageResult(reason="unauthorized", retryable=False)
        log.error("service_b.rejected status=%s request_id=%s", status, request.request_id)
        return TriageResult(reason="rejected", retryable=False)


def _retry_after(response: httpx.Response) -> Optional[float]:
    raw = response.headers.get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


def backoff_delay(
    attempt: int,
    *,
    base_s: float = MIN_RETRY_INTERVAL_S,
    cap_s: float = 300.0,
    min_s: float = MIN_RETRY_INTERVAL_S,
    retry_after_s: Optional[float] = None,
    rng: Callable[[], float] = random.random,
) -> float:
    """How long the outbox worker waits before the next attempt. attempt starts at 0.

    Never shorter than min_s (10 s). B's own deadline is 8 s. If A retries sooner, B can still be
    working on the first attempt and starts a second full run for the same request_id. Jitter is
    added on top of the floor so many rows do not all retry at the same instant.
    """
    spread = max(0.0, min(cap_s - min_s, base_s * (2 ** min(attempt, 30))))
    delay = min_s + rng() * spread
    if retry_after_s is not None:
        delay = max(delay, retry_after_s)
    return delay
