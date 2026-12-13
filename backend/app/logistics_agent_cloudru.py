"""Single Cloud.ru profile. No CLI registration or default live admission."""

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic

import httpx2

from app.logistics_agent_budget import Usage
from app.logistics_agent_model import (
    ModelInput,
    ModelReceipt,
    ModelReply,
    ModelText,
    ModelUnavailable,
    Proposal,
)

ENDPOINT = "https://foundation-models.api.cloud.ru/v1/chat/completions"
MODEL_ID = "ai-sage/GigaChat3-10B-A1.8B"
_SYSTEM = (
    "Use only the supplied facts. If appropriate, propose the available function "
    'once with {"order_ref":"current"}. Otherwise answer only stop or ask_for_details.'
)


def _payload(request: ModelInput) -> bytes:
    projection = json.loads(request.serialize())
    functions = projection.pop("tools")
    body: dict[str, object] = {
        "model": MODEL_ID,
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": json.dumps(projection, separators=(",", ":"))},
        ],
        "stream": False,
        "n": 1,
        "max_completion_tokens": request.max_output_tokens,
    }
    if functions:
        body.update(
            tools=[{"type": "function", "function": {**functions[0], "strict": True}}],
            tool_choice="auto",
            parallel_tool_calls=False,
        )
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError
    return value


def _usage(value: object, request: ModelInput) -> Usage | None:
    if value is None:
        return None
    counts = _object(value)
    incoming = counts.get("prompt_tokens")
    outgoing = counts.get("completion_tokens")
    total = counts.get("total_tokens")
    if (
        type(incoming) is not int
        or not 0 < incoming <= request.max_input_tokens
        or type(outgoing) is not int
        or not 0 < outgoing <= request.max_output_tokens
        or (
            total is not None
            and (type(total) is not int or total != incoming + outgoing)
        )
    ):
        raise ValueError
    return Usage(incoming, outgoing)


def _proposal(call: object, request: ModelInput) -> Proposal:
    tool = _object(call)
    function = _object(tool.get("function"))
    args = function.get("arguments")
    if (
        request.allowed is None
        or tool.get("type") != "function"
        or set(tool) - {"id", "type", "function", "index"}
        or set(function) != {"name", "arguments"}
        or function.get("name") != request.allowed.value
        or not isinstance(args, str)
        or json.loads(args, object_pairs_hook=_unique) != {"order_ref": "current"}
    ):
        raise ValueError
    return Proposal(request.allowed.value, {"order_ref": "current"})


def _reply(raw: bytes, request: ModelInput) -> ModelReply:
    data = _object(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))
    identifier = data.get("id")
    choices = data.get("choices")
    if (
        data.get("object") != "chat.completion"
        or data.get("model") != MODEL_ID
        or "error" in data
        or data.keys() & {"provider", "route", "upstream", "fallback"}
        or not isinstance(identifier, str)
        or not identifier.strip()
        or not isinstance(choices, list)
        or len(choices) != 1
    ):
        raise ValueError
    receipt = ModelReceipt(MODEL_ID, hashlib.sha256(identifier.encode()).hexdigest())
    choice = _object(choices[0])
    message = _object(choice.get("message"))
    calls = message.get("tool_calls")
    content = message.get("content")
    valid_message = (
        message.get("role") == "assistant"
        and message.get("function_call") is None
        and message.get("refusal") is None
    )
    try:
        usage = _usage(data.get("usage"), request)
    except ValueError:
        # Keep the full reservation and reject every identifiable proposal.
        usage = None
        valid_message = False
    if calls is None or calls == []:
        if (
            not valid_message
            or choice.get("finish_reason") != "stop"
            or not isinstance(content, str)
        ):
            raise ValueError
        return ModelReply((), usage, ModelText(content), receipt)

    if not isinstance(calls, list):
        raise ValueError
    # Preserve rejected proposal counts for CallBudget. Never forward untrusted
    # names or arguments, even the first valid item of a rejected batch.
    if (
        valid_message
        and len(calls) == 1
        and choice.get("finish_reason") == "tool_calls"
        and content in (None, "")
    ):
        try:
            return ModelReply((_proposal(calls[0], request),), usage, receipt=receipt)
        except (ValueError, RecursionError):
            pass
    return ModelReply(tuple(Proposal("", {}) for _ in calls), usage, receipt=receipt)


DIAGNOSTIC_SOCKET = "/run/kt4-cloud-live/egress.sock"


