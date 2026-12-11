"""Atomic selected-account observation of untrusted email metadata."""

import hmac
from dataclasses import dataclass

from app.auth import OperatorPrincipal
from app.channel_binding_store import ChannelBindingStore, ObservedChannelMessage
from app.channel_contracts import ChannelTextIngress, ChannelThreadBindingSpec
from app.email_ingress_candidate import UntrustedEmailIngressCandidate
from app.email_mailbox_identity import UntrustedEmailMailboxIdentity
from app.email_operator_accounts import EmailOperatorAccountStore, _key, _operator
from app.email_thread_hint_store import EmailThreadHintStore, ObservedEmailThreadHint
from app.models import EmailOperatorAccountRevocationRecord, EmailOperatorAccountSelectionRecord
from app.storage import SessionStore


@dataclass(frozen=True, repr=False)
class ObservedEmailCandidate:
    """Two persisted unverified records; no provider or Mind authority."""

    message: ObservedChannelMessage
    hints: ObservedEmailThreadHint
    message_created: bool
    hints_created: bool
    provider_authenticated: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


class EmailCandidateObservationStore:
    """Check one current operator choice and append both hints atomically."""

    def __init__(self, database: SessionStore) -> None:
        self.database = database
        self.channels = ChannelBindingStore(database)
        self.hints = EmailThreadHintStore(database)

    def observe(
        self,
        candidate: UntrustedEmailIngressCandidate,
        *,
        connector_identity: str,
        principal: OperatorPrincipal,
    ) -> ObservedEmailCandidate:
        """Record only opaque replay evidence under a still-selected mailbox.

        A caller-supplied connector identity and matching mock profile do not
        authenticate a provider. This does not admit a Mind turn or send mail.
        """

        _operator(principal)
        connector_identity = _key(connector_identity)
        if (
            type(candidate) is not UntrustedEmailIngressCandidate
            or type(candidate.mailbox) is not UntrustedEmailMailboxIdentity
            or type(candidate.ingress) is not ChannelTextIngress
            or candidate.provider_authenticated is not False
            or candidate.selected_account_bound is not False
            or candidate.thread_verified is not False
            or candidate.mind_admission_authority is not False
            or candidate.delivery_authority is not False
            or candidate.mailbox.provider_authenticated is not False
            or candidate.mailbox.selected_account_bound is not False
            or candidate.mailbox.mailbox_authority is not False
            or candidate.mailbox.send_authority is not False
        ):
            raise ValueError("email_candidate_invalid")
        ingress = ChannelTextIngress.model_validate(
            candidate.ingress.model_dump(mode="python"), strict=True
        )
        if (
            ingress.channel != "email"
            or ingress.account_key != candidate.mailbox.account_key
            or type(candidate.mailbox.provider) is not str
            or candidate.mailbox.provider not in ("gmail", "microsoft")
        ):
            raise ValueError("email_candidate_identity_invalid")
        identity = ChannelThreadBindingSpec(
            channel="email",
            account_key=ingress.account_key,
            sender_key=ingress.sender_key,
            thread_key=ingress.thread_key,
        )
        with self.database.transaction() as session:
            row = session.get(EmailOperatorAccountSelectionRecord, ingress.account_key)
            if row is None:
                raise PermissionError("email_candidate_account_not_selected")
            revoked = session.get(EmailOperatorAccountRevocationRecord, ingress.account_key)
            selected = EmailOperatorAccountStore._snapshot(row, revoked=revoked is not None)
            if not selected.currently_selected:
                raise PermissionError("email_candidate_account_revoked")
            if not hmac.compare_digest(selected.connector_identity, connector_identity):
                raise PermissionError("email_candidate_connector_mismatch")
            observed, message_created = self.channels._observe_unverified_in_session(
                session, ingress, principal=principal
            )
            hints, hints_created = self.hints._observe_in_session(
                session, identity, candidate.hints, principal=principal
            )
            return ObservedEmailCandidate(
                message=observed,
                hints=hints,
                message_created=message_created,
                hints_created=hints_created,
            )
