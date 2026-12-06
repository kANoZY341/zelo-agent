"""Private append-only Twilio progress evidence without call-state authority."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.auth import OperatorPrincipal
from app.models import (
    TwilioCallStatusObservationRecord,
    TwilioOperatorAccountRevocationRecord,
    TwilioOperatorAccountSelectionRecord,
)
from app.storage import SessionStore
from app.twilio_operator_accounts import TwilioOperatorAccountStore, _key, _operator
from app.twilio_status_events import project_signed_twilio_status_callback

_MAX_AGE = timedelta(days=7)
_MAX_FUTURE = timedelta(minutes=5)


@dataclass(frozen=True, repr=False)
class ObservedTwilioCallStatus:
    account_key: str
    call_key: str
    sequence_number: int
    status: str
    provider_timestamp: datetime
    observed_at: datetime
    provider_authenticated: bool = False
    call_state_authority: bool = False


@dataclass(frozen=True)
class TwilioStatusObservation:
    """Bind a signed callback to a current opaque choice and retain replay evidence."""

    database: SessionStore = field(repr=False)
    auth_token: bytes = field(kw_only=True, repr=False)
    identity_secret: bytes = field(kw_only=True, repr=False)
    clock: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), kw_only=True, repr=False
    )

    @staticmethod
    def _snapshot(row: TwilioCallStatusObservationRecord) -> ObservedTwilioCallStatus:
        if (
            _key(row.account_key) != row.account_key
            or _key(row.call_key) != row.call_key
            or _key(row.called_key) != row.called_key
            or _key(row.auth_token_identity) != row.auth_token_identity
            or _key(row.event_key) != row.event_key
            or type(row.sequence_number) is not int
            or not 0 <= row.sequence_number <= 9999999
            or row.status
            not in (
                "ringing",
                "in-progress",
                "completed",
                "busy",
                "failed",
                "no-answer",
                "canceled",
            )
            or row.provider_authenticated
            or row.call_state_authority
        ):
            raise ValueError("twilio_status_observation_record_invalid")
        return ObservedTwilioCallStatus(
            account_key=row.account_key,
            call_key=row.call_key,
            sequence_number=row.sequence_number,
            status=row.status,
            provider_timestamp=row.provider_timestamp,
            observed_at=row.observed_at,
        )

    def get(
        self,
        account_key: str,
        call_key: str,
        sequence_number: int,
        *,
        principal: OperatorPrincipal,
    ) -> ObservedTwilioCallStatus | None:
        """Read one retained event; never infer the current call status."""

        _operator(principal)
        account_key = _key(account_key)
        call_key = _key(call_key)
        if type(sequence_number) is not int or not 0 <= sequence_number <= 9999999:
            raise ValueError("twilio_status_sequence_invalid")
        with self.database.read() as session:
            row = session.get(
                TwilioCallStatusObservationRecord, (account_key, call_key, sequence_number)
            )
            return self._snapshot(row) if row is not None else None

    def observe(
        self,
        raw_body: bytes,
        signature: str,
        *,
        public_url: str,
        principal: OperatorPrincipal,
    ) -> tuple[ObservedTwilioCallStatus, bool]:
        """Append one fresh selected signed claim or return its exact replay."""

        _operator(principal)
        claim = project_signed_twilio_status_callback(
            public_url=public_url,
            raw_body=raw_body,
            signature=signature,
            auth_token=self.auth_token,
            identity_secret=self.identity_secret,
        )
        if claim.provider_authenticated or claim.call_bound or claim.call_state_authority:
            raise ValueError("twilio_status_claim_invalid")
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise ValueError("twilio_status_clock_invalid")
        age = now - claim.provider_timestamp
        if age < -_MAX_FUTURE or age > _MAX_AGE:
            raise ValueError("twilio_status_freshness_invalid")
        with self.database.transaction() as session:
            selection = session.get(TwilioOperatorAccountSelectionRecord, claim.account_key)
            if selection is None:
                raise PermissionError("twilio_account_not_selected")
            revoked = session.get(TwilioOperatorAccountRevocationRecord, claim.account_key)
            chosen = TwilioOperatorAccountStore._snapshot(selection, revoked=revoked is not None)
            if not chosen.currently_selected:
                raise PermissionError("twilio_account_revoked")
            if not hmac.compare_digest(chosen.called_key, claim.called_key):
                raise PermissionError("twilio_called_number_mismatch")
            if not hmac.compare_digest(chosen.auth_token_identity, claim.auth_token_identity):
                raise PermissionError("twilio_auth_token_mismatch")
            key = (claim.account_key, claim.call_key, claim.sequence_number)
            existing = session.get(TwilioCallStatusObservationRecord, key)
            if existing is not None:
                observed = self._snapshot(existing)
                if (
                    existing.called_key != claim.called_key
                    or existing.auth_token_identity != claim.auth_token_identity
                    or existing.event_key != claim.event_key
                    or existing.status != claim.status
                    or existing.provider_timestamp != claim.provider_timestamp
                ):
                    raise ValueError("twilio_status_replay_conflict")
                return observed, False
            row = TwilioCallStatusObservationRecord(
                account_key=claim.account_key,
                call_key=claim.call_key,
                sequence_number=claim.sequence_number,
                called_key=claim.called_key,
                auth_token_identity=claim.auth_token_identity,
                event_key=claim.event_key,
                status=claim.status,
                provider_timestamp=claim.provider_timestamp,
                observed_at=now,
                provider_authenticated=False,
                call_state_authority=False,
            )
            session.add(row)
            session.flush()
            return self._snapshot(row), True
