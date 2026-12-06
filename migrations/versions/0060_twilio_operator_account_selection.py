"""Add inert opaque phone account selection and final revocation."""

import sqlalchemy as sa
from alembic import op

revision = "0060_twilio_account_selection"
down_revision = "0059_email_account_selection"
branch_labels = None
depends_on = None


def _hex(name: str, constraint: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"length({name})=64 AND {name} NOT GLOB '*[^0-9a-f]*' "
        f"AND {name} != lower(hex(zeroblob(32)))",
        name=constraint,
    )


def upgrade() -> None:
    op.create_table(
        "twilio_operator_account_selections",
        sa.Column("account_key", sa.String(64), primary_key=True),
        sa.Column("called_key", sa.String(64), nullable=False),
        sa.Column("auth_token_identity", sa.String(64), nullable=False),
        sa.Column("operator_id", sa.String(32), nullable=False),
        sa.Column("selected_at", sa.DateTime(), nullable=False),
        sa.Column("provider_authenticated", sa.Boolean(), nullable=False),
        sa.Column("call_authority", sa.Boolean(), nullable=False),
        _hex("account_key", "ck_twilio_selection_account_key"),
        _hex("called_key", "ck_twilio_selection_called_key"),
        _hex("auth_token_identity", "ck_twilio_selection_auth_token_identity"),
        sa.CheckConstraint("operator_id='ahmad'", name="ck_twilio_selection_operator"),
        sa.CheckConstraint("provider_authenticated=0", name="ck_twilio_selection_provider"),
        sa.CheckConstraint("call_authority=0", name="ck_twilio_selection_call_authority"),
        sqlite_with_rowid=False,
    )
    op.create_table(
        "twilio_operator_account_revocations",
        sa.Column(
            "account_key",
            sa.String(64),
            sa.ForeignKey("twilio_operator_account_selections.account_key"),
            primary_key=True,
        ),
        sa.Column("operator_id", sa.String(32), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=False),
        _hex("account_key", "ck_twilio_revocation_account_key"),
        sa.CheckConstraint("operator_id='ahmad'", name="ck_twilio_revocation_operator"),
        sqlite_with_rowid=False,
    )
    for table in ("twilio_operator_account_selections", "twilio_operator_account_revocations"):
        op.execute(
            f"CREATE TRIGGER {table}_no_duplicate_insert BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {table} WHERE account_key=NEW.account_key) "
            "BEGIN SELECT RAISE(ABORT, 'twilio account selection is append-only'); END"
        )
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER {table}_no_{operation.lower()} BEFORE {operation} ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'twilio account selection is append-only'); END"
            )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
