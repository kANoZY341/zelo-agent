"""Private operator email reply preparation and decision; no transport."""

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import (
    ChannelDeliveryIntent,
    channel_message_fingerprint,
    derive_opaque_channel_key,
)
from app.email_address import email_address
from app.email_connected_ingress import ConnectedEmailIngress, read_connected_email_ingress
from app.email_operator_accounts import EmailOperatorAccountStore, _key
from app.email_provider_read import EmailProvider
from app.email_send_projection import MAX_EMAIL_SUBJECT_BYTES
from app.email_thread_hints import _message_id, project_email_thread_hints
from app.mind import MindReplyAction
from app.models import (
    ChannelThreadBindingRecord,
    ConversationTurn,
    EmailInboundApprovalRecord,
    EmailOperatorAccountRevocationRecord,
    EmailOperatorAccountSelectionRecord,
    EmailReplyDecisionRecord,
    EmailReplyIntentRecord,
    VerifiedEmailIngressRecord,
)
from app.storage import SessionStore


def _operator(principal: OperatorPrincipal) -> None:
    if type(principal) is not OperatorPrincipal or principal.subject != "ahmad":
        raise PermissionError("email_reply_operator_required")


@dataclass(frozen=True)
class PreparedEmailReply:
    intent_fingerprint: str
    verified_message_fingerprint: str
    conversation_turn_id: str
    thread_fingerprint: str
    account_key: str
    recipient_key: str
    thread_key: str
    text_sha256: str
    prepared_at: datetime
    transport_authority: bool = False


@dataclass(frozen=True)
class EmailReplyDecision:
    intent_fingerprint: str
    decision: str
    decided_at: datetime
    recipient_key: str | None
    mailbox_address_key: str | None
    parent_message_key: str | None
    subject_sha256: str | None
    transport_authority: bool = False


def _reply_subject(value: str | None) -> str:
    subject = value if value is not None else "(no subject)"
    subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if (
        not subject
        or len(subject.encode("utf-8")) > MAX_EMAIL_SUBJECT_BYTES
        or any(ord(character) < 32 or ord(character) == 127 for character in subject)
    ):
        raise ValueError("email_reply_subject_invalid")
    return subject


