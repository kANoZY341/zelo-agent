"""Append one bounded email API response after a possible send claim."""

import hmac
from dataclasses import dataclass
from datetime import datetime

from app.auth import OperatorPrincipal
from app.email_operator_accounts import _key
from app.email_provider_read import EmailProvider
from app.email_reply_intents import _operator
from app.email_send_response import classify_untrusted_email_send_response
from app.models import EmailReplyIntentRecord, EmailSendAttemptRecord, EmailSendResponseRecord
from app.storage import SessionStore


@dataclass(frozen=True, repr=False)
class ObservedEmailSendResponse:
    intent_fingerprint: str
    provider: EmailProvider
    outcome: str
    http_status: int | None
    response_message_key: str | None
    response_thread_key: str | None
    observed_at: datetime
    delivery_confirmed: bool = False
    transport_authority: bool = False


class EmailSendResponseStore:
    """Retain response shape; no status here proves recipient delivery."""

    def __init__(self, database: SessionStore) -> None:
        self.database = database

    def observe(
        self,
        intent_fingerprint: str,
        *,
        provider: EmailProvider,
        account_secret: bytes,
        http_status: int | None,
        response_body: bytes | None,
        principal: OperatorPrincipal,
    ) -> ObservedEmailSendResponse:
        _operator(principal)
        _key(intent_fingerprint)
        result = classify_untrusted_email_send_response(
            provider=provider,
            http_status=http_status,
            raw_body=response_body,
            account_secret=account_secret,
        )
        with self.database.transaction() as session:
            attempt = session.get(EmailSendAttemptRecord, intent_fingerprint)
            if attempt is None:
                raise LookupError("email_send_response_attempt_required")
            if attempt.provider != provider:
                raise PermissionError("email_send_response_provider_mismatch")
            if session.get(EmailSendResponseRecord, intent_fingerprint) is not None:
                raise PermissionError("email_send_response_already_observed")
            outcome = result.outcome
            message_key = result.provider_message_key
            thread_key = result.provider_thread_key
            if provider == "gmail" and outcome == "accepted_shape":
                intent = session.get(EmailReplyIntentRecord, intent_fingerprint)
                if (
                    intent is None
                    or type(thread_key) is not str
                    or not hmac.compare_digest(intent.thread_key, thread_key)
                ):
                    outcome = "invalid_success_shape"
                    message_key = None
                    thread_key = None
            row = EmailSendResponseRecord(
                intent_fingerprint=intent_fingerprint,
                provider=provider,
                outcome=outcome,
                http_status=result.http_status,
                response_message_key=message_key,
                response_thread_key=thread_key,
                delivery_confirmed=False,
                transport_authority=False,
            )
            session.add(row)
            session.flush()
            return ObservedEmailSendResponse(
                intent_fingerprint=intent_fingerprint,
                provider=provider,
                outcome=outcome,
                http_status=row.http_status,
                response_message_key=message_key,
                response_thread_key=thread_key,
                observed_at=row.observed_at,
            )
