"""Selected email observations stay atomic, opaque and unverified."""

import asyncio
import base64
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import ChannelThreadBindingSpec
from app.email_candidate_observation import EmailCandidateObservationStore
from app.email_ingress_candidate import read_untrusted_email_ingress_candidate
from app.email_operator_accounts import EmailOperatorAccountStore
from app.models import (
    ChannelIngressObservationRecord,
    Conversation,
    ConversationTurn,
    EmailThreadHintRecord,
)

SECRET = b"s" * 32
CONNECTOR = "b" * 64
OPERATOR = OperatorPrincipal()
MESSAGE = (
    b"From: Sender <sender@example.com>\r\n"
    b"Message-ID: <hello@example.com>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\nPrivate inbound text.\r\n"
)


def candidate(provider="gmail", *, message_id="message-1", thread_id="thread-1"):
    def handler(request):
        if provider == "gmail":
            if request.url.path.endswith("/profile"):
                return httpx.Response(200, json={"emailAddress": "zelo@example.com"})
            return httpx.Response(
                200,
                json={
                    "id": message_id,
                    "threadId": thread_id,
                    "internalDate": "1764870000000",
                    "raw": base64.urlsafe_b64encode(MESSAGE).decode().rstrip("="),
                },
            )
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json={"id": "account-1", "mail": "zelo@example.com"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=MESSAGE)
        return httpx.Response(
            200,
            json={
                "id": message_id,
                "conversationId": thread_id,
                "internetMessageId": "<hello@example.com>",
                "receivedDateTime": "2026-12-05T12:00:00Z",
            },
        )

    return asyncio.run(
        read_untrusted_email_ingress_candidate(
            provider=provider,
            provider_message_id=message_id,
            access_token="mock-token",
            account_secret=SECRET,
            transport=httpx.MockTransport(handler),
            microsoft_id_is_immutable=provider == "microsoft",
        )
    )


def select_and_bind(database, item, *, select=True, bind=True):
    if select:
        EmailOperatorAccountStore(database).select(
            account_key=item.ingress.account_key,
            connector_identity=CONNECTOR,
            principal=OPERATOR,
        )
    if bind:
        with database.transaction() as session:
            conversation = Conversation(title="Email fixture")
            session.add(conversation)
            session.flush()
            conversation_id = conversation.id
        identity = ChannelThreadBindingSpec(
            channel="email",
            account_key=item.ingress.account_key,
            sender_key=item.ingress.sender_key,
            thread_key=item.ingress.thread_key,
        )
        ChannelBindingStore(database).bind_thread(
            identity, conversation_id=conversation_id, principal=OPERATOR
        )


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_selected_candidate_records_only_opaque_metadata_and_exact_repeats(database, provider):
    item = candidate(provider)
    select_and_bind(database, item)
    store = EmailCandidateObservationStore(database)
    first = store.observe(item, connector_identity=CONNECTOR, principal=OPERATOR)
    assert first.message_created and first.hints_created
    assert first.message.state == "unverified"
    assert not first.message.mind_executed and not first.message.delivery_authority
    assert not first.hints.provider_authenticated and not first.hints.thread_verified
    assert not first.provider_authenticated
    assert not first.mind_admission_authority and not first.delivery_authority
    repeated = store.observe(item, connector_identity=CONNECTOR, principal=OPERATOR)
    assert not repeated.message_created and not repeated.hints_created
    assert repeated.message == first.message
    assert repeated.hints == first.hints
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(ChannelIngressObservationRecord)) == 1
        )
        assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 1
        assert session.scalar(select(func.count()).select_from(ConversationTurn)) == 0
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{database.path}{suffix}")
        if path.exists():
            assert b"Private inbound text" not in path.read_bytes()
            assert b"sender@example.com" not in path.read_bytes()


def test_unselected_revoked_and_wrong_connector_refuse_without_observation(database):
    item = candidate()
    select_and_bind(database, item, select=False)
    store = EmailCandidateObservationStore(database)
    with pytest.raises(PermissionError, match="account_not_selected"):
        store.observe(item, connector_identity=CONNECTOR, principal=OPERATOR)
    EmailOperatorAccountStore(database).select(
        account_key=item.ingress.account_key, connector_identity=CONNECTOR, principal=OPERATOR
    )
    with pytest.raises(PermissionError, match="connector_mismatch"):
        store.observe(item, connector_identity="c" * 64, principal=OPERATOR)
    EmailOperatorAccountStore(database).revoke(
        account_key=item.ingress.account_key, principal=OPERATOR
    )
    with pytest.raises(PermissionError, match="account_revoked"):
        store.observe(item, connector_identity=CONNECTOR, principal=OPERATOR)
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(ChannelIngressObservationRecord)) == 0
        )
        assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 0


def test_unbound_or_forged_candidate_cannot_observe(database):
    item = candidate()
    select_and_bind(database, item, bind=False)
    store = EmailCandidateObservationStore(database)
    with pytest.raises(ValueError, match="channel_thread_unbound"):
        store.observe(item, connector_identity=CONNECTOR, principal=OPERATOR)
    altered = replace(item, mailbox=replace(item.mailbox, account_key="c" * 64))
    with pytest.raises(ValueError, match="email_candidate_identity_invalid"):
        store.observe(altered, connector_identity=CONNECTOR, principal=OPERATOR)
    object.__setattr__(item, "provider_authenticated", True)
    with pytest.raises(ValueError, match="email_candidate_invalid"):
        store.observe(item, connector_identity=CONNECTOR, principal=OPERATOR)
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(ChannelIngressObservationRecord)) == 0
        )


def test_ancestry_conflict_rolls_back_new_provider_observation(database):
    first = candidate()
    select_and_bind(database, first)
    store = EmailCandidateObservationStore(database)
    store.observe(first, connector_identity=CONNECTOR, principal=OPERATOR)
    second = candidate(message_id="message-2", thread_id="thread-2")
    select_and_bind(database, second)
    with pytest.raises(ValueError, match="email_thread_hint_replay_conflict"):
        store.observe(second, connector_identity=CONNECTOR, principal=OPERATOR)
    with database.read() as session:
        assert (
            session.scalar(select(func.count()).select_from(ChannelIngressObservationRecord)) == 1
        )
        assert session.scalar(select(func.count()).select_from(EmailThreadHintRecord)) == 1
