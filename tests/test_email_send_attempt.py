"""One approved email reply can spend at most one possible send claim."""

import asyncio
import base64
import json
from email import policy
from email.parser import BytesParser

import pytest
from sqlalchemy import func, select

from app.email_operator_accounts import EmailOperatorAccountStore
from app.email_reply_intents import EmailReplyIntentStore
from app.email_send_attempt import EmailSendAttemptStore
from app.models import EmailSendAttemptRecord
from tests.test_email_reply_intents import OPERATOR, admitted, approve_reply
from tests.test_email_verified_ingress import CONNECTOR, SECRET, mock_email_network


def claim(store, intent, *, provider):
    return asyncio.run(
        store.claim(
            intent,
            provider=provider,
            provider_message_id="message-1",
            access_token="test-token",
            account_secret=SECRET,
            connector_identity=CONNECTOR,
            principal=OPERATOR,
            microsoft_id_is_immutable=provider == "microsoft",
        )
    )


@pytest.mark.parametrize("provider", ["gmail", "microsoft"])
def test_claim_builds_exact_mime_once(monkeypatch, settings, database, provider):
    client, turn, ingress = admitted(monkeypatch, settings, database, provider=provider)
    try:
        intent, _ = EmailReplyIntentStore(database).prepare(turn.id, principal=OPERATOR)
        approve_reply(EmailReplyIntentStore(database), intent.intent_fingerprint, provider=provider)
        claimed = claim(
            EmailSendAttemptStore(database), intent.intent_fingerprint, provider=provider
        )
        assert claimed.phase == "send_outcome_unresolved"
        assert claimed.send_may_have_occurred and not claimed.automatic_retry_allowed
        assert not claimed.transport_authority
        projection = claimed.projection
        assert not projection.send_authority and not projection.delivery_authority
        assert projection.url == (
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
            if provider == "gmail"
            else "https://graph.microsoft.com/v1.0/me/sendMail"
        )
        if provider == "gmail":
            payload = json.loads(projection.body)
            assert payload["threadId"] == "thread-1"
            raw = base64.urlsafe_b64decode(payload["raw"] + "=" * (-len(payload["raw"]) % 4))
        else:
            raw = base64.b64decode(projection.body, validate=True)
        message = BytesParser(policy=policy.default).parsebytes(raw)
        assert str(message["From"]) == "zelo@example.com"
        assert str(message["To"]) == "sender@example.com"
        assert str(message["Subject"]) == "Re: (no subject)"
        assert str(message["In-Reply-To"]) == "<message@example.com>"
        assert str(message["References"]) == "<message@example.com>"
        assert message.get_content().strip() == "Private reply"
        assert ingress.account_key == intent.account_key
        with pytest.raises(PermissionError, match="email_send_attempt_already_claimed"):
            claim(EmailSendAttemptStore(database), intent.intent_fingerprint, provider=provider)
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailSendAttemptRecord)) == 1
    finally:
        client.__exit__(None, None, None)


def test_unreviewed_inbound_references_are_not_copied_into_reply(monkeypatch, settings, database):
    client, turn, ingress = admitted(monkeypatch, settings, database)
    try:
        intents = EmailReplyIntentStore(database)
        intent, _ = intents.prepare(turn.id, principal=OPERATOR)
        approve_reply(intents, intent.intent_fingerprint)
        mock_email_network(monkeypatch, "gmail", references_changed=True)
        claimed = claim(
            EmailSendAttemptStore(database), intent.intent_fingerprint, provider="gmail"
        )
        payload = json.loads(claimed.projection.body)
        raw = base64.urlsafe_b64decode(payload["raw"] + "=" * (-len(payload["raw"]) % 4))
        message = BytesParser(policy=policy.default).parsebytes(raw)
        assert str(message["References"]) == "<message@example.com>"
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailSendAttemptRecord)) == 1
    finally:
        client.__exit__(None, None, None)


def test_revocation_refuses_without_spending_claim(monkeypatch, settings, database):
    client, turn, ingress = admitted(monkeypatch, settings, database)
    try:
        intents = EmailReplyIntentStore(database)
        intent, _ = intents.prepare(turn.id, principal=OPERATOR)
        approve_reply(intents, intent.intent_fingerprint)
        EmailOperatorAccountStore(database).revoke(
            account_key=ingress.account_key, principal=OPERATOR
        )
        with pytest.raises(PermissionError, match="email_reply_account_revoked"):
            claim(EmailSendAttemptStore(database), intent.intent_fingerprint, provider="gmail")
        with database.read() as session:
            assert session.scalar(select(func.count()).select_from(EmailSendAttemptRecord)) == 0
    finally:
        client.__exit__(None, None, None)
