"""Inert, append-only WhatsApp status replay evidence for an outgoing message."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select

from app.auth import OperatorPrincipal
from app.channel_contracts import derive_opaque_channel_key
from app.channel_operator_accounts import ChannelOperatorAccountStore, _operator
from app.models import (
    ChannelOperatorAccountRevocationRecord,
    ChannelOperatorAccountSelectionRecord,
    WhatsAppReplyIntentRecord,
    WhatsAppSendAttemptRecord,
    WhatsAppSendResponseRecord,
    WhatsAppStatusObservationRecord,
)
from app.storage import SessionStore
from app.whatsapp_app_secret_identity import whatsapp_app_secret_identity
from app.whatsapp_status_events import extract_signed_whatsapp_delivery_status

ObservedState = Literal["sent", "delivered", "read", "failed"]
_MAX_AGE = timedelta(days=7)
_MAX_FUTURE = timedelta(minutes=5)


def _current_status(rows: list[WhatsAppStatusObservationRecord]) -> ObservedState:
    statuses = {row.status for row in rows}
    for state in ("failed", "read", "delivered", "sent"):
        if state in statuses:
            return state
    raise ValueError("whatsapp_status_observation_invalid")


@dataclass(frozen=True, slots=True)
class ObservedWhatsAppStatus:
    intent_fingerprint: str
    message_key: str
    status: ObservedState
    current_status: ObservedState
    provider_received_at: datetime
    observed_at: datetime
    provider_authenticated: bool = False
    delivery_confirmed: bool = False
    transport_authority: bool = False


@dataclass(frozen=True, slots=True)
class WhatsAppStatusObservation:
    """Require signed status plus current account and inert response link."""

    database: SessionStore = field(repr=False)
    app_secret: bytes = field(kw_only=True, repr=False)
    identity_secret: bytes = field(kw_only=True, repr=False)
    clock: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), kw_only=True, repr=False
    )
    app_secret_identity: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "app_secret_identity",
            whatsapp_app_secret_identity(self.app_secret, self.identity_secret),
        )

    def _key(self, purpose: str, raw: str) -> str:
        return derive_opaque_channel_key(
            self.identity_secret, channel="whatsapp", purpose=purpose, raw_identifier=raw
        )

    @staticmethod
    def _snapshot(
        row: WhatsAppStatusObservationRecord, current_status: ObservedState
    ) -> ObservedWhatsAppStatus:
        if row.provider_authenticated or row.delivery_confirmed or row.transport_authority:
            raise ValueError("whatsapp_status_observation_invalid")
        return ObservedWhatsAppStatus(
            intent_fingerprint=row.intent_fingerprint,
            message_key=row.message_key,
            status=row.status,
            current_status=current_status,
            provider_received_at=row.provider_received_at,
            observed_at=row.observed_at,
        )

    def get_current(
        self, intent_fingerprint: str, *, principal: OperatorPrincipal
    ) -> ObservedWhatsAppStatus | None:
        """Read the strongest retained claim for one attempt, without delivery proof."""

        _operator(principal)
        if (
            type(intent_fingerprint) is not str
            or len(intent_fingerprint) != 64
            or any(character not in "0123456789abcdef" for character in intent_fingerprint)
        ):
            raise ValueError("whatsapp_status_intent_invalid")
        with self.database.read() as session:
            rows = list(
                session.scalars(
                    select(WhatsAppStatusObservationRecord).where(
                        WhatsAppStatusObservationRecord.intent_fingerprint == intent_fingerprint
                    )
                )
            )
            if not rows:
                return None
            current = _current_status(rows)
            for row in rows:
                self._snapshot(row, current)
            return self._snapshot(next(row for row in rows if row.status == current), current)

    def observe(
        self, raw_body: bytes, signature_header: str, *, principal: OperatorPrincipal
    ) -> tuple[ObservedWhatsAppStatus, bool] | None:
        _operator(principal)
        event = extract_signed_whatsapp_delivery_status(
            raw_body, signature_header, app_secret=self.app_secret
        )
        if event is None:
            return None
        if (
            event.provider_account_approved is not False
            or event.outgoing_attempt_bound is not False
            or event.delivery_confirmed is not False
            or event.mind_admission_authority is not False
        ):
            raise ValueError("whatsapp_status_event_invalid")
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise ValueError("whatsapp_clock_invalid")
        age = now - event.provider_timestamp
        if age < -_MAX_FUTURE or age > _MAX_AGE:
            raise ValueError("whatsapp_status_freshness_invalid")
        account_key = self._key("account", f"{event.waba_id}:{event.phone_number_id}")
        recipient_key = self._key("sender", event.recipient_wa_id)
        message_key = self._key("message", event.outgoing_message_id)
        event_digest = hmac.digest(
            self.identity_secret, b"zelo-whatsapp-status-event-v1\0" + raw_body, "sha256"
        ).hex()

        with self.database.transaction() as session:
            selection = session.get(ChannelOperatorAccountSelectionRecord, account_key)
            if selection is None:
                raise PermissionError("whatsapp_account_not_selected")
            revoked = session.get(ChannelOperatorAccountRevocationRecord, account_key)
            chosen = ChannelOperatorAccountStore._snapshot(selection, revoked=revoked is not None)
            if not chosen.currently_selected:
                raise PermissionError("whatsapp_account_revoked")
            if not hmac.compare_digest(chosen.app_secret_identity, self.app_secret_identity):
                raise PermissionError("whatsapp_account_secret_mismatch")

            response = session.scalar(
                select(WhatsAppSendResponseRecord).where(
                    WhatsAppSendResponseRecord.response_message_key == message_key
                )
            )
            if response is None or response.outcome != "success_shape":
                raise PermissionError("whatsapp_status_response_not_bound")
            intent = session.get(WhatsAppReplyIntentRecord, response.intent_fingerprint)
            attempt = session.get(WhatsAppSendAttemptRecord, response.intent_fingerprint)
            if (
                intent is None
                or attempt is None
                or intent.account_key != account_key
                or intent.recipient_key != recipient_key
                or event.provider_timestamp < attempt.claimed_at - _MAX_FUTURE
            ):
                raise PermissionError("whatsapp_status_attempt_mismatch")

            rows = list(
                session.scalars(
                    select(WhatsAppStatusObservationRecord).where(
                        WhatsAppStatusObservationRecord.intent_fingerprint
                        == response.intent_fingerprint
                    )
                )
            )
            if any(
                (row.status == "failed" and event.status != "failed")
                or (event.status == "failed" and row.status in ("delivered", "read"))
                for row in rows
            ):
                raise ValueError("whatsapp_status_sequence_conflict")
            for row in rows:
                if row.status == event.status:
                    if (
                        row.account_key != account_key
                        or row.recipient_key != recipient_key
                        or row.message_key != message_key
                        or row.app_secret_identity != self.app_secret_identity
                        or row.event_digest != event_digest
                        or row.provider_received_at != event.provider_timestamp
                    ):
                        raise ValueError("whatsapp_status_replay_conflict")
                    return self._snapshot(row, _current_status(rows)), False

            row = WhatsAppStatusObservationRecord(
                intent_fingerprint=response.intent_fingerprint,
                status=event.status,
                account_key=account_key,
                recipient_key=recipient_key,
                message_key=message_key,
                app_secret_identity=self.app_secret_identity,
                event_digest=event_digest,
                provider_received_at=event.provider_timestamp,
                observed_at=now,
                provider_authenticated=False,
                delivery_confirmed=False,
                transport_authority=False,
            )
            session.add(row)
            session.flush()
            return self._snapshot(row, _current_status([*rows, row])), True
