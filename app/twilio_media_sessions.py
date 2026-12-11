"""One-use phone media session binding under Core's selected account ledger."""

import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from app.auth import OperatorPrincipal
from app.models import (
    TwilioMediaSessionClaimRecord,
    TwilioMediaSessionIssueRecord,
    TwilioOperatorAccountRevocationRecord,
    TwilioOperatorAccountSelectionRecord,
)
from app.storage import SessionStore
from app.twilio_live_call import verify_live_twilio_call
from app.twilio_media_stream import (
    TwilioMediaSession,
    parse_twilio_media_event,
    render_twilio_stream_twiml,
)
from app.twilio_operator_accounts import (
    TwilioOperatorAccountStore,
    _operator,
    twilio_auth_token_identity,
)
from app.twilio_voice_shape import (
    _opaque,
    project_signed_twilio_voice_call,
    verify_twilio_voice_form,
)

_LIFETIME = timedelta(minutes=2)


def _now(clock: Callable[[], datetime]) -> datetime:
    now = clock()
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() != timedelta(0):
        raise ValueError("twilio_media_clock_invalid")
    return now


@dataclass(frozen=True, repr=False)
class IssuedTwilioMediaSession:
    """Transient TwiML; the token is retained only as a keyed digest in Core."""

    twiml: bytes
    account_key: str
    call_key: str
    expires_at: datetime


