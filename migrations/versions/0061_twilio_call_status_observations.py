"""Append signed Twilio progress claims under a current opaque choice."""

import sqlalchemy as sa
from alembic import op

revision = "0061_twilio_status_observations"
down_revision = "0060_twilio_account_selection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "twilio_call_status_observations",
        sa.Column(
            "account_key",
            sa.String(64),
            sa.ForeignKey("twilio_operator_account_selections.account_key"),
            primary_key=True,
        ),
        sa.Column("call_key", sa.String(64), primary_key=True),
        sa.Column("sequence_number", sa.Integer(), primary_key=True),
        sa.Column("called_key", sa.String(64), nullable=False),
        sa.Column("auth_token_identity", sa.String(64), nullable=False),
        sa.Column("event_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("provider_timestamp", sa.DateTime(), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("provider_authenticated", sa.Boolean(), nullable=False),
        sa.Column("call_state_authority", sa.Boolean(), nullable=False),
        *(
            sa.CheckConstraint(
                f"length({name})=64 AND {name} NOT GLOB '*[^0-9a-f]*' "
                f"AND {name} != lower(hex(zeroblob(32)))",
                name=f"ck_twilio_status_{name}",
            )
            for name in (
                "account_key",
                "call_key",
                "called_key",
                "auth_token_identity",
                "event_key",
            )
        ),
        sa.CheckConstraint(
            "sequence_number>=0 AND sequence_number<=9999999", name="ck_twilio_status_sequence"
        ),
        sa.CheckConstraint(
            "status IN ('ringing','in-progress','completed','busy',"
            "'failed','no-answer','canceled')",
            name="ck_twilio_status_kind",
        ),
        sa.CheckConstraint("provider_authenticated=0", name="ck_twilio_status_provider"),
        sa.CheckConstraint("call_state_authority=0", name="ck_twilio_status_authority"),
        sqlite_with_rowid=False,
    )
    table = "twilio_call_status_observations"
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER {table}_no_{operation.lower()} BEFORE {operation} ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'twilio call status is append-only'); END"
        )
    op.execute(
        f"CREATE TRIGGER {table}_no_duplicate_insert BEFORE INSERT ON {table} "
        f"WHEN EXISTS (SELECT 1 FROM {table} WHERE account_key=NEW.account_key "
        "AND call_key=NEW.call_key AND sequence_number=NEW.sequence_number) "
        "BEGIN SELECT RAISE(ABORT, 'twilio call status is append-only'); END"
    )
    op.execute(
        f"CREATE TRIGGER {table}_active_selection BEFORE INSERT ON {table} "
        "WHEN NOT EXISTS (SELECT 1 FROM twilio_operator_account_selections AS selection "
        "WHERE selection.account_key=NEW.account_key "
        "AND selection.called_key=NEW.called_key "
        "AND selection.auth_token_identity=NEW.auth_token_identity "
        "AND NOT EXISTS (SELECT 1 FROM twilio_operator_account_revocations AS revocation "
        "WHERE revocation.account_key=NEW.account_key)) "
        "BEGIN SELECT RAISE(ABORT, 'twilio call status selection invalid'); END"
    )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
