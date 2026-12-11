"""Private append-only email header hints; never mailbox or delivery proof."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore, _require_ahmad
from app.channel_contracts import ChannelThreadBindingSpec
from app.email_thread_hints import MAX_EMAIL_REFERENCES, UntrustedEmailThreadHints
from app.models import ChannelThreadBindingRecord, EmailThreadHintRecord
from app.storage import SessionStore


def _opaque(value: str) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _validate_hints(hints: UntrustedEmailThreadHints) -> None:
    if (
        type(hints) is not UntrustedEmailThreadHints
        or not _opaque(hints.message_key)
        or (hints.in_reply_to_key is not None and not _opaque(hints.in_reply_to_key))
        or type(hints.reference_keys) is not tuple
        or len(hints.reference_keys) > MAX_EMAIL_REFERENCES
        or any(not _opaque(key) for key in hints.reference_keys)
        or len(set(hints.reference_keys)) != len(hints.reference_keys)
        or hints.message_key == hints.in_reply_to_key
        or hints.message_key in hints.reference_keys
        or (
            hints.in_reply_to_key is not None
            and hints.reference_keys
            and hints.reference_keys[-1] != hints.in_reply_to_key
        )
        or hints.provider_authenticated is not False
        or hints.thread_bound is not False
        or hints.mind_admission_authority is not False
        or hints.delivery_authority is not False
    ):
        raise ValueError("email_thread_hint_invalid")


@dataclass(frozen=True, repr=False)
class ObservedEmailThreadHint:
    account_key: str
    thread_fingerprint: str
    message_key: str
    in_reply_to_key: str | None
    reference_keys: tuple[str, ...]
    observed_at: datetime
    provider_authenticated: bool = False
    thread_verified: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


class EmailThreadHintStore:
    """Retain opaque claims under an existing operator-selected email binding."""

    def __init__(self, database: SessionStore) -> None:
        self.database = database

    @staticmethod
    def _verified(row: EmailThreadHintRecord) -> ObservedEmailThreadHint:
        hints = UntrustedEmailThreadHints(
            message_key=row.message_key,
            in_reply_to_key=row.in_reply_to_key,
            reference_keys=tuple(row.reference_keys) if type(row.reference_keys) is list else (),
        )
        if (
            not _opaque(row.account_key)
            or not _opaque(row.thread_fingerprint)
            or type(row.reference_keys) is not list
            or row.operator_id != "ahmad"
            or row.provider_authenticated
            or row.thread_verified
            or row.mind_admission_authority
            or row.delivery_authority
        ):
            raise ValueError("email_thread_hint_record_invalid")
        try:
            _validate_hints(hints)
        except ValueError:
            raise ValueError("email_thread_hint_record_invalid") from None
        return ObservedEmailThreadHint(
            account_key=row.account_key,
            thread_fingerprint=row.thread_fingerprint,
            message_key=row.message_key,
            in_reply_to_key=row.in_reply_to_key,
            reference_keys=hints.reference_keys,
            observed_at=row.observed_at,
        )

    def observe(
        self,
        identity: ChannelThreadBindingSpec,
        hints: UntrustedEmailThreadHints,
        *,
        principal: OperatorPrincipal,
    ) -> tuple[ObservedEmailThreadHint, bool]:
        _require_ahmad(principal)
        identity = ChannelThreadBindingSpec.model_validate(
            identity.model_dump(mode="json"), strict=True
        )
        if identity.channel != "email":
            raise ValueError("email_thread_required")
        _validate_hints(hints)
        with self.database.transaction() as session:
            return self._observe_in_session(session, identity, hints, principal=principal)

    def _observe_in_session(
        self,
        session: Session,
        identity: ChannelThreadBindingSpec,
        hints: UntrustedEmailThreadHints,
        *,
        principal: OperatorPrincipal,
    ) -> tuple[ObservedEmailThreadHint, bool]:
        """Share the existing append-only check with a larger Core transaction."""

        _require_ahmad(principal)
        _validate_hints(hints)
        fingerprint = identity.fingerprint()
        binding = session.get(ChannelThreadBindingRecord, fingerprint)
        if binding is None:
            raise ValueError("email_thread_unbound")
        ChannelBindingStore._verified_binding(binding)
        if (
            binding.channel != "email"
            or binding.account_key != identity.account_key
            or binding.sender_key != identity.sender_key
            or binding.thread_key != identity.thread_key
        ):
            raise ValueError("email_thread_binding_invalid")
        existing = session.get(EmailThreadHintRecord, (identity.account_key, hints.message_key))
        if existing is not None:
            observed = self._verified(existing)
            if (
                observed.thread_fingerprint != fingerprint
                or observed.in_reply_to_key != hints.in_reply_to_key
                or observed.reference_keys != hints.reference_keys
            ):
                raise ValueError("email_thread_hint_replay_conflict")
            return observed, False
        row = EmailThreadHintRecord(
            account_key=identity.account_key,
            message_key=hints.message_key,
            thread_fingerprint=fingerprint,
            in_reply_to_key=hints.in_reply_to_key,
            reference_keys=list(hints.reference_keys),
            operator_id=principal.subject,
            provider_authenticated=False,
            thread_verified=False,
            mind_admission_authority=False,
            delivery_authority=False,
        )
        session.add(row)
        session.flush()
        return self._verified(row), True

    def get(
        self,
        account_key: str,
        message_key: str,
        *,
        principal: OperatorPrincipal,
    ) -> ObservedEmailThreadHint | None:
        _require_ahmad(principal)
        if not _opaque(account_key) or not _opaque(message_key):
            raise ValueError("email_thread_hint_identity_invalid")
        with self.database.read() as session:
            row = session.get(EmailThreadHintRecord, (account_key, message_key))
            if row is None:
                return None
            binding = session.get(ChannelThreadBindingRecord, row.thread_fingerprint)
            if binding is None or binding.channel != "email" or binding.account_key != account_key:
                raise ValueError("email_thread_hint_record_invalid")
            ChannelBindingStore._verified_binding(binding)
            return self._verified(row)
