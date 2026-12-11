"""Connected, selected email text admission into reply-only Zelo Mind turns."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore
from app.channel_contracts import ChannelTextIngress
from app.email_connected_ingress import read_connected_email_ingress
from app.email_operator_accounts import EmailOperatorAccountStore, _key, _operator
from app.email_provider_read import EmailProvider, _token
from app.mind import MindService
from app.models import (
    ChannelIngressObservationRecord,
    ChannelThreadBindingRecord,
    ConversationTurn,
    EmailInboundApprovalRecord,
    EmailOperatorAccountRevocationRecord,
    EmailOperatorAccountSelectionRecord,
    VerifiedEmailIngressRecord,
)
from app.schemas import ConversationTurnResponse
from app.storage import SessionStore

_MAX_AGE = timedelta(days=7)
_MAX_FUTURE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class VerifiedEmailTextAdmission:
    """Read with a Core-held token, then recheck selected authority at commit.

    Assembly requires trusted, account-specific OAuth and identity secrets.
    This private adapter is not registered as an API route or background poller.
    """

    mind: MindService = field(repr=False)
    provider: EmailProvider
    access_token: str = field(repr=False)
    account_secret: bytes = field(repr=False)
    connector_identity: str = field(repr=False)
    clock: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), kw_only=True, repr=False
    )

    def __post_init__(self) -> None:
        if type(self.provider) is not str or self.provider not in ("gmail", "microsoft"):
            raise ValueError("email_admission_provider_invalid")
        _token(self.access_token)
        _key(self.connector_identity)

    @property
    def database(self) -> SessionStore:
        return self.mind.database

    def _fresh(self, ingress: ChannelTextIngress) -> None:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise ValueError("email_admission_clock_invalid")
        age = now - ingress.provider_received_at
        if age < -_MAX_FUTURE or age > _MAX_AGE:
            raise ValueError("email_admission_freshness_invalid")

    def _checked(
        self,
        session: Session,
        ingress: ChannelTextIngress,
        *,
        turn: ConversationTurn | None = None,
        created: bool | None = None,
        require_approval: bool = True,
    ) -> str:
        self._fresh(ingress)
        selection = session.get(EmailOperatorAccountSelectionRecord, ingress.account_key)
        if selection is None:
            raise PermissionError("email_account_not_selected")
        revoked = session.get(EmailOperatorAccountRevocationRecord, ingress.account_key)
        chosen = EmailOperatorAccountStore._snapshot(selection, revoked=revoked is not None)
        if not chosen.currently_selected:
            raise PermissionError("email_account_revoked")
        if not hmac.compare_digest(chosen.connector_identity, self.connector_identity):
            raise PermissionError("email_connector_identity_mismatch")

        thread_fingerprint = ingress.conversation_fingerprint()
        binding = session.get(ChannelThreadBindingRecord, thread_fingerprint)
        if binding is None:
            raise PermissionError("email_thread_unbound")
        bound = ChannelBindingStore._verified_binding(binding)
        if (
            bound.channel != "email"
            or binding.account_key != ingress.account_key
            or binding.sender_key != ingress.sender_key
            or binding.thread_key != ingress.thread_key
        ):
            raise PermissionError("email_thread_identity_invalid")

        fingerprint = ingress.message_fingerprint()
        prior_observations = session.scalars(
            select(ChannelIngressObservationRecord).where(
                ChannelIngressObservationRecord.message_key == ingress.message_key
            )
        ).all()
        if any(
            row.message_fingerprint != fingerprint
            or row.thread_fingerprint != thread_fingerprint
            or row.text_sha256 != ingress.text_sha256
            or row.provider_received_at != ingress.provider_received_at
            for row in prior_observations
        ):
            raise ValueError("email_unverified_observation_conflict")
        approval = session.get(EmailInboundApprovalRecord, fingerprint)
        prior_approval = session.scalar(
            select(EmailInboundApprovalRecord).where(
                EmailInboundApprovalRecord.message_key == ingress.message_key
            )
        )
        if prior_approval is not None and prior_approval.message_fingerprint != fingerprint:
            raise ValueError("email_message_replay_conflict")
        if require_approval:
            if approval is None:
                raise PermissionError("email_inbound_approval_required")
            if (
                approval.thread_fingerprint != thread_fingerprint
                or approval.message_key != ingress.message_key
                or approval.text_sha256 != ingress.text_sha256
                or approval.provider_received_at != ingress.provider_received_at
                or approval.connector_identity != self.connector_identity
                or approval.operator_id != "ahmad"
            ):
                raise ValueError("email_inbound_approval_conflict")
        existing = session.get(VerifiedEmailIngressRecord, fingerprint)
        prior_verified = session.scalar(
            select(VerifiedEmailIngressRecord).where(
                VerifiedEmailIngressRecord.message_key == ingress.message_key
            )
        )
        if prior_verified is not None and prior_verified.message_fingerprint != fingerprint:
            raise ValueError("email_message_replay_conflict")
        if existing is not None:
            if (
                existing.thread_fingerprint != thread_fingerprint
                or existing.message_key != ingress.message_key
                or existing.text_sha256 != ingress.text_sha256
                or existing.provider_received_at != ingress.provider_received_at
                or existing.connector_identity != self.connector_identity
            ):
                raise ValueError("email_message_replay_conflict")
            if turn is not None and (created or existing.conversation_turn_id != turn.id):
                raise ValueError("email_message_replay_conflict")

        if turn is not None:
            if (
                turn.conversation_id != bound.conversation_id
                or turn.idempotency_key != ingress.idempotency_key()
                or turn.user_content != ingress.text
                or turn.mind_action.get("type") != "reply"
                or turn.core_task_id is not None
            ):
                raise PermissionError("email_reply_only")
            if existing is None:
                if not created:
                    raise ValueError("email_message_missing_verified_ledger")
                session.add(
                    VerifiedEmailIngressRecord(
                        message_fingerprint=fingerprint,
                        thread_fingerprint=thread_fingerprint,
                        message_key=ingress.message_key,
                        text_sha256=ingress.text_sha256,
                        provider_received_at=ingress.provider_received_at,
                        admitted_at=self.clock(),
                        connector_identity=self.connector_identity,
                        conversation_turn_id=turn.id,
                    )
                )
                session.flush()
        elif existing is not None:
            saved = session.get(ConversationTurn, existing.conversation_turn_id)
            if (
                saved is None
                or saved.conversation_id != bound.conversation_id
                or saved.idempotency_key != ingress.idempotency_key()
                or saved.user_content != ingress.text
                or saved.mind_action.get("type") != "reply"
                or saved.core_task_id is not None
            ):
                raise ValueError("email_message_replay_conflict")
        return bound.conversation_id

    async def approve(
        self,
        provider_message_id: str,
        *,
        expected_message_fingerprint: str,
        expected_text_sha256: str,
        principal: OperatorPrincipal,
        microsoft_id_is_immutable: bool = False,
    ) -> tuple[str, bool]:
        """Approve the exact message digest Ahmad reviewed before Mind sees it."""

        _operator(principal)
        if (
            type(expected_message_fingerprint) is not str
            or len(expected_message_fingerprint) != 64
            or any(
                character not in "0123456789abcdef" for character in expected_message_fingerprint
            )
        ):
            raise ValueError("email_approval_fingerprint_invalid")
        if (
            type(expected_text_sha256) is not str
            or len(expected_text_sha256) != 64
            or any(character not in "0123456789abcdef" for character in expected_text_sha256)
        ):
            raise ValueError("email_approval_digest_invalid")
        connected = await read_connected_email_ingress(
            provider=self.provider,
            provider_message_id=provider_message_id,
            access_token=self.access_token,
            account_secret=self.account_secret,
            microsoft_id_is_immutable=microsoft_id_is_immutable,
        )
        ingress = connected.ingress
        fingerprint = ingress.message_fingerprint()
        if not hmac.compare_digest(expected_message_fingerprint, fingerprint):
            raise ValueError("email_approval_fingerprint_mismatch")
        if not hmac.compare_digest(expected_text_sha256, ingress.text_sha256):
            raise ValueError("email_approval_digest_mismatch")
        with self.database.transaction() as session:
            self._checked(session, ingress, require_approval=False)
            existing = session.get(EmailInboundApprovalRecord, fingerprint)
            if existing is not None:
                if (
                    existing.thread_fingerprint != ingress.conversation_fingerprint()
                    or existing.message_key != ingress.message_key
                    or existing.text_sha256 != ingress.text_sha256
                    or existing.provider_received_at != ingress.provider_received_at
                    or existing.connector_identity != self.connector_identity
                    or existing.operator_id != principal.subject
                ):
                    raise ValueError("email_inbound_approval_conflict")
                return fingerprint, False
            session.add(
                EmailInboundApprovalRecord(
                    message_fingerprint=fingerprint,
                    thread_fingerprint=ingress.conversation_fingerprint(),
                    message_key=ingress.message_key,
                    text_sha256=ingress.text_sha256,
                    provider_received_at=ingress.provider_received_at,
                    connector_identity=self.connector_identity,
                    operator_id=principal.subject,
                    approved_at=self.clock(),
                )
            )
            session.flush()
            return fingerprint, True

    async def admit(
        self, provider_message_id: str, *, microsoft_id_is_immutable: bool = False
    ) -> ConversationTurnResponse:
        """Read one provider message, then admit only a selected reply turn."""

        connected = await read_connected_email_ingress(
            provider=self.provider,
            provider_message_id=provider_message_id,
            access_token=self.access_token,
            account_secret=self.account_secret,
            microsoft_id_is_immutable=microsoft_id_is_immutable,
        )
        ingress = connected.ingress
        with self.database.read() as session:
            conversation_id = self._checked(session, ingress)

        def admission(session: Session, turn: ConversationTurn, created: bool) -> None:
            self._checked(session, ingress, turn=turn, created=created)

        return await self.mind.send_turn(
            conversation_id,
            ingress.text,
            ingress.idempotency_key(),
            admission=admission,
        )
