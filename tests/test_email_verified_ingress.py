"""Connected email reads admit only selected, reply-only Mind turns."""

import asyncio
import base64
import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import ChannelThreadBindingSpec
from app.email_connected_ingress import read_connected_email_ingress
from app.email_operator_accounts import EmailOperatorAccountStore
from app.email_verified_ingress import VerifiedEmailTextAdmission
from app.gateway import ModelResult
from app.main import create_app
from app.models import ConversationTurn, VerifiedEmailIngressRecord

_REAL_ASYNC_CLIENT = httpx.AsyncClient
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
SECRET = b"s" * 32
CONNECTOR = "a" * 64
OPERATOR = OperatorPrincipal()
MIME = (
    b"From: Sender <sender@example.com>\r\n"
    b"Message-ID: <message@example.com>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\nHello from email.\r\n"
)


class Provider:
    def __init__(self, action=None):
        self.action = action or {"type": "reply", "content": "Private reply"}
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.block = False

    async def generate(self, request):
        self.calls += 1
        if self.block:
            self.entered.set()
            await self.release.wait()
        return ModelResult(text=json.dumps(self.action), provider="fake", model_id=request.model_id)

    async def models(self):
        return ["qwen3:4b-instruct"]


def mock_email_network(
    monkeypatch,
    provider,
    *,
    changed=False,
    profile_changed=False,
    sender_changed=False,
    redirect_profile=False,
    references_changed=False,
):
    paths = []
    mime = MIME.replace(b"sender@example.com", b"other@example.com") if sender_changed else MIME
    if changed:
        mime = mime.replace(b"Hello from email.", b"Changed email.")
    if references_changed:
        mime = mime.replace(
            b"Content-Type: text/plain; charset=utf-8\r\n",
            b"References: <ancestor@example.com>\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n",
        )

    def handle(request):
        paths.append((str(request.url), dict(request.headers)))
        assert request.headers["authorization"] == "Bearer test-token"
        if provider == "microsoft":
            assert request.headers["prefer"] == 'IdType="ImmutableId"'
        if provider == "gmail":
            if request.url.path.endswith("/profile"):
                if redirect_profile:
                    return httpx.Response(302, headers={"Location": "https://evil.example/"})
                address = "other@example.com" if profile_changed else "zelo@example.com"
                return httpx.Response(200, json={"emailAddress": address})
            return httpx.Response(
                200,
                json={
                    "id": "message-1",
                    "threadId": "thread-1",
                    "internalDate": str(int(NOW.timestamp() * 1000)),
                    "raw": base64.urlsafe_b64encode(mime).decode().rstrip("="),
                },
            )
        if request.url.path == "/v1.0/me":
            if redirect_profile:
                return httpx.Response(302, headers={"Location": "https://evil.example/"})
            return httpx.Response(
                200,
                json={
                    "id": "other-account" if profile_changed else "account-1",
                    "mail": "zelo@example.com",
                },
            )
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=mime)
        return httpx.Response(
            200,
            json={
                "id": "message-1",
                "conversationId": "thread-1",
                "internetMessageId": "<message@example.com>",
                "receivedDateTime": NOW.isoformat().replace("+00:00", "Z"),
            },
        )

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr("app.email_connected_ingress.httpx.AsyncClient", client)
    return paths


def setup(database, mind, provider, *, select=True, bind=True):
    connected = asyncio.run(
        read_connected_email_ingress(
            provider=provider,
            provider_message_id="message-1",
            access_token="test-token",
            account_secret=SECRET,
            microsoft_id_is_immutable=provider == "microsoft",
        )
    )
    ingress = connected.ingress
    conversation = mind.create()
    if select:
        EmailOperatorAccountStore(database).select(
            account_key=ingress.account_key,
            connector_identity=CONNECTOR,
            principal=OPERATOR,
        )
    if bind:
        ChannelBindingStore(database).bind_thread(
            ChannelThreadBindingSpec(
                channel="email",
                account_key=ingress.account_key,
                sender_key=ingress.sender_key,
                thread_key=ingress.thread_key,
            ),
            conversation_id=conversation.id,
            principal=OPERATOR,
        )
    adapter = VerifiedEmailTextAdmission(
        mind,
        provider=provider,
        access_token="test-token",
        account_secret=SECRET,
        connector_identity=CONNECTOR,
        clock=lambda: NOW,
    )
    return adapter, ingress


def counts(database):
    with database.read() as session:
        return (
            session.scalar(select(func.count()).select_from(VerifiedEmailIngressRecord)),
            session.scalar(select(func.count()).select_from(ConversationTurn)),
        )


