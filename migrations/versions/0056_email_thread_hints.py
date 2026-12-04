"""Append-only opaque, untrusted email thread-hint observations."""

import sqlalchemy as sa
from alembic import op

revision = "0056_email_thread_hints"
down_revision = "0055_whatsapp_send_response"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_thread_hints",
        sa.Column("account_key", sa.String(64), primary_key=True),
        sa.Column("message_key", sa.String(64), primary_key=True),
        sa.Column(
            "thread_fingerprint",
            sa.String(64),
            sa.ForeignKey("channel_thread_bindings.thread_fingerprint"),
            nullable=False,
        ),
        sa.Column("in_reply_to_key", sa.String(64), nullable=True),
        sa.Column("reference_keys", sa.JSON(), nullable=False),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("operator_id", sa.String(32), nullable=False),
        sa.Column("provider_authenticated", sa.Boolean(), nullable=False),
        sa.Column("thread_verified", sa.Boolean(), nullable=False),
        sa.Column("mind_admission_authority", sa.Boolean(), nullable=False),
        sa.Column("delivery_authority", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "length(account_key) = 64 AND account_key NOT GLOB '*[^0-9a-f]*'",
            name="ck_email_hint_account_key",
        ),
        sa.CheckConstraint(
            "length(message_key) = 64 AND message_key NOT GLOB '*[^0-9a-f]*'",
            name="ck_email_hint_message_key",
        ),
        sa.CheckConstraint(
            "in_reply_to_key IS NULL OR (length(in_reply_to_key) = 64 "
            "AND in_reply_to_key NOT GLOB '*[^0-9a-f]*')",
            name="ck_email_hint_parent_key",
        ),
        sa.CheckConstraint(
            "json_type(reference_keys) = 'array' AND json_array_length(reference_keys) <= 32",
            name="ck_email_hint_references",
        ),
        sa.CheckConstraint("operator_id = 'ahmad'", name="ck_email_hint_operator"),
        sa.CheckConstraint("provider_authenticated = 0", name="ck_email_hint_provider"),
        sa.CheckConstraint("thread_verified = 0", name="ck_email_hint_thread"),
        sa.CheckConstraint("mind_admission_authority = 0", name="ck_email_hint_mind"),
        sa.CheckConstraint("delivery_authority = 0", name="ck_email_hint_delivery"),
        sqlite_with_rowid=False,
    )
    op.create_index(
        "ix_email_thread_hints_thread_fingerprint",
        "email_thread_hints",
        ["thread_fingerprint"],
    )
    op.execute(
        "CREATE TRIGGER email_thread_hints_opaque_references "
        "BEFORE INSERT ON email_thread_hints "
        "WHEN EXISTS (SELECT 1 FROM json_each(NEW.reference_keys) "
        "WHERE type != 'text' OR length(value) != 64 "
        "OR value GLOB '*[^0-9a-f]*') "
        "BEGIN SELECT RAISE(ABORT, 'email_thread_hints references must be opaque'); END"
    )
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER email_thread_hints_no_{operation.lower()} "
            f"BEFORE {operation} ON email_thread_hints "
            "BEGIN SELECT RAISE(ABORT, 'email_thread_hints is append-only'); END"
        )
    op.execute(
        "CREATE TRIGGER email_thread_hints_no_duplicate_insert "
        "BEFORE INSERT ON email_thread_hints "
        "WHEN EXISTS (SELECT 1 FROM email_thread_hints "
        "WHERE account_key=NEW.account_key AND message_key=NEW.message_key) "
        "BEGIN SELECT RAISE(ABORT, 'email_thread_hints is append-only'); END"
    )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
