import asyncio
import hashlib
import io
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from kt4_executor_support import private_journal_dir as private_journal_dir
from test_kt4_executor_core import TEXT, context, simulator_handler
from test_kt4_executor_policy import LIMITS, STEPS

from app.logistics_agent_budget import BudgetDenied, CallBudget, Usage
from app.logistics_agent_cloudru import CloudRuModel
from app.logistics_agent_events import EvidenceContext, JsonlEventSink
from app.logistics_agent_executor import OperationExecutor
from app.logistics_agent_journal import OperationJournal
from app.logistics_agent_model import (
    Fact,
    IntentHint,
    ModelInput,
    ModelReceipt,
    ModelText,
    ModelUnavailable,
    Proposal,
    Step,
)

MODEL = "ai-sage/GigaChat3-10B-A1.8B"
KEY = "synthetic-cloud-key"
PRIVATE = "synthetic-server-detail"
ORDER = ModelInput(Step.ORDER, IntentHint.RESCHEDULE, (), 5000, 1536, 512)
# Offline example only: 12.20 RUB/M tokens on 2026-12-12, in nano-RUB/token.
LIMIT = replace(
    LIMITS,
    max_input_tokens=1536,
    max_output_tokens=512,
    input_rate=12200,
    output_rate=12200,
    cost_limit=6 * 2048 * 12200,
)


def model(
    handler: Callable[[httpx2.Request], httpx2.Response],
    bound: Callable[[bytes], int] = lambda _: 1200,
) -> CloudRuModel:
    return CloudRuModel(
        model_id=MODEL,
        api_key=KEY,
        input_bound=bound,
        test_transport=httpx2.MockTransport(handler),
    )


def tool(
    name: str = "get_order", args: str = '{"order_ref":"current"}'
) -> dict[str, object]:
    return {
        "id": "call-1",
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def answer(*calls: dict[str, object], **changes: object) -> dict[str, object]:
    return {
        "id": PRIVATE,
        "object": "chat.completion",
        "model": MODEL,
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": list(calls),
                },
            }
        ],
        "usage": {"prompt_tokens": 1110, "completion_tokens": 24, "total_tokens": 1134},
        **changes,
    }


def test_serialized_cloud_profile() -> None:
    payloads: list[bytes] = []
    facts = (Fact.ORDER_ACTIVE, Fact.DATE_ALLOWED, Fact.NO_MATCHING_CASE)
    hashes = [
        "65cfeab76f7cd323606f18df86fcbcb49c0bb0917fe88429381fd20f891bb10f",
        "137a0c7ff473529739c7d695833b1ba631383b66535289c0c7b0d3d08380d463",
        "e56c1aaa8c1884ba55292ed3fed6bea81f0d9198faa65f892bbf6cf65903f906",
        "9ac9cf282952e57c419ec0610ed5630d1d4f717c1453da1a639c2648b22df2b2",
    ]

    def estimate(body: bytes) -> int:
        payloads.append(body)
        return 1200

    def send(req: httpx2.Request) -> httpx2.Response:
        i = len(payloads) - 1
        assert (
            req.method == "POST"
            and str(req.url)
            == "https://foundation-models.api.cloud.ru/v1/chat/completions"
        )
        assert req.headers["authorization"] == "Bearer " + KEY
        assert "idempotency-key" not in req.headers and "cookie" not in req.headers
        assert (
            req.content == payloads[i]
            and hashlib.sha256(req.content).hexdigest() == hashes[i]
        )
        body = json.loads(req.content)
        assert body["model"] == MODEL and body["n"] == 1 and not body["stream"]
        assert not body["parallel_tool_calls"] and body["max_completion_tokens"] == 512
        [entry] = body["tools"]
        assert (
            entry["function"]["strict"] is True
            and entry["function"]["name"] == STEPS[i].value
        )
        return httpx2.Response(200, json=answer(tool(STEPS[i].value)))

    port = model(send, estimate)
    assert KEY not in repr(port)
    for i, step in enumerate((Step.ORDER, Step.OPTIONS, Step.CASES, Step.WRITE)):
        result = asyncio.run(port.propose(replace(ORDER, step=step, facts=facts[:i])))
        assert result.receipt == ModelReceipt(
            MODEL, hashlib.sha256(PRIVATE.encode()).hexdigest()
        )
        assert result.usage == Usage(1110, 24) and PRIVATE not in repr(result)
        assert result.proposals == (Proposal(STEPS[i].value, {"order_ref": "current"}),)
    assert len(payloads) == 4