class EmailReplyIntentStore:
    """Append one exact reply intent and one Ahmad decision after verified admission."""

    def __init__(self, database: SessionStore) -> None:
        self.database = database

    @staticmethod
    def _current(
        session: Session, turn_id: str
    ) -> tuple[VerifiedEmailIngressRecord, ChannelThreadBindingRecord, ChannelDeliveryIntent]:
        turn = session.get(ConversationTurn, turn_id)
        if turn is None:
            raise LookupError("email_reply_turn_not_found")
        verified = session.scalar(
            select(VerifiedEmailIngressRecord).where(
                VerifiedEmailIngressRecord.conversation_turn_id == turn_id
            )
        )
        if verified is None:
            raise PermissionError("email_reply_verified_ingress_required")
        if (
            channel_message_fingerprint(verified.thread_fingerprint, verified.message_key)
            != verified.message_fingerprint
        ):
            raise ValueError("email_reply_verified_identity_invalid")
        approval = session.get(EmailInboundApprovalRecord, verified.message_fingerprint)
        if approval is None or (
            approval.thread_fingerprint != verified.thread_fingerprint
            or approval.message_key != verified.message_key
            or approval.text_sha256 != verified.text_sha256
            or approval.provider_received_at != verified.provider_received_at
            or approval.connector_identity != verified.connector_identity
            or approval.operator_id != "ahmad"
        ):
            raise PermissionError("email_reply_inbound_approval_required")
        binding = session.get(ChannelThreadBindingRecord, verified.thread_fingerprint)
        if binding is None:
            raise PermissionError("email_reply_binding_required")
        bound = ChannelBindingStore._verified_binding(binding)
        if bound.channel != "email" or bound.conversation_id != turn.conversation_id:
            raise PermissionError("email_reply_binding_invalid")
        selection = session.get(EmailOperatorAccountSelectionRecord, binding.account_key)
        if selection is None:
            raise PermissionError("email_reply_account_not_selected")
        revoked = session.get(EmailOperatorAccountRevocationRecord, binding.account_key)
        chosen = EmailOperatorAccountStore._snapshot(selection, revoked=revoked is not None)
        if not chosen.currently_selected:
            raise PermissionError("email_reply_account_revoked")
        if not hmac.compare_digest(chosen.connector_identity, verified.connector_identity):
            raise PermissionError("email_reply_connector_mismatch")
        try:
            action = MindReplyAction.model_validate(turn.mind_action, strict=True)
        except ValidationError:
            raise PermissionError("email_reply_only") from None
        if (
            turn.idempotency_key != f"channel:{verified.message_fingerprint}"
            or hashlib.sha256(turn.user_content.encode("utf-8")).hexdigest() != verified.text_sha256
            or turn.core_task_id is not None
            or action.content != turn.assistant_content
        ):
            raise PermissionError("email_reply_only")
        reply = ChannelDeliveryIntent(
            channel="email",
            account_key=binding.account_key,
            recipient_key=binding.sender_key,
            thread_key=binding.thread_key,
            conversation_turn_id=turn.id,
            text=turn.assistant_content,
            text_sha256=hashlib.sha256(turn.assistant_content.encode("utf-8")).hexdigest(),
        )
        return verified, binding, reply

    @staticmethod
    def _prepared(
        row: EmailReplyIntentRecord,
        verified: VerifiedEmailIngressRecord,
        binding: ChannelThreadBindingRecord,
        reply: ChannelDeliveryIntent,
    ) -> PreparedEmailReply:
        if (
            row.intent_fingerprint != reply.delivery_fingerprint()
            or row.verified_message_fingerprint != verified.message_fingerprint
            or row.conversation_turn_id != reply.conversation_turn_id
            or row.thread_fingerprint != verified.thread_fingerprint
            or row.account_key != binding.account_key
            or row.recipient_key != binding.sender_key
            or row.thread_key != binding.thread_key
            or row.text_sha256 != reply.text_sha256
            or row.operator_id != "ahmad"
            or row.transport_authority
        ):
            raise ValueError("email_reply_intent_conflict")
        return PreparedEmailReply(
            intent_fingerprint=row.intent_fingerprint,
            verified_message_fingerprint=row.verified_message_fingerprint,
            conversation_turn_id=row.conversation_turn_id,
            thread_fingerprint=row.thread_fingerprint,
            account_key=row.account_key,
            recipient_key=row.recipient_key,
            thread_key=row.thread_key,
            text_sha256=row.text_sha256,
            prepared_at=row.prepared_at,
        )

    @staticmethod
    def _decision(row: EmailReplyDecisionRecord) -> EmailReplyDecision:
        if (
            row.decision not in ("approve", "reject")
            or row.operator_id != "ahmad"
            or row.transport_authority
        ):
            raise ValueError("email_reply_decision_record_invalid")
        keys = (
            row.recipient_key,
            row.mailbox_address_key,
            row.parent_message_key,
            row.subject_sha256,
        )
        if row.decision == "approve":
            try:
                for key in keys:
                    _key(key)
            except ValueError:
                raise ValueError("email_reply_decision_record_invalid") from None
        elif any(key is not None for key in keys):
            raise ValueError("email_reply_decision_record_invalid")
        return EmailReplyDecision(
            intent_fingerprint=row.intent_fingerprint,
            decision=row.decision,
            decided_at=row.decided_at,
            recipient_key=row.recipient_key,
            mailbox_address_key=row.mailbox_address_key,
            parent_message_key=row.parent_message_key,
            subject_sha256=row.subject_sha256,
        )

    def prepare(
        self, turn_id: str, *, principal: OperatorPrincipal
    ) -> tuple[PreparedEmailReply, bool]:
        _operator(principal)
        if type(turn_id) is not str or not turn_id:
            raise ValueError("email_reply_turn_invalid")
        with self.database.transaction() as session:
            verified, binding, reply = self._current(session, turn_id)
            existing = session.scalar(
                select(EmailReplyIntentRecord).where(
                    EmailReplyIntentRecord.conversation_turn_id == turn_id
                )
            )
            if existing is not None:
                return self._prepared(existing, verified, binding, reply), False
            row = EmailReplyIntentRecord(
                intent_fingerprint=reply.delivery_fingerprint(),
                verified_message_fingerprint=verified.message_fingerprint,
                conversation_turn_id=turn_id,
                thread_fingerprint=verified.thread_fingerprint,
                account_key=binding.account_key,
                recipient_key=binding.sender_key,
                thread_key=binding.thread_key,
                text_sha256=reply.text_sha256,
                operator_id=principal.subject,
                transport_authority=False,
            )
            session.add(row)
            session.flush()
            return self._prepared(row, verified, binding, reply), True

    def decide(
        self, intent_fingerprint: str, decision: str, *, principal: OperatorPrincipal
    ) -> tuple[EmailReplyDecision, bool]:
        _operator(principal)
        if type(intent_fingerprint) is not str or len(intent_fingerprint) != 64:
            raise ValueError("email_reply_intent_identity_invalid")
        if type(decision) is not str or decision != "reject":
            raise ValueError("email_reply_decision_invalid")
        with self.database.transaction() as session:
            row = session.get(EmailReplyIntentRecord, intent_fingerprint)
            if row is None:
                raise LookupError("email_reply_intent_not_found")
            verified, binding, reply = self._current(session, row.conversation_turn_id)
            self._prepared(row, verified, binding, reply)
            existing = session.get(EmailReplyDecisionRecord, intent_fingerprint)
            if existing is not None:
                saved = self._decision(existing)
                if saved.decision != decision:
                    raise ValueError("email_reply_decision_conflict")
                return saved, False
            record = EmailReplyDecisionRecord(
                intent_fingerprint=intent_fingerprint,
                decision=decision,
                recipient_key=None,
                mailbox_address_key=None,
                parent_message_key=None,
                subject_sha256=None,
                operator_id=principal.subject,
                transport_authority=False,
            )
            session.add(record)
            session.flush()
            return self._decision(record), True

    async def approve(
        self,
        intent_fingerprint: str,
        *,
        provider: EmailProvider,
        provider_message_id: str,
        access_token: str,
        account_secret: bytes,
        connector_identity: str,
        expected_recipient: str,
        expected_mailbox: str,
        expected_parent_message_id: str,
        expected_subject: str | None,
        principal: OperatorPrincipal,
        microsoft_id_is_immutable: bool = False,
    ) -> tuple[EmailReplyDecision, bool]:
        """Bind a human-reviewed recipient and ancestry to the saved reply."""

        _operator(principal)
        _key(intent_fingerprint)
        _key(connector_identity)
        recipient = email_address(expected_recipient)
        mailbox = email_address(expected_mailbox)
        parent = _message_id(expected_parent_message_id)
        if expected_subject is not None and type(expected_subject) is not str:
            raise ValueError("email_reply_subject_invalid")
        connected = await read_connected_email_ingress(
            provider=provider,
            provider_message_id=provider_message_id,
            access_token=access_token,
            account_secret=account_secret,
            microsoft_id_is_immutable=microsoft_id_is_immutable,
        )
        if (
            not hmac.compare_digest(connected.sender_address, recipient)
            or not hmac.compare_digest(connected.mailbox_address, mailbox)
            or not hmac.compare_digest(connected.header_message_id, parent)
            or connected.subject != expected_subject
        ):
            raise ValueError("email_reply_source_changed")
        subject_sha256 = hashlib.sha256(_reply_subject(connected.subject).encode()).hexdigest()
        mailbox_address_key = derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="recipient",
            raw_identifier=f"{provider}:{mailbox}",
        )
        parent_message_key = project_email_thread_hints(
            account_secret, message_id=parent
        ).message_key
        with self.database.transaction() as session:
            row = session.get(EmailReplyIntentRecord, intent_fingerprint)
            if row is None:
                raise LookupError("email_reply_intent_not_found")
            verified, binding, reply = self._current(session, row.conversation_turn_id)
            self._prepared(row, verified, binding, reply)
            self._check_connected(connected, verified, binding, account_secret, connector_identity)
            existing = session.get(EmailReplyDecisionRecord, intent_fingerprint)
            if existing is not None:
                saved = self._decision(existing)
                if (
                    saved.decision != "approve"
                    or saved.recipient_key != binding.sender_key
                    or saved.mailbox_address_key != mailbox_address_key
                    or saved.parent_message_key != parent_message_key
                    or saved.subject_sha256 != subject_sha256
                ):
                    raise ValueError("email_reply_decision_conflict")
                return saved, False
            record = EmailReplyDecisionRecord(
                intent_fingerprint=intent_fingerprint,
                decision="approve",
                recipient_key=binding.sender_key,
                mailbox_address_key=mailbox_address_key,
                parent_message_key=parent_message_key,
                subject_sha256=subject_sha256,
                operator_id=principal.subject,
                transport_authority=False,
            )
            session.add(record)
            session.flush()
            return self._decision(record), True

    @staticmethod
    def _check_connected(
        connected: ConnectedEmailIngress,
        verified: VerifiedEmailIngressRecord,
        binding: ChannelThreadBindingRecord,
        account_secret: bytes,
        connector_identity: str,
    ) -> None:
        """Compare a fresh provider read with the immutable approved turn."""

        ingress = connected.ingress
        expected_sender_key = derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="sender",
            raw_identifier=connected.sender_address,
        )
        expected_thread_key = derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="thread",
            raw_identifier=f"{connected.provider}:{connected.provider_thread_id}",
        )
        expected_message_key = derive_opaque_channel_key(
            account_secret,
            channel="email",
            purpose="message",
            raw_identifier=f"{connected.provider}:{connected.provider_message_id}",
        )
        if (
            any(
                not hmac.compare_digest(saved, actual)
                for saved, actual in (
                    (binding.account_key, ingress.account_key),
                    (binding.sender_key, ingress.sender_key),
                    (binding.sender_key, expected_sender_key),
                    (binding.thread_key, ingress.thread_key),
                    (binding.thread_key, expected_thread_key),
                    (verified.message_key, ingress.message_key),
                    (verified.message_key, expected_message_key),
                    (verified.text_sha256, ingress.text_sha256),
                    (verified.connector_identity, connector_identity),
                )
            )
            or verified.provider_received_at != ingress.provider_received_at
        ):
            raise PermissionError("email_reply_source_mismatch")
