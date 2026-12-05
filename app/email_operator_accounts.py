"""Inert operator-selected email account identity, without mailbox authority."""

import re
from dataclasses import dataclass
from datetime import datetime

from app.auth import OperatorPrincipal
from app.models import EmailOperatorAccountRevocationRecord, EmailOperatorAccountSelectionRecord
from app.storage import SessionStore

_HEX = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_ZERO = "0" * 64


def _key(value: str) -> str:
    if type(value) is not str or _HEX.fullmatch(value) is None or value == _ZERO:
        raise ValueError("email_account_selection_identity_invalid")
    return value


def _operator(principal: OperatorPrincipal) -> None:
    if type(principal) is not OperatorPrincipal or principal.subject != "ahmad":
        raise PermissionError("email_account_operator_required")


@dataclass(frozen=True)
class OperatorSelectedEmailAccount:
    """Historical mailbox choice, not a verified provider account."""

    account_key: str
    connector_identity: str
    selected_at: datetime
    currently_selected: bool
    provider_authenticated: bool = False
    mind_admission_authority: bool = False
    delivery_authority: bool = False


class EmailOperatorAccountStore:
    """Select or permanently revoke an opaque account under one SQLite writer.

    ``connector_identity`` must come from trusted Core configuration when a
    connector exists. This store does not prove that it controls a mailbox.
    """

    def __init__(self, database: SessionStore) -> None:
        self.database = database

    @staticmethod
    def _snapshot(
        row: EmailOperatorAccountSelectionRecord, *, revoked: bool
    ) -> OperatorSelectedEmailAccount:
        if (
            _key(row.account_key) != row.account_key
            or _key(row.connector_identity) != row.connector_identity
            or row.operator_id != "ahmad"
            or row.provider_authenticated
            or row.mind_admission_authority
            or row.delivery_authority
        ):
            raise ValueError("email_account_selection_record_invalid")
        return OperatorSelectedEmailAccount(
            account_key=row.account_key,
            connector_identity=row.connector_identity,
            selected_at=row.selected_at,
            currently_selected=not revoked,
        )

    def select(
        self,
        *,
        account_key: str,
        connector_identity: str,
        principal: OperatorPrincipal,
    ) -> tuple[OperatorSelectedEmailAccount, bool]:
        """Retain exactly one Ahmad choice; an exact repeat is idempotent."""

        _operator(principal)
        account_key = _key(account_key)
        connector_identity = _key(connector_identity)
        with self.database.transaction() as session:
            row = session.get(EmailOperatorAccountSelectionRecord, account_key)
            if row is not None:
                if session.get(EmailOperatorAccountRevocationRecord, account_key) is not None:
                    raise ValueError("email_account_selection_revoked")
                snapshot = self._snapshot(row, revoked=False)
                if snapshot.connector_identity != connector_identity:
                    raise ValueError("email_account_selection_conflict")
                return snapshot, False

            row = EmailOperatorAccountSelectionRecord(
                account_key=account_key,
                connector_identity=connector_identity,
                operator_id=principal.subject,
                provider_authenticated=False,
                mind_admission_authority=False,
                delivery_authority=False,
            )
            session.add(row)
            session.flush()
            return self._snapshot(row, revoked=False), True

    def revoke(self, *, account_key: str, principal: OperatorPrincipal) -> bool:
        """Refuse the account key forever, including an exact reselection."""

        _operator(principal)
        account_key = _key(account_key)
        with self.database.transaction() as session:
            if session.get(EmailOperatorAccountSelectionRecord, account_key) is None:
                raise LookupError("email_account_not_selected")
            if session.get(EmailOperatorAccountRevocationRecord, account_key) is not None:
                return False
            session.add(
                EmailOperatorAccountRevocationRecord(
                    account_key=account_key,
                    operator_id=principal.subject,
                )
            )
            session.flush()
            return True

    def get(
        self, account_key: str, *, principal: OperatorPrincipal
    ) -> OperatorSelectedEmailAccount | None:
        """Read the retained operator choice, including historical revocation."""

        _operator(principal)
        account_key = _key(account_key)
        with self.database.read() as session:
            row = session.get(EmailOperatorAccountSelectionRecord, account_key)
            if row is None:
                return None
            revoked = session.get(EmailOperatorAccountRevocationRecord, account_key)
            return self._snapshot(row, revoked=revoked is not None)