def test_clarify_no_tools() -> None:
    def send(req: httpx2.Request) -> httpx2.Response:
        assert "tools" not in json.loads(req.content)
        return httpx2.Response(
            200,
            json=answer(
                choices=[
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ask_for_details"},
                    }
                ]
            ),
        )

    result = asyncio.run(
        model(send).propose(
            replace(ORDER, step=Step.CLARIFY, intent=IntentHint.INCOMPLETE)
        )
    )
    assert not result.proposals and result.text is ModelText.ASK_FOR_DETAILS


@pytest.mark.parametrize(
    "status", [301, 307, 308, 401, 403, 429, 500, 502, 503, 504, 0]
)
def test_single_request_no_redirect_or_retry(
    status: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[str] = []

    def send(req: httpx2.Request) -> httpx2.Response:
        seen.append(str(req.url))
        if not status:
            raise httpx2.ReadTimeout(PRIVATE)
        return httpx2.Response(
            status, text=PRIVATE, headers={"Location": "https://other.invalid/secret"}
        )

    def transport(*, retries: int, trust_env: bool) -> httpx2.MockTransport:
        assert retries == 0 and trust_env is False
        return httpx2.MockTransport(send)

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", transport)
    port = CloudRuModel(model_id=MODEL, api_key=KEY, input_bound=lambda _: 1200)
    with pytest.raises(ModelUnavailable) as error:
        asyncio.run(port.propose(ORDER))
    assert str(error.value) == (f"CLOUD_HTTP_{status}" if status else "CLOUD_TIMEOUT")
    assert seen == ["https://foundation-models.api.cloud.ru/v1/chat/completions"]
    output = capsys.readouterr()
    assert not output.out and not output.err


BAD_RESPONSES: tuple[dict[str, object], ...] = (
    {"model": "openai/gpt-oss-120b"},
    {"route": "external"},
    {"provider": "other"},
    {"fallback": True},
    {"upstream": "unapproved"},
    {"id": None},
    {"choices": []},
    {"choices": [{}, {}]},
    {
        "choices": [
            {
                "message": {"role": "assistant", "content": PRIVATE},
                "finish_reason": "stop",
            }
        ]
    },
)

INVALID_USAGE: tuple[dict[str, object], ...] = (
    {"usage": {"prompt_tokens": True, "completion_tokens": 1}},
    {"usage": {"prompt_tokens": 1537, "completion_tokens": 1}},
    {"usage": {"prompt_tokens": 1, "completion_tokens": 513}},
    {
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 3,
        }
    },
)


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"[]",
        b'{"id":1,"id":2}',
        b"\xff",
        *[json.dumps(answer(tool(), **change)).encode() for change in BAD_RESPONSES],
    ],
)
def test_untrusted_response(raw: bytes) -> None:
    with pytest.raises(ModelUnavailable, match="^CLOUD_UNAVAILABLE$"):
        asyncio.run(model(lambda _: httpx2.Response(200, content=raw)).propose(ORDER))


@pytest.mark.parametrize("change", INVALID_USAGE)
def test_invalid_usage_rejects_proposal(change: dict[str, object]) -> None:
    reply = asyncio.run(
        model(lambda _: httpx2.Response(200, json=answer(tool(), **change))).propose(
            ORDER
        )
    )
    assert reply.usage is None and reply.proposals == (Proposal("", {}),)


def test_no_default_or_unbounded_call() -> None:
    def denied(_: httpx2.Request) -> httpx2.Response:
        pytest.fail("unexpected external call")

    for name, key in (
        ("", KEY),
        ("openai/gpt-oss-120b", KEY),
        (MODEL, ""),
        (MODEL, "bad\r\nheader"),
    ):
        with pytest.raises(ValueError, match="INVALID_CLOUD_PROFILE"):
            CloudRuModel(
                model_id=name,
                api_key=key,
                input_bound=len,
                test_transport=httpx2.MockTransport(denied),
            )

    def unavailable(_: bytes) -> int:
        raise RuntimeError(PRIVATE)

    with pytest.raises(ModelUnavailable, match="^INPUT_LIMIT$"):
        asyncio.run(model(denied, unavailable).propose(ORDER))
    for value in (0, -1, True, 1537):
        with pytest.raises(ModelUnavailable, match="INPUT_LIMIT"):
            asyncio.run(model(denied, lambda _: value).propose(ORDER))