class DiagnosticTransport(httpx2.AsyncBaseTransport):
    """One HTTPS request over the dedicated tunnel. No TCP fallback."""

    def __init__(
        self, deadline: float, body_sha256: str, mock: httpx2.MockTransport | None
    ) -> None:
        if mock is not None and type(mock) is not httpx2.MockTransport:
            raise ValueError("INVALID_TRANSPORT")
        self._deadline = deadline
        self._digest = body_sha256
        self._sent = False
        self._inner: httpx2.AsyncBaseTransport = (
            mock
            if mock is not None
            else httpx2.AsyncHTTPTransport(
                uds=DIAGNOSTIC_SOCKET,
                retries=0,
                trust_env=False,
                verify=True,
                http2=False,
            )
        )

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if (
            self._sent
            or request.method != "POST"
            or str(request.url) != ENDPOINT
            or request.headers.get("host") != "foundation-models.api.cloud.ru"
            or "sni_hostname" in request.extensions
            or hashlib.sha256(request.content).hexdigest() != self._digest
        ):
            raise ModelUnavailable("DIAGNOSTIC_DENIED")
        request.headers["Accept-Encoding"] = "identity"
        if monotonic() >= self._deadline:
            raise TimeoutError
        self._sent = True
        response = await self._inner.handle_async_request(request)
        try:
            if response.status_code != 200:
                return httpx2.Response(response.status_code, content=b"")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError
            body = bytearray()
            async for part in response.aiter_bytes():
                if len(body) + len(part) > 65536:
                    raise ValueError
                body.extend(part)
            return httpx2.Response(200, content=bytes(body))
        finally:
            await response.aclose()

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass(frozen=True, slots=True, kw_only=True)
class CloudRuModel:
    model_id: str
    api_key: str = field(repr=False)
    # Trusted upper bound for the complete serialized request, including chat template.
    input_bound: Callable[[bytes], int] = field(repr=False)
    test_transport: httpx2.MockTransport | None = field(default=None, repr=False)
    diagnostic_transport: DiagnosticTransport | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.model_id) is not str
            or self.model_id != MODEL_ID
            or type(self.api_key) is not str
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", self.api_key)
            or not callable(self.input_bound)
            or (
                self.diagnostic_transport is not None
                and (
                    type(self.diagnostic_transport) is not DiagnosticTransport
                    or self.test_transport is not None
                )
            )
            or (
                self.test_transport is not None
                and type(self.test_transport) is not httpx2.MockTransport
            )
        ):
            raise ValueError("INVALID_CLOUD_PROFILE")

    async def propose(self, request: ModelInput) -> ModelReply:
        if type(request) is not ModelInput:
            raise ModelUnavailable("INVALID_MODEL_INPUT")
        try:
            deadline = monotonic() + request.deadline_remaining_ms / 1000

            def remaining() -> float:
                seconds = deadline - monotonic()
                if seconds <= 0:
                    raise TimeoutError
                return seconds

            payload = _payload(request)
            try:
                bound = self.input_bound(payload)
            except Exception:
                raise ModelUnavailable("INPUT_LIMIT") from None
            if type(bound) is not int or not 0 < bound <= request.max_input_tokens:
                raise ModelUnavailable("INPUT_LIMIT")
            async with (
                asyncio.timeout(remaining()),
                httpx2.AsyncClient(
                    transport=self.diagnostic_transport
                    if self.diagnostic_transport is not None
                    else self.test_transport
                    if self.test_transport is not None
                    else httpx2.AsyncHTTPTransport(retries=0, trust_env=False),
                    follow_redirects=False,
                    trust_env=False,
                    timeout=remaining(),
                ) as client,
            ):
                response = await client.post(
                    ENDPOINT,
                    content=payload,
                    timeout=remaining(),
                    headers={
                        "Authorization": "Bearer " + self.api_key,
                        "Content-Type": "application/json",
                    },
                )
            remaining()
            if response.status_code != 200:
                raise ModelUnavailable(f"CLOUD_HTTP_{response.status_code}")
            reply = _reply(response.content, request)
            remaining()
            return reply
        except (TimeoutError, httpx2.TimeoutException):
            raise ModelUnavailable("CLOUD_TIMEOUT") from None
        except (httpx2.HTTPError, OSError, ValueError, RecursionError, OverflowError):
            raise ModelUnavailable("CLOUD_UNAVAILABLE") from None
