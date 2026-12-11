"""One-use possible email send claim after an exact recipient decision."""

import hashlib
import hmac
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from app.auth import OperatorPrincipal
from app.channel_contracts import derive_opaque_channel_key
from app.email_connected_ingress import read_connected_email_ingress
from app.email_operator_accounts import _key
from app.email_provider_read import EmailProvider
from app.email_reply_intents import (
    EmailReplyIntentStore,
    _operator,
    _reply_subject,
)
from app.email_send_projection import UntrustedEmailSendProjection, project_untrusted_email_reply
from app.email_thread_hints import project_email_thread_hints
from app.models import EmailReplyDecisionRecord, EmailReplyIntentRecord, EmailSendAttemptRecord
from app.storage import SessionStore


@dataclass(frozen=True, repr=False)
class ClaimedEmailSendAttempt:
    intent_fingerprint: str
    claimed_at: datetime
    projection: UntrustedEmailSendProjection = field(repr=False)
    phase: Literal["send_outcome_unresolved"] = "send_outcome_unresolved"
    provider: EmailProvider = "gmail"
    send_may_have_occurred: bool = True
    automatic_retry_allowed: bool = False
    transport_authority: bool = False


class EmailSendAttemptStore:
    """Commit one unresolved attempt before a possible provider request."""

    def __init__(self, database: SessionStore) -> None:
        self.database = database
        self.replies = EmailReplyIntentStore(database)

    async def claim(
        self,
        intent_fingerprint: str,
        *,
        provider: EmailProvider,
        provider_message_id: str,
        access_token: str,
        account_secret: bytes,
        connector_identity: str,
        principal: OperatorPrincipal,
        microsoft_id_is_immutable: bool = False,
    ) -> ClaimedEmailSendAttempt:
        """Re-read source, compare approval, build MIME, then spend one claim."""

        _operator(principal)
        _key(intent_fingerprint)
        _key(connector_identity)
        connected = await read_connected_email_ingress(
            provider=provider,
            provider_message_id=provider_message_id,
            access_token=access_token,
            account_secret=account_secret,
            microsoft_id_is_immutable=microsoft_id_is_immutable,
        )
        with self.database.transaction() as session:
            intent = session.get(EmailReplyIntentRecord, intent_fingerprint)
            if intent is None:
                raise LookupError("email_reply_intent_not_found")
            verified, binding, reply = self.replies._current(session, intent.conversation_turn_id)
            self.replies._prepared(intent, verified, binding, reply)
            self.replies._check_connected(
                connected, verified, binding, account_secret, connector_identity
            )
            decision_row = session.get(EmailReplyDecisionRecord, intent_fingerprint)
            if decision_row is None:
                raise PermissionError("email_outbound_approval_required")
            decision = self.replies._decision(decision_row)
            if decision.decision != "approve":
                raise PermissionError("email_outbound_approval_required")
            mailbox_key = derive_opaque_channel_key(
                account_secret,
                channel="email",
                purpose="recipient",
                raw_identifier=f"{provider}:{connected.mailbox_address}",
            )
            parent_key = project_email_thread_hints(
                account_secret, message_id=connected.header_message_id
            ).message_key
            subject = _reply_subject(connected.subject)
            subject_sha256 = hashlib.sha256(subject.encode()).hexdigest()
            if any(
                not hmac.compare_digest(saved, actual)
                for saved, actual in (
                    (decision.recipient_key, binding.sender_key),
                    (decision.mailbox_address_key, mailbox_key),
                    (decision.parent_message_key, parent_key),
                    (decision.subject_sha256, subject_sha256),
                )
            ):
                raise PermissionError("email_outbound_source_mismatch")
            if session.get(EmailSendAttemptRecord, intent_fingerprint) is not None:
                raise PermissionError("email_send_attempt_already_claimed")
            domain = connected.mailbox_address.rsplit("@", 1)[1]
            outgoing_id = hmac.new(
                account_secret,
                b"zelo-email-outgoing-v1\x00" + intent_fingerprint.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            projection = project_untrusted_email_reply(
                provider=provider,
                sender=connected.mailbox_address,
                recipient=connected.sender_address,
                subject=subject,
                text=reply.text,
                message_id=f"<zelo.{outgoing_id}@{domain}>",
                parent_message_id=connected.header_message_id,
                references=connected.header_message_id,
                sent_at=datetime.now(UTC),
                gmail_thread_id=connected.provider_thread_id if provider == "gmail" else None,
            )
            row = EmailSendAttemptRecord(
                intent_fingerprint=intent_fingerprint,
                operator_id=principal.subject,
                phase="send_outcome_unresolved",
                provider=provider,
                send_may_have_occurred=True,
                automatic_retry_allowed=False,
                transport_authority=False,
            )
            session.add(row)
            session.flush()
            return ClaimedEmailSendAttempt(
                intent_fingerprint=intent_fingerprint,
                claimed_at=row.claimed_at,
                projection=projection,
                provider=provider,
            )