def test_missing_usage_holds_full_reserve() -> None:
    requests: list[bytes] = []

    def send(req: httpx2.Request) -> httpx2.Response:
        requests.append(req.content)
        return httpx2.Response(200, json=answer(tool(), usage=None))

    async def exercise() -> None:
        budget = CallBudget(2, replace(LIMIT, cost_limit=LIMIT.max_charge))
        port = model(send)
        reply = await budget.call("model", lambda: port.propose(ORDER))
        assert reply.usage is None and budget.settle_usage(reply.usage)
        assert budget.summary() is not None
        assert budget.reserved == 24_985_600 and budget.measured == 0
        with pytest.raises(BudgetDenied):
            await budget.call("model", lambda: port.propose(ORDER))

    asyncio.run(exercise())
    assert len(requests) == 1


@pytest.mark.parametrize(
    "attack",
    [
        "none",
        "override",
        "batch",
        "batch_bad_usage",
        "wrong",
        "extra",
        "duplicate",
        "invalid",
        "mixed",
        "truncated",
    ],
)
def test_executor_cloud_policy(
    attack: str, private_journal_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = context()
    operation = uuid4()
    journal = OperationJournal(private_journal_dir)
    journal.prepare(operation, trusted)
    calls: list[tuple[str, str]] = []
    wire: list[bytes] = []
    keys: list[str] = []

    def generate(_: int) -> str:
        keys.append("synthetic-idempotency-key-marker-000000000000")
        return keys[0]

    monkeypatch.setattr("app.logistics_agent_journal.secrets.token_urlsafe", generate)

    def send(req: httpx2.Request) -> httpx2.Response:
        wire.append(req.content)
        name = STEPS[len(wire) - 1].value
        response = answer(tool(name))
        if len(wire) == 4:
            match attack:
                case "override":
                    response = answer({**tool(name), "Authorization": PRIVATE})
                case "batch_bad_usage":
                    response = answer(tool(name), tool("get_order"), usage={})
                case "batch":
                    response = answer(tool(name), tool("get_order"))
                case "wrong":
                    response = answer(tool("check_case_result"))
                case "extra":
                    response = answer(
                        tool(
                            name,
                            json.dumps(
                                {
                                    "order_ref": "current",
                                    "run_id": str(uuid4()),
                                    "Authorization": PRIVATE,
                                }
                            ),
                        )
                    )
                case "duplicate":
                    response = answer(
                        tool(name, '{"order_ref":"foreign","order_ref":"current"}')
                    )
                case "invalid":
                    response = answer(tool(name, '{"order_ref":"foreign"}'))
                case "mixed" | "truncated":
                    response = answer(
                        choices=[
                            {
                                "finish_reason": "length"
                                if attack == "truncated"
                                else "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": PRIVATE if attack == "mixed" else None,
                                    "tool_calls": [tool(name)],
                                },
                            }
                        ]
                    )
        return httpx2.Response(200, json=response)

    stream = io.StringIO()
    trace = EvidenceContext(uuid4(), "a" * 40)
    executor = OperationExecutor(
        journal, 2, (JsonlEventSink(stream), trace), model(send), LIMIT
    )
    read = simulator_handler(calls)

    def simulator(req: httpx2.Request) -> httpx2.Response:
        assert req.headers["authorization"] == "Bearer " + trusted.bearer
        assert KEY not in str(req.headers.raw)
        return read(req)

    result = asyncio.run(
        executor.execute(
            operation, trusted, TEXT, test_transport=httpx2.MockTransport(simulator)
        )
    )
    assert len(wire) == 4 and len(keys) == calls.count(("POST", "/cases")) == int(
        attack == "none"
    )
    assert result.outcome == ("CREATED" if attack == "none" else "REJECTED")
    final = json.loads(stream.getvalue().splitlines()[-1])
    assert final["tool_attempts"] == (5 if attack.startswith("batch") else 4)
    assert final["model_calls"] == 4
    if attack == "batch_bad_usage":
        assert final["held_synthetic_cost"] == LIMIT.max_charge
    for secret in (
        trusted.bearer,
        trusted.client_id,
        str(trusted.run_id),
        str(trace.series_id),
        str(operation),
        TEXT,
        "order-001",
        KEY,
        PRIVATE,
        *keys,
    ):
        if secret.encode() in b"".join(wire):
            pytest.fail("Private context in model payload", pytrace=False)
    for secret in (KEY, PRIVATE, trusted.bearer, *keys):
        if secret in stream.getvalue():
            pytest.fail("Private marker in event stream", pytrace=False)