@dataclass(frozen=True, repr=False)
class TwilioMediaSessionStore:
    database: SessionStore = field(repr=False)
    auth_token: bytes = field(kw_only=True, repr=False)
    identity_secret: bytes = field(kw_only=True, repr=False)
    clock: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), kw_only=True, repr=False
    )

    def _digest(self, token: str) -> str:
        return hmac.digest(
            self.identity_secret,
            b"zelo-twilio-media-token-v1\x00" + token.encode("ascii"),
            "sha256",
        ).hex()

    async def issue_live(
        self,
        *,
        public_url: str,
        stream_url: str,
        raw_body: bytes,
        signature: str,
        principal: OperatorPrincipal,
        _transport: httpx.MockTransport | None = None,
    ) -> IssuedTwilioMediaSession:
        """Check selected identity and Twilio's active Call resource before issue."""

        _operator(principal)
        projected = project_signed_twilio_voice_call(
            public_url=public_url,
            raw_body=raw_body,
            signature=signature,
            auth_token=self.auth_token,
            identity_secret=self.identity_secret,
        )
        if projected.status not in {"ringing", "in-progress"}:
            raise PermissionError("twilio_media_call_not_active")
        with self.database.read() as session:
            selected = session.get(TwilioOperatorAccountSelectionRecord, projected.account_key)
            revoked = session.get(TwilioOperatorAccountRevocationRecord, projected.account_key)
            if selected is None or revoked is not None:
                raise PermissionError("twilio_media_account_unavailable")
            choice = TwilioOperatorAccountStore._snapshot(selected, revoked=False)
            if choice.called_key != projected.called_key or not hmac.compare_digest(
                choice.auth_token_identity,
                twilio_auth_token_identity(self.auth_token, self.identity_secret),
            ):
                raise PermissionError("twilio_media_account_mismatch")
            if session.get(
                TwilioMediaSessionIssueRecord, (projected.account_key, projected.call_key)
            ):
                raise PermissionError("twilio_media_call_replayed")
        fields = verify_twilio_voice_form(
            public_url=public_url,
            raw_body=raw_body,
            signature=signature,
            auth_token=self.auth_token,
        )
        await verify_live_twilio_call(
            account_sid=fields["AccountSid"],
            call_sid=fields["CallSid"],
            caller=fields["From"],
            called=fields["To"],
            auth_token=self.auth_token,
            _transport=_transport,
        )
        # issue rechecks selection and replay in its write transaction because
        # either can change while the provider request is in flight.
        return self.issue(
            public_url=public_url,
            stream_url=stream_url,
            raw_body=raw_body,
            signature=signature,
            principal=principal,
        )

    def issue(
        self,
        *,
        public_url: str,
        stream_url: str,
        raw_body: bytes,
        signature: str,
        principal: OperatorPrincipal,
    ) -> IssuedTwilioMediaSession:
        """Issue once per signed, selected inbound call, without live-call proof."""

        _operator(principal)
        claim = project_signed_twilio_voice_call(
            public_url=public_url,
            raw_body=raw_body,
            signature=signature,
            auth_token=self.auth_token,
            identity_secret=self.identity_secret,
        )
        if claim.status not in {"ringing", "in-progress"}:
            raise PermissionError("twilio_media_call_not_active")
        now = _now(self.clock)
        token = secrets.token_urlsafe(32)
        twiml = render_twilio_stream_twiml(stream_url=stream_url, session_token=token)
        token_identity = twilio_auth_token_identity(self.auth_token, self.identity_secret)
        with self.database.transaction() as session:
            selected = session.get(TwilioOperatorAccountSelectionRecord, claim.account_key)
            revoked = session.get(TwilioOperatorAccountRevocationRecord, claim.account_key)
            if selected is None or revoked is not None:
                raise PermissionError("twilio_media_account_unavailable")
            choice = TwilioOperatorAccountStore._snapshot(selected, revoked=False)
            if choice.called_key != claim.called_key or not hmac.compare_digest(
                choice.auth_token_identity, token_identity
            ):
                raise PermissionError("twilio_media_account_mismatch")
            key = (claim.account_key, claim.call_key)
            if session.get(TwilioMediaSessionIssueRecord, key) is not None:
                raise PermissionError("twilio_media_call_replayed")
            session.add(
                TwilioMediaSessionIssueRecord(
                    account_key=claim.account_key,
                    call_key=claim.call_key,
                    called_key=claim.called_key,
                    auth_token_identity=token_identity,
                    token_digest=self._digest(token),
                    issued_at=now,
                    expires_at=now + _LIFETIME,
                )
            )
            session.flush()
        return IssuedTwilioMediaSession(twiml, claim.account_key, claim.call_key, now + _LIFETIME)

    def claim_start(self, raw_connected: bytes, raw_start: bytes) -> TwilioMediaSession:
        """Atomically consume the token after an ordered connection handshake."""

        connected = parse_twilio_media_event(raw_connected)
        event = parse_twilio_media_event(raw_start)
        if (
            connected.kind != "connected"
            or connected.sequence != 0
            or event.kind != "start"
            or event.sequence != 1
            or event.account_sid is None
            or event.call_sid is None
            or event.session_token is None
        ):
            raise ValueError("twilio_media_start_required")
        account_key = _opaque(self.identity_secret, purpose="account", value=event.account_sid)
        call_key = _opaque(
            self.identity_secret, purpose="call", value=f"{event.account_sid}:{event.call_sid}"
        )
        digest = self._digest(event.session_token)
        now = _now(self.clock)
        with self.database.transaction() as session:
            issue = session.get(TwilioMediaSessionIssueRecord, (account_key, call_key))
            if (
                issue is None
                or not hmac.compare_digest(issue.token_digest, digest)
                or not issue.issued_at <= now < issue.expires_at
                or session.get(TwilioMediaSessionClaimRecord, (account_key, call_key)) is not None
                or session.get(TwilioOperatorAccountRevocationRecord, account_key) is not None
            ):
                raise PermissionError("twilio_media_session_unavailable")
            selected = session.get(TwilioOperatorAccountSelectionRecord, account_key)
            if selected is None:
                raise PermissionError("twilio_media_session_unavailable")
            choice = TwilioOperatorAccountStore._snapshot(selected, revoked=False)
            if (
                choice.called_key != issue.called_key
                or choice.auth_token_identity != issue.auth_token_identity
            ):
                raise PermissionError("twilio_media_session_unavailable")
            session.add(
                TwilioMediaSessionClaimRecord(
                    account_key=account_key, call_key=call_key, claimed_at=now
                )
            )
            session.flush()
        guard = TwilioMediaSession(
            account_sid=event.account_sid,
            call_sid=event.call_sid,
            session_token=event.session_token,
        )
        guard.accept(raw_connected)
        guard.accept(raw_start)
        return guard