def test_microsoft_requires_immutable_id_source_before_network(monkeypatch):
    paths = mock_email_network(monkeypatch, "microsoft")
    with pytest.raises(ValueError, match="identifier_kind_invalid"):
        asyncio.run(
            read_connected_email_ingress(
                provider="microsoft",
                provider_message_id="message-1",
                access_token="test-token",
                account_secret=SECRET,
            )
        )
    assert paths == []


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_connected_read_refuses_profile_redirect(monkeypatch, provider):
    paths = mock_email_network(monkeypatch, provider, redirect_profile=True)
    with pytest.raises(ValueError, match="email_provider_response_invalid"):
        asyncio.run(
            read_connected_email_ingress(
                provider=provider,
                provider_message_id="message-1",
                access_token="test-token",
                account_secret=SECRET,
                microsoft_id_is_immutable=provider == "microsoft",
            )
        )
    assert len(paths) == 1


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_connected_email_admits_one_reply_and_exact_retry(
    monkeypatch, settings, database, provider
):
    paths = mock_email_network(monkeypatch, provider)
    model = Provider()
    with TestClient(create_app(settings, provider=model)) as client:
        adapter, ingress = setup(database, client.app.state.mind, provider)
        approved, created = asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
                microsoft_id_is_immutable=provider == "microsoft",
            )
        )
        assert approved == ingress.message_fingerprint() and created
        assert asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
                microsoft_id_is_immutable=provider == "microsoft",
            )
        ) == (approved, False)
        first = asyncio.run(
            adapter.admit("message-1", microsoft_id_is_immutable=provider == "microsoft")
        )
        repeated = asyncio.run(
            adapter.admit("message-1", microsoft_id_is_immutable=provider == "microsoft")
        )
        assert repeated.id == first.id
        assert first.user_content == "Hello from email."
        assert first.assistant_content == "Private reply"
        assert first.core_task is None
        assert model.calls == 1
        assert counts(database) == (1, 1)
        with database.read() as session:
            row = session.get(VerifiedEmailIngressRecord, ingress.message_fingerprint())
            assert row.conversation_turn_id == first.id
            assert row.connector_identity == CONNECTOR
        assert len(paths) == (10 if provider == "gmail" else 15)
        assert {httpx.URL(url).host for url, _ in paths} == {
            "gmail.googleapis.com" if provider == "gmail" else "graph.microsoft.com"
        }
        assert {httpx.URL(url).path for url, _ in paths} == (
            {
                "/gmail/v1/users/me/profile",
                "/gmail/v1/users/me/messages/message-1",
            }
            if provider == "gmail"
            else {
                "/v1.0/me",
                "/v1.0/me/messages/message-1",
                "/v1.0/me/messages/message-1/$value",
            }
        )


@pytest.mark.parametrize("missing", ["account", "binding", "profile", "connector"])
def test_account_thread_profile_and_connector_refuse(monkeypatch, settings, database, missing):
    mock_email_network(monkeypatch, "gmail")
    model = Provider()
    with TestClient(create_app(settings, provider=model)) as client:
        adapter, ingress = setup(
            database,
            client.app.state.mind,
            "gmail",
            select=missing != "account",
            bind=missing != "binding",
        )
        if missing == "profile":
            mock_email_network(monkeypatch, "gmail", profile_changed=True)
        if missing == "connector":
            object.__setattr__(adapter, "connector_identity", "b" * 64)
        with pytest.raises((PermissionError, ValueError), match="email_"):
            asyncio.run(
                adapter.approve(
                    "message-1",
                    expected_message_fingerprint=ingress.message_fingerprint(),
                    expected_text_sha256=ingress.text_sha256,
                    principal=OPERATOR,
                )
            )
        assert model.calls == 0
        assert counts(database) == (0, 0)


def test_revocation_during_model_generation_refuses_commit(monkeypatch, settings, database):
    mock_email_network(monkeypatch, "gmail")
    model = Provider()
    model.block = True
    with TestClient(create_app(settings, provider=model)) as client:
        adapter, ingress = setup(database, client.app.state.mind, "gmail")
        asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
            )
        )

        async def race():
            pending = asyncio.create_task(adapter.admit("message-1"))
            await asyncio.wait_for(model.entered.wait(), 5)
            EmailOperatorAccountStore(database).revoke(
                account_key=ingress.account_key, principal=OPERATOR
            )
            model.release.set()
            with pytest.raises(PermissionError, match="email_account_revoked"):
                await pending

        asyncio.run(race())
        assert counts(database) == (0, 0)


