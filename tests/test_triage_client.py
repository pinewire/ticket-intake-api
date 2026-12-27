"""Checks the triage client against Service B's contract and a fake Service B.

Run from the repo root, either way:
    python3 -m pytest tests/test_triage_client.py -s
    python3 tests/test_triage_client.py
Needs: httpx, pydantic, pyyaml, jsonschema, openapi-spec-validator.
"""

import asyncio
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.triage_client import (  # noqa: E402
    CircuitBreaker,
    Message,
    TriageClient,
    backoff_delay,
    build_triage_request,
)

SPEC = yaml.safe_load((ROOT / "contracts" / "service-b-triage.yaml").read_text())
TEST_KEY = "test-key-not-a-real-secret"
passed = 0


def check(name: str, condition: bool) -> None:
    global passed
    print(("PASS " if condition else "FAIL ") + name)
    assert condition, name
    passed += 1


def schema_validator(name: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"#/components/schemas/{name}", "components": SPEC["components"]})


def msg(body: str = "Disconnects every 30 seconds. VPN-4021") -> Message:
    return Message(author_type="customer", body=body, created_at=datetime(2026, 11, 16, 22, 10, 4, tzinfo=timezone.utc))


def make_request(**overrides):
    args = dict(
        ticket_ref="TKT-10432",
        subject="VPN keeps dropping",
        messages=[msg()],
        department="Engineering",
        region="us-east",
        tenure_days=120,
        prior_ticket_count=2,
    )
    args.update(overrides)
    return build_triage_request(**args)


def ok_body(request_id: str, **over) -> dict:
    body = {
        "request_id": request_id,
        "status": "ok",
        "received_at": "2026-11-21T17:12:37.710529Z",
        "completed_at": "2026-11-21T17:12:37.736797Z",
        "category": "network.vpn",
        "priority": "p2",
        "confidence": 0.19,
        "suggested_reply": "Thanks for reporting this.",
        "clarifying_questions": [],
        "citations": [{"chunk_id": "cea73949-7027-4fd6-b59f-dc8666e95774", "doc_title": "network", "score": 0.0164}],
        "model": "rule-based-v1",
        "prompt_version": "pipeline-v1",
        "latency_ms": 26,
        "replayed": False,
        "token_cost_usd": 0.0,
    }
    body.update(over)
    return body


def err(status: int, error: str, headers=None):
    return httpx.Response(status, headers=headers or {}, json={"error": error, "detail": "x", "request_id": None})