def test_two_trusted_contexts(private_journal_dir: Path) -> None:
    journal = OperationJournal(private_journal_dir)
    clients = [context(), replace(context(), client_id="another-client")]
    dsn = "postgresql://synthetic:private@db.invalid/db"
    observed: list[bytes] = []

    def propose(req: httpx2.Request) -> httpx2.Response:
        observed.append(req.content)
        assert req.headers["authorization"] == "Bearer " + KEY
        if len(observed) % 2:
            return httpx2.Response(200, json=answer(tool()))
        return httpx2.Response(
            200,
            json=answer(
                tool(
                    "get_delivery_options",
                    json.dumps(
                        {
                            "order_ref": "current",
                            "client_id": clients[0].client_id,
                            "run_id": str(clients[0].run_id),
                            "Authorization": clients[0].bearer,
                            "dsn": dsn,
                        }
                    ),
                )
            ),
        )

    port = model(propose)
    seen: list[str] = []

    def simulator(req: httpx2.Request) -> httpx2.Response:
        seen.append(req.headers["authorization"])
        assert req.method == "GET" and req.url.path == "/orders/order-001"
        return simulator_handler([])(req)

    for trusted in clients:
        operation = uuid4()
        journal.prepare(operation, trusted)
        result = asyncio.run(
            OperationExecutor(journal, 2, model=port, limits=LIMIT).execute(
                operation, trusted, TEXT, test_transport=httpx2.MockTransport(simulator)
            )
        )
        assert result.code == "MODEL_PROPOSAL_REJECTED"
    assert seen == ["Bearer " + c.bearer for c in clients]
    assert len(observed) == 4
    for c in clients:
        for secret in (c.client_id, c.bearer, str(c.run_id), dsn, KEY):
            assert secret.encode() not in b"".join(observed)


@pytest.mark.parametrize("phase", ["count", "response"])
def test_deadline_includes_token_count(
    phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    attempts = 0
    monkeypatch.setattr("app.logistics_agent_cloudru.monotonic", lambda: now)

    def count(_: bytes) -> int:
        nonlocal now
        now = 5.0 if phase == "count" else 4.0
        return 1200

    def send(req: httpx2.Request) -> httpx2.Response:
        nonlocal now, attempts
        attempts += 1
        assert req.extensions["timeout"]["read"] == 1.0
        now = 5.1
        return httpx2.Response(200, json=answer(tool()))

    with pytest.raises(ModelUnavailable, match="^CLOUD_TIMEOUT$"):
        asyncio.run(model(send, count).propose(ORDER))
    assert attempts == int(phase == "response")


def test_six_cloud_calls_only() -> None:
    seen: list[bytes] = []

    def send(req: httpx2.Request) -> httpx2.Response:
        seen.append(req.content)
        return httpx2.Response(200, json=answer(tool()))

    port = model(send)

    async def exercise() -> None:
        ledger = CallBudget(2, replace(LIMIT, cost_limit=10 * LIMIT.max_charge))
        for _ in range(6):
            reply = await ledger.call("model", lambda: port.propose(ORDER))
            assert ledger.settle_usage(reply.usage)
        with pytest.raises(BudgetDenied):
            await ledger.call("model", lambda: port.propose(ORDER))
        assert ledger.reserved == 0 and ledger.measured == 6 * 1134 * 12200

    asyncio.run(exercise())
    assert len(seen) == 6
