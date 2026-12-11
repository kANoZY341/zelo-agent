"""A one-use claim precedes one fixed-host send and bounded response record."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import func, select

from app.email_reply_intents import EmailReplyIntentStore
from app.email_send_attempt import EmailSendAttemptStore
from app.email_send_client import _post_once, send_one_approved_email_reply
from app.email_send_response_store import EmailSendResponseStore
from app.models import EmailSendAttemptRecord, EmailSendResponseRecord
from tests.test_email_reply_intents import OPERATOR, admitted, approve_reply
from tests.test_email_send_attempt import claim
from tests.test_email_verified_ingress import CONNECTOR, SECRET

_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_send_claims_before_one_post_and_records_acceptance_shape(
    monkeypatch, settings, database, provider
):
    client, turn, ingress = admitted(monkeypatch, settings, database, provider=provider)
    try:
        intents = EmailReplyIntentStore(database)
        intent, _ = intents.prepare(turn.id, principal=OPERATOR)
        approve_reply(intents, intent.intent_fingerprint, provider=provider)
        posts = []

        async def fake_post(*, url, token, content_type, body):
            posts.append((url, token, content_type, body))
            with database.read() as session:
                assert session.get(EmailSendAttemptRecord, intent.intent_fingerprint) is not None
            return (
                (200, b'{"id":"sent-1","threadId":"thread-1"}')
                if provider == "gmail"
                else (202, b"")
            )

        monkeypatch.setattr("app.email_send_client._post_once", fake_post)

        async def send():
            return await send_one_approved_email_reply(
                database,
                intent.intent_fingerprint,
                provider=provider,
                provider_message_id="message-1",
                access_token="test-token",
                account_secret=SECRET,
                connector_identity=CONNECTOR,
                principal=OPERATOR,
                microsoft_id_is_immutable=provider == "microsoft",
            )

        observed = asyncio.run(send())
        assert observed.outcome == "accepted_shape"
        assert not observed.delivery_confirmed and not observed.transport_authority
        if provider == "gmail":
            assert observed.response_message_key is not None
            assert observed.response_thread_key == ingress.thread_key
        else:
            assert observed.response_message_key is None
            assert observed.response_thread_key is None
        assert len(posts) == 1
        assert posts[0][1] == "test-token"
        assert posts[0][0].startswith("https://")
        with pytest.raises(PermissionError, match="email_send_attempt_already_claimed"):
            asyncio.run(send())
        assert len(posts) == 1
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailSendAttemptRecord)) == 1
            assert session.scalar(select(func.count()).select_from(EmailSendResponseRecord)) == 1
    finally:
        client.__exit__(None, None, None)


def test_uncertain_no_response_is_retained_without_retry(monkeypatch, settings, database):
    client, turn, _ = admitted(monkeypatch, settings, database)
    try:
        intents = EmailReplyIntentStore(database)
        intent, _ = intents.prepare(turn.id, principal=OPERATOR)
        approve_reply(intents, intent.intent_fingerprint)
        posts = []

        async def no_response(**kwargs):
            posts.append(kwargs)
            return None, None

        monkeypatch.setattr("app.email_send_client._post_once", no_response)
        observed = asyncio.run(
            send_one_approved_email_reply(
                database,
                intent.intent_fingerprint,
                provider="gmail",
                provider_message_id="message-1",
                access_token="test-token",
                account_secret=SECRET,
                connector_identity=CONNECTOR,
                principal=OPERATOR,
            )
        )
        assert observed.outcome == "no_response"
        assert observed.http_status is None and len(posts) == 1
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailSendResponseRecord)) == 1
    finally:
        client.__exit__(None, None, None)


def test_post_once_uses_fixed_request_and_refuses_oversized_body(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"x" * 8200)

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.email_send_client.httpx.AsyncClient", client)
    status, body = asyncio.run(
        _post_once(
            url="https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            token="test-token",
            content_type="application/json",
            body=json.dumps({"raw": "test"}).encode(),
        )
    )
    assert (status, body) == (200, b"\x00")
    assert len(requests) == 1
    request = requests[0]
    assert request.url.host == "gmail.googleapis.com"
    assert request.headers["authorization"] == "Bearer test-token"
    assert request.method == "POST"
    with pytest.raises(ValueError, match="email_send_url_invalid"):
        asyncio.run(
            _post_once(
                url="https://other.example/send",
                token="test-token",
                content_type="application/json",
                body=b"{}",
            )
        )
    assert len(requests) == 1


def test_gmail_response_thread_mismatch_is_not_acceptance(monkeypatch, settings, database):
    client, turn, _ = admitted(monkeypatch, settings, database)
    try:
        intents = EmailReplyIntentStore(database)
        intent, _ = intents.prepare(turn.id, principal=OPERATOR)
        approve_reply(intents, intent.intent_fingerprint)
        claim(EmailSendAttemptStore(database), intent.intent_fingerprint, provider="gmail")
        observed = EmailSendResponseStore(database).observe(
            intent.intent_fingerprint,
            provider="gmail",
            account_secret=SECRET,
            http_status=200,
            response_body=b'{"id":"sent-1","threadId":"other-thread"}',
            principal=OPERATOR,
        )
        assert observed.outcome == "invalid_success_shape"
        assert observed.response_message_key is None
        assert observed.response_thread_key is None
    finally:
        client.__exit__(None, None, None)