class FakeB:
    """Programmable Service B. Records every request it receives."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.bodies: list = []
        self.headers: list = []
        self.read_timeouts: list = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        self.headers.append(dict(request.headers))
        self.read_timeouts.append(request.extensions["timeout"]["read"])
        return self.behaviour(self.bodies[-1], request)


def client_for(fake: FakeB, breaker=None) -> TriageClient:
    return TriageClient(
        base_url="http://service-b.test",
        api_key=TEST_KEY,
        client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        breaker=breaker,
    )


async def main() -> None:
    # 1. The contract file is valid OpenAPI and its own examples match its own schemas.
    validate(SPEC)
    check("contract is valid OpenAPI 3.1", True)
    op = SPEC["paths"]["/v1/triage"]["post"]
    req_example = op["requestBody"]["content"]["application/json"]["example"]
    check("contract request example matches TriageRequest", not list(schema_validator("TriageRequest").iter_errors(req_example)))
    for name, ex in op["responses"]["200"]["content"]["application/json"]["examples"].items():
        errs = list(schema_validator("TriageResponse").iter_errors(ex["value"]))
        check(f"contract response example '{name}' matches TriageResponse", not errs)

    # 2. What the client sends matches the contract.
    req = make_request()
    fake = FakeB(lambda body, r: httpx.Response(200, json=ok_body(body["request_id"])))
    client = client_for(fake)
    result = await client.triage(req, mode="outbox")
    sent = fake.bodies[0]
    check("client request matches TriageRequest schema", not list(schema_validator("TriageRequest").iter_errors(sent)))
    check("request_id is a 36 char string", isinstance(sent["request_id"], str) and len(sent["request_id"]) == 36)
    check("request has exactly the contract's top-level fields", set(sent) == {"request_id", "ticket_ref", "subject", "messages", "requester", "hints"})
    check("no name, email or internal id is sent", set(sent["requester"]) == {"department", "region", "tenure_days", "prior_ticket_count"})
    check("message timestamps carry a timezone", sent["messages"][0]["created_at"].endswith("Z"))
    check("X-API-Key header is sent", fake.headers[0].get("x-api-key") == TEST_KEY)
    check("API key is never in the body", TEST_KEY not in json.dumps(sent))
    check("API key is not in repr()", TEST_KEY not in repr(client))

    # 3. Responses parse and route on status.
    r = result.response
    check("ok response parses into enums", result.ok and result.reason == "ok" and r.category.value == "network.vpn" and r.priority.value == "p2")
    check("status ok does not need a human even at confidence 0.19", r.status.value == "ok" and not r.needs_human)
    check("citations are objects with chunk_id", r.citations[0].chunk_id.startswith("cea73949"))

    ung = ok_body(str(req.request_id), status="ungrounded", category="other", suggested_reply=None, confidence=0.3, citations=[], clarifying_questions=["What error do you see?"])
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=ung))).triage(req, mode="outbox")
    check("ungrounded 200 is ok (not a failure) and needs a human", res.ok and res.response.needs_human and res.response.suggested_reply is None)
    deg = ok_body(str(req.request_id), status="degraded")
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=deg))).triage(req, mode="outbox")
    check("degraded 200 needs a human", res.ok and res.response.needs_human)
    rep = ok_body(str(req.request_id), replayed=True, token_cost_usd=0.0, latency_ms=1)
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=rep))).triage(req, mode="outbox")
    check("replayed response parses", res.ok and res.response.replayed is True and res.response.token_cost_usd == 0.0)

    # 4. Retries reuse the same request_id.
    await client.triage(req, mode="outbox")
    check("retry sends the same request_id", fake.bodies[0]["request_id"] == fake.bodies[1]["request_id"])

    # 5. Sync and outbox use different timeouts.
    await client.triage(req, mode="sync")
    check("sync mode waits 1 s, outbox mode waits 10 s", fake.read_timeouts[0] == 10.0 and fake.read_timeouts[2] == 1.0)

    # 6. Client-side timeout and network errors are reported, not raised.
    def slow(body, r):
        raise httpx.ReadTimeout("slow", request=r)

    res = await client_for(FakeB(slow)).triage(make_request(), mode="sync")
    check("timeout returns reason=timeout without raising", res.reason == "timeout" and not res.ok and res.retryable)

    def down(body, r):
        raise httpx.ConnectError("refused", request=r)

    res = await client_for(FakeB(down)).triage(make_request(), mode="sync")
    check("connection error returns reason=network", res.reason == "network" and res.retryable)

    # 7. 429 is load shedding: retry, but never counts toward the breaker.
    br = CircuitBreaker()
    c429 = client_for(FakeB(lambda b, rq: err(429, "at_capacity", {"Retry-After": "5"})), breaker=br)
    for _ in range(12):
        res = await c429.triage(make_request(), mode="outbox")
    check("429 -> at_capacity, retry_after_s=5, retryable", res.reason == "at_capacity" and res.retry_after_s == 5.0 and res.retryable)
    check("12 straight 429s leave the breaker closed", br.state == "closed")

    # 8. 503 and 504 retry and DO count toward the breaker.
    br = CircuitBreaker()
    c503 = client_for(FakeB(lambda b, rq: err(503, "triage_failed", {"Retry-After": "30"})), breaker=br)
    res = await c503.triage(make_request(), mode="outbox")
    check("503 -> unavailable with retry_after_s=30", res.reason == "unavailable" and res.retry_after_s == 30.0 and res.retryable)
    for _ in range(4):
        await c503.triage(make_request(), mode="outbox")
    check("five 503s open the breaker", br.state == "open")
    br = CircuitBreaker()
    c504 = client_for(FakeB(lambda b, rq: err(504, "timeout", {"Retry-After": "30"})), breaker=br)
    res = await c504.triage(make_request(), mode="outbox")
    check("504 -> deadline_exceeded, retryable", res.reason == "deadline_exceeded" and res.retryable)
    for _ in range(4):
        await c504.triage(make_request(), mode="outbox")
    check("five 504s open the breaker", br.state == "open")

    # 9. 409, 401, 422 are not retryable and never trip the breaker.
    for status_code, error, reason in [(409, "request_id_conflict", "conflict"), (401, "unauthorized", "unauthorized"), (422, "validation_error", "rejected")]:
        br = CircuitBreaker()
        c = client_for(FakeB(lambda b, rq, s=status_code, e=error: err(s, e)), breaker=br)
        for _ in range(7):
            res = await c.triage(make_request(), mode="outbox")
        check(f"{status_code} -> {reason}, not retryable, breaker closed", res.reason == reason and not res.retryable and br.state == "closed")

    # 10. A neutral answer on the half-open probe must not wedge the breaker.
    now = [1000.0]
    br = CircuitBreaker(clock=lambda: now[0])
    mode = {"answer": "fail"}

    def switchable(body, r):
        if mode["answer"] == "fail":
            return err(503, "triage_failed")
        if mode["answer"] == "429":
            return err(429, "at_capacity", {"Retry-After": "5"})
        return httpx.Response(200, json=ok_body(body["request_id"]))

    fake = FakeB(switchable)
    cs = client_for(fake, breaker=br)
    for _ in range(5):
        await cs.triage(make_request(), mode="outbox")
    check("breaker opens after 5 consecutive failures", br.state == "open")
    calls = len(fake.bodies)
    res = await cs.triage(make_request(), mode="outbox")
    check("open breaker skips the network call", res.reason == "circuit_open" and len(fake.bodies) == calls)
    now[0] += 31
    check("breaker half-opens after 30 s", br.state == "half_open")
    mode["answer"] = "429"
    res = await cs.triage(make_request(), mode="outbox")
    check("a 429 on the probe is neutral and frees the probe slot", res.reason == "at_capacity" and br.state == "half_open")
    mode["answer"] = "ok"
    res = await cs.triage(make_request(), mode="outbox")
    check("next probe is allowed, succeeds and closes the breaker", res.ok and br.state == "closed")

    # 11. Bad bodies are bad_response and count as failures.
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=ok_body(str(uuid.uuid4()))))).triage(make_request(), mode="outbox")
    check("mismatched request_id is bad_response", res.reason == "bad_response")
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=ok_body(b["request_id"], confidence=7)))).triage(make_request(), mode="outbox")
    check("confidence out of range is bad_response", res.reason == "bad_response")
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=ok_body(b["request_id"], category="network")))).triage(make_request(), mode="outbox")
    check("category outside the closed enum is bad_response", res.reason == "bad_response")
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, json=ok_body(b["request_id"], priority="P2")))).triage(make_request(), mode="outbox")
    check("uppercase priority is bad_response (contract says lowercase)", res.reason == "bad_response")
    res = await client_for(FakeB(lambda b, rq: httpx.Response(200, text="not json"))).triage(make_request(), mode="outbox")
    check("non-JSON 200 is bad_response", res.reason == "bad_response")
    res = await client_for(FakeB(lambda b, rq: httpx.Response(500, json={"error": "x", "detail": "y"}))).triage(make_request(), mode="outbox")
    check("unexpected 500 is server_error", res.reason == "server_error")

    # 12. A too-big ticket is caught inside A, before anything is sent.
    def rejects(**kw):
        try:
            make_request(**kw)
            return False
        except ValidationError:
            return True

    check("51 messages are rejected locally", rejects(messages=[msg() for _ in range(51)]))
    check("more than 60,000 characters are rejected locally", rejects(messages=[msg("x" * 20_000) for _ in range(4)]))
    check("exactly 60,000 characters total is accepted", not rejects(subject="s", messages=[msg("x" * 20_000), msg("x" * 20_000), msg("x" * 19_999)]))
    check("subject over 200 characters is rejected locally", rejects(subject="s" * 201))
    try:
        Message(author_type="customer", body="x", created_at=datetime(2026, 1, 1))
        check("a timestamp without a timezone is rejected", False)
    except ValidationError:
        check("a timestamp without a timezone is rejected", True)

    # 13. Backoff never goes under 10 s (B's deadline is 8 s), stays bounded, honours Retry-After.
    delays = [backoff_delay(a) for a in list(range(0, 20)) + [500, 5000]]
    check("backoff is at least 10 s and at most 300 s", all(10.0 <= d <= 300.0 for d in delays))
    check("first retry is between 10 s and 20 s", all(10.0 <= backoff_delay(0) <= 20.0 for _ in range(200)))
    check("backoff honours Retry-After", backoff_delay(0, retry_after_s=45, rng=lambda: 0.0) == 45)

    # 14. Missing config fails fast, and the error never contains a key.
    import os

    os.environ.pop("SERVICE_B_URL", None)
    os.environ.pop("SERVICE_B_API_KEY", None)
    for kwargs, label in [({}, "URL"), ({"base_url": "http://x"}, "API key")]:
        try:
            TriageClient(**kwargs)
            check(f"missing {label} raises", False)
        except RuntimeError as exc:
            check(f"missing {label} raises", TEST_KEY not in str(exc))

    print(f"\n{passed} checks passed")


def test_triage_client_against_contract() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    asyncio.run(main())
