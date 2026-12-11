"""An exact approved email Mind reply gets one immutable operator decision."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DatabaseError

from app.auth import OperatorPrincipal
from app.email_operator_accounts import EmailOperatorAccountStore
from app.email_reply_intents import EmailReplyIntentStore
from app.main import create_app
from app.models import EmailReplyDecisionRecord, EmailReplyIntentRecord
from tests.test_email_verified_ingress import (
    CONNECTOR,
    SECRET,
    Provider,
    mock_email_network,
    setup,
)

OPERATOR = OperatorPrincipal()


def admitted(monkeypatch, settings, database, *, provider="gmail"):
    mock_email_network(monkeypatch, provider)
    model = Provider()
    client = TestClient(create_app(settings, provider=model))
    client.__enter__()
    adapter, ingress = setup(database, client.app.state.mind, provider)
    asyncio.run(
        adapter.approve(
            "message-1",
            expected_message_fingerprint=ingress.message_fingerprint(),
            expected_text_sha256=ingress.text_sha256,
            principal=OPERATOR,
            microsoft_id_is_immutable=provider == "microsoft",
        )
    )
    turn = asyncio.run(
        adapter.admit("message-1", microsoft_id_is_immutable=provider == "microsoft")
    )
    return client, turn, ingress


def approve_reply(store, intent_fingerprint, *, recipient="sender@example.com", provider="gmail"):
    return asyncio.run(
        store.approve(
            intent_fingerprint,
            provider=provider,
            provider_message_id="message-1",
            access_token="test-token",
            account_secret=SECRET,
            connector_identity=CONNECTOR,
            expected_recipient=recipient,
            expected_mailbox="zelo@example.com",
            expected_parent_message_id="<message@example.com>",
            expected_subject=None,
            principal=OPERATOR,
            microsoft_id_is_immutable=provider == "microsoft",
        )
    )


def test_prepared_reply_and_decision_are_exact_and_idempotent(monkeypatch, settings, database):
    client, turn, ingress = admitted(monkeypatch, settings, database)
    try:
        store = EmailReplyIntentStore(database)
        prepared, created = store.prepare(turn.id, principal=OPERATOR)
        assert created
        assert prepared.verified_message_fingerprint == ingress.message_fingerprint()
        assert prepared.conversation_turn_id == turn.id
        assert prepared.account_key == ingress.account_key
        assert prepared.recipient_key == ingress.sender_key
        assert prepared.thread_key == ingress.thread_key
        assert not prepared.transport_authority
        assert store.prepare(turn.id, principal=OPERATOR) == (prepared, False)
        with pytest.raises(ValueError, match="email_reply_source_changed"):
            approve_reply(store, prepared.intent_fingerprint, recipient="other@example.com")
        decision, created = approve_reply(store, prepared.intent_fingerprint)
        assert created and decision.decision == "approve"
        assert decision.recipient_key == ingress.sender_key
        assert decision.mailbox_address_key and decision.parent_message_key
        assert decision.subject_sha256
        assert not decision.transport_authority
        assert approve_reply(store, prepared.intent_fingerprint) == (decision, False)
        with pytest.raises(ValueError, match="email_reply_decision_conflict"):
            store.decide(prepared.intent_fingerprint, "reject", principal=OPERATOR)
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailReplyIntentRecord)) == 1
            assert session.scalar(select(func.count()).select_from(EmailReplyDecisionRecord)) == 1
    finally:
        client.__exit__(None, None, None)


def test_revocation_refuses_prepare_and_decision(monkeypatch, settings, database):
    client, turn, ingress = admitted(monkeypatch, settings, database)
    try:
        store = EmailReplyIntentStore(database)
        prepared, _ = store.prepare(turn.id, principal=OPERATOR)
        EmailOperatorAccountStore(database).revoke(
            account_key=ingress.account_key, principal=OPERATOR
        )
        with pytest.raises(PermissionError, match="email_reply_account_revoked"):
            store.prepare(turn.id, principal=OPERATOR)
        with pytest.raises(PermissionError, match="email_reply_account_revoked"):
            approve_reply(store, prepared.intent_fingerprint)
    finally:
        client.__exit__(None, None, None)


def test_unlinked_turn_and_forged_decision_refuse(monkeypatch, settings, database):
    client, turn, _ = admitted(monkeypatch, settings, database)
    try:
        store = EmailReplyIntentStore(database)
        with pytest.raises(LookupError, match="email_reply_turn_not_found"):
            store.prepare("missing-turn", principal=OPERATOR)
        with pytest.raises(LookupError, match="email_reply_intent_not_found"):
            store.decide("a" * 64, "reject", principal=OPERATOR)
        prepared, _ = store.prepare(turn.id, principal=OPERATOR)
        rejected, created = store.decide(prepared.intent_fingerprint, "reject", principal=OPERATOR)
        assert created and rejected.recipient_key is None
        with pytest.raises(ValueError, match="email_reply_decision_conflict"):
            approve_reply(store, prepared.intent_fingerprint)
        with database.transaction() as session, pytest.raises(DatabaseError):
            session.execute(
                text(
                    "UPDATE email_reply_intents SET text_sha256=:changed "
                    "WHERE intent_fingerprint=:intent"
                ),
                {"changed": "b" * 64, "intent": prepared.intent_fingerprint},
            )
    finally:
        client.__exit__(None, None, None)
