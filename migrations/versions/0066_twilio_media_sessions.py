"""Retain one short-lived Twilio media issue and one-use claim per call."""

import sqlalchemy as sa
from alembic import op

revision = "0066_twilio_media_sessions"
down_revision = "0065_email_send_response"
branch_labels = None
depends_on = None


def _key(name: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"length({name})=64 AND {name} NOT GLOB '*[^0-9a-f]*' "
        f"AND {name} != lower(hex(zeroblob(32)))",
        name=f"ck_twilio_media_issue_{name}",
    )


def _append_only(table: str, key: str) -> None:
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER {table}_no_{operation.lower()} BEFORE {operation} ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
        )
    op.execute(
        f"CREATE TRIGGER {table}_no_duplicate_insert BEFORE INSERT ON {table} "
        f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {key}) "
        f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
    )


def upgrade() -> None:
    op.create_table(
        "twilio_media_session_issues",
        sa.Column(
            "account_key",
            sa.String(64),
            sa.ForeignKey("twilio_operator_account_selections.account_key"),
            primary_key=True,
        ),
        sa.Column("call_key", sa.String(64), primary_key=True),
        sa.Column("called_key", sa.String(64), nullable=False),
        sa.Column("auth_token_identity", sa.String(64), nullable=False),
        sa.Column("token_digest", sa.String(64), nullable=False),
        sa.Column("issued_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        *(
            _key(name)
            for name in (
                "account_key",
                "call_key",
                "called_key",
                "auth_token_identity",
                "token_digest",
            )
        ),
        sa.UniqueConstraint("token_digest", name="uq_twilio_media_token_digest"),
        sa.CheckConstraint("expires_at>issued_at", name="ck_twilio_media_issue_expiry"),
        sqlite_with_rowid=False,
    )
    _append_only(
        "twilio_media_session_issues",
        "account_key=NEW.account_key AND call_key=NEW.call_key",
    )
    op.execute(
        "CREATE TRIGGER twilio_media_session_issues_active_selection "
        "BEFORE INSERT ON twilio_media_session_issues "
        "WHEN NOT EXISTS (SELECT 1 FROM twilio_operator_account_selections s "
        "WHERE s.account_key=NEW.account_key AND s.called_key=NEW.called_key "
        "AND s.auth_token_identity=NEW.auth_token_identity "
        "AND NOT EXISTS (SELECT 1 FROM twilio_operator_account_revocations r "
        "WHERE r.account_key=NEW.account_key)) "
        "BEGIN SELECT RAISE(ABORT, 'twilio media selection invalid'); END"
    )
    op.create_table(
        "twilio_media_session_claims",
        sa.Column("account_key", sa.String(64), primary_key=True),
        sa.Column("call_key", sa.String(64), primary_key=True),
        sa.Column("claimed_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_key", "call_key"],
            ["twilio_media_session_issues.account_key", "twilio_media_session_issues.call_key"],
        ),
        sqlite_with_rowid=False,
    )
    _append_only(
        "twilio_media_session_claims",
        "account_key=NEW.account_key AND call_key=NEW.call_key",
    )
    op.execute(
        "CREATE TRIGGER twilio_media_session_claims_active_issue "
        "BEFORE INSERT ON twilio_media_session_claims "
        "WHEN NOT EXISTS (SELECT 1 FROM twilio_media_session_issues i "
        "WHERE i.account_key=NEW.account_key AND i.call_key=NEW.call_key "
        "AND NEW.claimed_at>=i.issued_at AND NEW.claimed_at<i.expires_at "
        "AND NOT EXISTS (SELECT 1 FROM twilio_operator_account_revocations r "
        "WHERE r.account_key=NEW.account_key)) "
        "BEGIN SELECT RAISE(ABORT, 'twilio media issue unavailable'); END"
    )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
