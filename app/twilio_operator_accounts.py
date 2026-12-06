"""Inert, operator-selected phone account metadata without calling authority."""

import hmac
import re
from dataclasses import dataclass
from datetime import datetime

from app.auth import OperatorPrincipal
from app.models import TwilioOperatorAccountRevocationRecord, TwilioOperatorAccountSelectionRecord
from app.storage import SessionStore

_HEX = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_ZERO = "0" * 64


def _key(value: str) -> str:
    if type(value) is not str or _HEX.fullmatch(value) is None or value == _ZERO:
        raise ValueError("twilio_account_selection_identity_invalid")
    return value


def _operator(principal: OperatorPrincipal) -> None:
    if type(principal) is not OperatorPrincipal or principal.subject != "ahmad":
        raise PermissionError("twilio_account_operator_required")


def twilio_auth_token_identity(auth_token: bytes, identity_secret: bytes) -> str:
    """Derive a Core-private token identity without persisting the Auth Token."""

    if type(auth_token) is not bytes or not 1 <= len(auth_token) <= 256 or b"\x00" in auth_token:
        raise ValueError("twilio_voice_auth_token_invalid")
    if (
        type(identity_secret) is not bytes
        or len(identity_secret) < 32
        or not any(identity_secret)
        or hmac.compare_digest(auth_token, identity_secret)
    ):
        raise ValueError("twilio_voice_identity_secret_invalid")
    return hmac.digest(
        identity_secret, b"zelo-twilio-auth-token-identity-v1\0" + auth_token, "sha256"
    ).hex()


@dataclass(frozen=True)
class OperatorSelectedTwilioAccount:
    """Historical choice, not provider authentication or call authority."""

    account_key: str
    called_key: str
    auth_token_identity: str
    selected_at: datetime
    currently_selected: bool
    provider_authenticated: bool = False
    call_authority: bool = False


class TwilioOperatorAccountStore:
    """Append one opaque account and called-number choice; revoke it forever."""

    def __init__(self, database: SessionStore) -> None:
        self.database = database

    @staticmethod
    def _snapshot(
        row: TwilioOperatorAccountSelectionRecord, *, revoked: bool
    ) -> OperatorSelectedTwilioAccount:
        if (
            _key(row.account_key) != row.account_key
            or _key(row.called_key) != row.called_key
            or _key(row.auth_token_identity) != row.auth_token_identity
            or row.operator_id != "ahmad"
            or row.provider_authenticated
            or row.call_authority
        ):
            raise ValueError("twilio_account_selection_record_invalid")
        return OperatorSelectedTwilioAccount(
            account_key=row.account_key,
            called_key=row.called_key,
            auth_token_identity=row.auth_token_identity,
            selected_at=row.selected_at,
            currently_selected=not revoked,
        )

    def select(
        self,
        *,
        account_key: str,
        called_key: str,
        auth_token_identity: str,
        principal: OperatorPrincipal,
    ) -> tuple[OperatorSelectedTwilioAccount, bool]:
        """Retain one choice; exact retry is idempotent, changes are refused."""

        _operator(principal)
        account_key = _key(account_key)
        called_key = _key(called_key)
        auth_token_identity = _key(auth_token_identity)
        with self.database.transaction() as session:
            row = session.get(TwilioOperatorAccountSelectionRecord, account_key)
            if row is not None:
                if session.get(TwilioOperatorAccountRevocationRecord, account_key) is not None:
                    raise ValueError("twilio_account_selection_revoked")
                snapshot = self._snapshot(row, revoked=False)
                if (
                    snapshot.called_key != called_key
                    or snapshot.auth_token_identity != auth_token_identity
                ):
                    raise ValueError("twilio_account_selection_conflict")
                return snapshot, False
            row = TwilioOperatorAccountSelectionRecord(
                account_key=account_key,
                called_key=called_key,
                auth_token_identity=auth_token_identity,
                operator_id=principal.subject,
                provider_authenticated=False,
                call_authority=False,
            )
            session.add(row)
            session.flush()
            return self._snapshot(row, revoked=False), True

    def revoke(self, *, account_key: str, principal: OperatorPrincipal) -> bool:
        """Permanently refuse the selected account key."""

        _operator(principal)
        account_key = _key(account_key)
        with self.database.transaction() as session:
            if session.get(TwilioOperatorAccountSelectionRecord, account_key) is None:
                raise LookupError("twilio_account_not_selected")
            if session.get(TwilioOperatorAccountRevocationRecord, account_key) is not None:
                return False
            session.add(
                TwilioOperatorAccountRevocationRecord(
                    account_key=account_key, operator_id=principal.subject
                )
            )
            session.flush()
            return True

    def get(
        self, account_key: str, *, principal: OperatorPrincipal
    ) -> OperatorSelectedTwilioAccount | None:
        """Read a current or historically revoked operator choice."""

        _operator(principal)
        account_key = _key(account_key)
        with self.database.read() as session:
            row = session.get(TwilioOperatorAccountSelectionRecord, account_key)
            if row is None:
                return None
            revoked = session.get(TwilioOperatorAccountRevocationRecord, account_key)
            return self._snapshot(row, revoked=revoked is not None)