def test_observed_message_requires_explicit_exact_approval(monkeypatch, settings, database):
    mock_email_network(monkeypatch, "gmail")
    model = Provider()
    with TestClient(create_app(settings, provider=model)) as client:
        adapter, ingress = setup(database, client.app.state.mind, "gmail")
        ChannelBindingStore(database).observe_unverified(ingress, principal=OPERATOR)
        with pytest.raises(PermissionError, match="email_inbound_approval_required"):
            asyncio.run(adapter.admit("message-1"))
        assert model.calls == 0
        asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
            )
        )
        asyncio.run(adapter.admit("message-1"))
        assert model.calls == 1
        assert counts(database) == (1, 1)


def test_conflicting_observation_with_same_provider_key_blocks_approval(
    monkeypatch, settings, database
):
    mock_email_network(monkeypatch, "gmail")
    model = Provider()
    with TestClient(create_app(settings, provider=model)) as client:
        mind = client.app.state.mind
        adapter, ingress = setup(database, mind, "gmail")
        ChannelBindingStore(database).observe_unverified(ingress, principal=OPERATOR)
        mock_email_network(monkeypatch, "gmail", sender_changed=True)
        _, altered = setup(database, mind, "gmail")
        ChannelBindingStore(database).observe_unverified(altered, principal=OPERATOR)
        assert altered.message_key == ingress.message_key
        mock_email_network(monkeypatch, "gmail")
        with pytest.raises(ValueError, match="email_unverified_observation_conflict"):
            asyncio.run(
                adapter.approve(
                    "message-1",
                    expected_message_fingerprint=ingress.message_fingerprint(),
                    expected_text_sha256=ingress.text_sha256,
                    principal=OPERATOR,
                )
            )
        assert model.calls == 0
        assert counts(database) == (0, 0)


def test_digest_approval_is_required_and_cannot_follow_changed_sender(
    monkeypatch, settings, database
):
    mock_email_network(monkeypatch, "gmail")
    model = Provider()
    with TestClient(create_app(settings, provider=model)) as client:
        mind = client.app.state.mind
        adapter, ingress = setup(database, mind, "gmail")
        with pytest.raises(PermissionError, match="email_inbound_approval_required"):
            asyncio.run(adapter.admit("message-1"))
        with pytest.raises(ValueError, match="email_approval_digest_mismatch"):
            asyncio.run(
                adapter.approve(
                    "message-1",
                    expected_message_fingerprint=ingress.message_fingerprint(),
                    expected_text_sha256="0" * 64,
                    principal=OPERATOR,
                )
            )
        assert model.calls == 0
        asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
            )
        )
        asyncio.run(adapter.admit("message-1"))
        mock_email_network(monkeypatch, "gmail", sender_changed=True)
        second, changed_ingress = setup(database, mind, "gmail")
        assert changed_ingress.message_key == ingress.message_key
        assert changed_ingress.conversation_fingerprint() != ingress.conversation_fingerprint()
        with pytest.raises(ValueError, match="email_approval_fingerprint_mismatch"):
            asyncio.run(
                second.approve(
                    "message-1",
                    expected_message_fingerprint=ingress.message_fingerprint(),
                    expected_text_sha256=ingress.text_sha256,
                    principal=OPERATOR,
                )
            )
        with pytest.raises(ValueError, match="email_message_replay_conflict"):
            asyncio.run(
                second.approve(
                    "message-1",
                    expected_message_fingerprint=changed_ingress.message_fingerprint(),
                    expected_text_sha256=changed_ingress.text_sha256,
                    principal=OPERATOR,
                )
            )
        assert counts(database) == (1, 1)


def test_edit_and_task_action_refuse_second_or_any_turn(monkeypatch, settings, database):
    mock_email_network(monkeypatch, "gmail")
    model = Provider()
    with TestClient(create_app(settings, provider=model)) as client:
        adapter, ingress = setup(database, client.app.state.mind, "gmail")
        asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
            )
        )
        asyncio.run(adapter.admit("message-1"))
        mock_email_network(monkeypatch, "gmail", changed=True)
        with pytest.raises(ValueError, match="email_inbound_approval_conflict"):
            asyncio.run(adapter.admit("message-1"))
        assert counts(database) == (1, 1)

    mock_email_network(monkeypatch, "microsoft")
    model = Provider(
        {
            "type": "core_task",
            "content": "Run it",
            "task": {"kind": "echo", "payload": {"text": "danger"}},
        }
    )
    with TestClient(create_app(settings, provider=model)) as client:
        adapter, ingress = setup(database, client.app.state.mind, "microsoft")
        asyncio.run(
            adapter.approve(
                "message-1",
                expected_message_fingerprint=ingress.message_fingerprint(),
                expected_text_sha256=ingress.text_sha256,
                principal=OPERATOR,
                microsoft_id_is_immutable=True,
            )
        )
        with pytest.raises(PermissionError, match="email_reply_only"):
            asyncio.run(adapter.admit("message-1", microsoft_id_is_immutable=True))
        assert counts(database) == (1, 1)
