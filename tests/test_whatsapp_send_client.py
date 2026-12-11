"""Private one-use sender spends approval before one bounded Graph request."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth import OperatorPrincipal
from app.main import create_app
from app.models import WhatsAppSendAttemptRecord, WhatsAppSendResponseRecord
from app.whatsapp_reply_intents import WhatsAppReplyIntentStore
from app.whatsapp_send_client import send_one_approved_whatsapp_reply
from tests.test_whatsapp_send_attempt import _arguments, _prepared
from tests.test_whatsapp_send_response import _success_body
from tests.test_whatsapp_verified_ingress import Provider, body, setup, signed

TOKEN = "token-placeholder-abcdefghijklmnopqrstuvwxyz"


def send(database, fingerprint, transport, *, token=TOKEN, version="v24.0"):
    return asyncio.run(
        send_one_approved_whatsapp_reply(
            database,
            fingerprint,
            **_arguments(),
            access_token=token,
            graph_version=version,
            transport=transport,
        )
    )


def test_approved_reply_claims_before_one_request_and_observes_shape(settings, database):
    prepared, _, _ = _prepared(settings, database)
    seen = []

    def handler(request):
        seen.append(request)
        with database.read() as session:
            assert session.get(WhatsAppSendAttemptRecord, prepared.intent_fingerprint) is not None
        assert request.method == "POST"
        assert request.url.host == "graph.facebook.com"
        assert request.url.path == "/v24.0/987654321/messages"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["accept-encoding"] == "identity"
        payload = json.loads(request.content)
        assert payload == {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": "15550001111",
            "type": "text",
            "text": {"body": "Private reply"},
            "context": {"message_id": "wamid.HBgLNTQ5MTExAA=="},
        }
        return httpx.Response(
            200, content=_success_body(), headers={"content-type": "application/json"}
        )

    transport = httpx.MockTransport(handler)
    observed = send(database, prepared.intent_fingerprint, transport)
    assert observed.outcome == "success_shape"
    assert observed.response_message_key is not None
    assert not observed.delivery_confirmed
    assert not observed.transport_authority
    assert len(seen) == 1
    with pytest.raises(PermissionError, match="already_claimed"):
        send(database, prepared.intent_fingerprint, transport)
    assert len(seen) == 1
    with database.read() as session:
        assert session.scalar(select(func.count()).select_from(WhatsAppSendAttemptRecord)) == 1
        assert session.scalar(select(func.count()).select_from(WhatsAppSendResponseRecord)) == 1
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{database.path}{suffix}")
        if path.exists():
            assert TOKEN.encode() not in path.read_bytes()


def test_default_transport_uses_one_fixed_graph_request_without_proxy(
    settings, database, monkeypatch
):
    prepared, _, _ = _prepared(settings, database)
    seen = []
    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        assert not args
        assert kwargs["transport"] is None
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        kwargs["transport"] = httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(200, content=_success_body())
        )
        return real_client(**kwargs)

    monkeypatch.setattr("app.whatsapp_send_client.httpx.AsyncClient", client_factory)
    observed = asyncio.run(
        send_one_approved_whatsapp_reply(
            database,
            prepared.intent_fingerprint,
            **_arguments(),
            access_token=TOKEN,
            graph_version="v24.0",
        )
    )
    assert observed.outcome == "success_shape"
    assert len(seen) == 1
    assert str(seen[0].url) == "https://graph.facebook.com/v24.0/987654321/messages"


def test_rejected_reply_or_invalid_configuration_makes_no_request(settings, database):
    prepared, _, _ = _prepared(settings, database, decision="reject")
    seen = []
    transport = httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200))
    with pytest.raises(PermissionError):
        send(database, prepared.intent_fingerprint, transport)
    with database.read() as session:
        assert session.scalar(select(func.count()).select_from(WhatsAppSendAttemptRecord)) == 0
    with pytest.raises(ValueError, match="configuration_invalid"):
        send(database, prepared.intent_fingerprint, transport, token="bad")
    network_transport = httpx.AsyncHTTPTransport(proxy="http://127.0.0.1:12345", retries=3)
    try:
        with pytest.raises(ValueError, match="configuration_invalid"):
            send(database, prepared.intent_fingerprint, network_transport)
    finally:
        asyncio.run(network_transport.aclose())
    assert seen == []


def test_overlong_approved_reply_is_refused_before_claim(settings, database):
    provider = Provider(action={"type": "reply", "content": "x" * 4097})
    with TestClient(create_app(settings, provider=provider)) as client:
        adapter, _, _ = setup(database, client.app.state.mind)
        raw = body()
        turn = asyncio.run(adapter.admit(raw, signed(raw)))
        replies = WhatsAppReplyIntentStore(database)
        prepared, _ = replies.prepare(turn.id, principal=OperatorPrincipal())
        replies.decide(prepared.intent_fingerprint, "approve", principal=OperatorPrincipal())
    seen = []
    transport = httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200))
    with pytest.raises(ValueError, match="whatsapp_send_text_limit"):
        send(database, prepared.intent_fingerprint, transport)
    assert seen == []
    with database.read() as session:
        assert session.scalar(select(func.count()).select_from(WhatsAppSendAttemptRecord)) == 0


def test_connection_error_records_uncertain_send_and_never_retries(settings, database):
    prepared, _, _ = _prepared(settings, database)
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.ConnectError("connection closed", request=request)

    transport = httpx.MockTransport(handler)
    observed = send(database, prepared.intent_fingerprint, transport)
    assert observed.outcome == "no_response"
    assert observed.http_status is None
    assert not observed.delivery_confirmed
    with pytest.raises(PermissionError, match="already_claimed"):
        send(database, prepared.intent_fingerprint, transport)
    assert len(seen) == 1


def test_read_error_after_response_headers_keeps_send_uncertain(settings, database):
    prepared, _, _ = _prepared(settings, database)

    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            raise httpx.ReadTimeout("response interrupted")

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, stream=BrokenBody(), headers={"content-type": "application/json"}
        )
    )
    observed = send(database, prepared.intent_fingerprint, transport)
    assert observed.outcome == "no_response"
    assert observed.http_status is None


def test_cancellation_leaves_claim_spent_without_retry(settings, database):
    prepared, _, _ = _prepared(settings, database)
    entered = asyncio.Event()

    async def handler(request):
        entered.set()
        await asyncio.Event().wait()
        return httpx.Response(200, content=_success_body())

    transport = httpx.MockTransport(handler)

    async def scenario():
        task = asyncio.create_task(
            send_one_approved_whatsapp_reply(
                database,
                prepared.intent_fingerprint,
                **_arguments(),
                access_token=TOKEN,
                graph_version="v24.0",
                transport=transport,
            )
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    with database.read() as session:
        assert session.get(WhatsAppSendAttemptRecord, prepared.intent_fingerprint) is not None
        assert session.get(WhatsAppSendResponseRecord, prepared.intent_fingerprint) is None
    with pytest.raises(PermissionError, match="already_claimed"):
        send(
            database,
            prepared.intent_fingerprint,
            httpx.MockTransport(lambda r: httpx.Response(200)),
        )


def test_redirect_and_oversize_success_response_remain_non_delivery(settings, database):
    prepared, _, _ = _prepared(settings, database)
    seen = []

    def redirect(request):
        seen.append(request)
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    observed = send(database, prepared.intent_fingerprint, httpx.MockTransport(redirect))
    assert observed.outcome == "http_non_success"
    assert len(seen) == 1
    assert not observed.delivery_confirmed


def test_oversize_success_response_is_invalid_shape(settings, database):
    prepared, _, _ = _prepared(settings, database)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=b"x" * 8193,
            headers={"content-type": "application/json"},
        )
    )
    observed = send(database, prepared.intent_fingerprint, transport)
    assert observed.outcome == "invalid_success_shape"
    assert observed.response_message_key is None
