"""Append-only bounded response observation after one possible email send."""

import sqlalchemy as sa
from alembic import op

revision = "0065_email_send_response"
down_revision = "0064_email_send_attempt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_send_responses",
        sa.Column(
            "intent_fingerprint",
            sa.String(64),
            sa.ForeignKey("email_send_attempts.intent_fingerprint"),
            primary_key=True,
        ),
        sa.Column("observed_at", sa.DateTime(), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("http_status", sa.Integer()),
        sa.Column("response_message_key", sa.String(64), unique=True),
        sa.Column("response_thread_key", sa.String(64)),
        sa.Column("delivery_confirmed", sa.Boolean(), nullable=False),
        sa.Column("transport_authority", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "length(intent_fingerprint)=64 AND intent_fingerprint NOT GLOB '*[^0-9a-f]*'",
            name="ck_email_send_response_intent",
        ),
        sa.CheckConstraint(
            "provider IN ('gmail','microsoft')", name="ck_email_send_response_provider"
        ),
        sa.CheckConstraint(
            "outcome IN ('no_response','http_failure','invalid_success_shape','accepted_shape')",
            name="ck_email_send_response_outcome",
        ),
        sa.CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 100 AND 599",
            name="ck_email_send_response_status",
        ),
        sa.CheckConstraint(
            "response_message_key IS NULL OR "
            "(length(response_message_key)=64 AND response_message_key NOT GLOB '*[^0-9a-f]*')",
            name="ck_email_send_response_message_key",
        ),
        sa.CheckConstraint(
            "response_thread_key IS NULL OR "
            "(length(response_thread_key)=64 AND response_thread_key NOT GLOB '*[^0-9a-f]*')",
            name="ck_email_send_response_thread_key",
        ),
        sa.CheckConstraint(
            "(outcome='no_response' AND http_status IS NULL AND "
            "response_message_key IS NULL AND response_thread_key IS NULL) OR "
            "(outcome='accepted_shape' AND "
            "((provider='gmail' AND http_status=200 AND response_message_key IS NOT NULL "
            "AND response_thread_key IS NOT NULL) OR "
            "(provider='microsoft' AND http_status=202 AND response_message_key IS NULL "
            "AND response_thread_key IS NULL))) OR "
            "(outcome='invalid_success_shape' AND "
            "((provider='gmail' AND http_status=200) OR "
            "(provider='microsoft' AND http_status=202)) AND "
            "response_message_key IS NULL AND response_thread_key IS NULL) OR "
            "(outcome='http_failure' AND http_status IS NOT NULL AND "
            "((provider='gmail' AND http_status<>200) OR "
            "(provider='microsoft' AND http_status<>202)) AND "
            "response_message_key IS NULL AND response_thread_key IS NULL)",
            name="ck_email_send_response_shape",
        ),
        sa.CheckConstraint("delivery_confirmed=0", name="ck_email_send_response_no_delivery"),
        sa.CheckConstraint("transport_authority=0", name="ck_email_send_response_no_transport"),
        sqlite_with_rowid=False,
    )
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER email_send_responses_no_{operation.lower()} "
            f"BEFORE {operation} ON email_send_responses "
            "BEGIN SELECT RAISE(ABORT, 'email_send_responses is append-only'); END"
        )
    op.execute(
        "CREATE TRIGGER email_send_responses_no_duplicate_insert "
        "BEFORE INSERT ON email_send_responses "
        "WHEN EXISTS (SELECT 1 FROM email_send_responses "
        "WHERE intent_fingerprint=NEW.intent_fingerprint OR "
        "(NEW.response_message_key IS NOT NULL AND "
        "response_message_key=NEW.response_message_key)) "
        "BEGIN SELECT RAISE(ABORT, 'email_send_responses is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER email_send_responses_provider_link "
        "BEFORE INSERT ON email_send_responses "
        "WHEN NOT EXISTS (SELECT 1 FROM email_send_attempts a "
        "WHERE a.intent_fingerprint=NEW.intent_fingerprint AND a.provider=NEW.provider) "
        "BEGIN SELECT RAISE(ABORT, 'Email send response provider mismatch'); END"
    )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
