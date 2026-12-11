"""Append-only email ingress linked to one reply-only Mind turn."""

import sqlalchemy as sa
from alembic import op

revision = "0062_email_verified_ingress"
down_revision = "0061_twilio_status_observations"
branch_labels = None
depends_on = None


def _hex(name: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(
        f"length({name})=64 AND {name} NOT GLOB '*[^0-9a-f]*'",
        name=f"ck_email_verified_{name}",
    )


def upgrade() -> None:
    op.create_table(
        "email_verified_ingress",
        sa.Column("message_fingerprint", sa.String(64), primary_key=True),
        sa.Column(
            "thread_fingerprint",
            sa.String(64),
            sa.ForeignKey("channel_thread_bindings.thread_fingerprint"),
            nullable=False,
        ),
        sa.Column("message_key", sa.String(64), nullable=False),
        sa.Column("text_sha256", sa.String(64), nullable=False),
        sa.Column("provider_received_at", sa.DateTime(), nullable=False),
        sa.Column("admitted_at", sa.DateTime(), nullable=False),
        sa.Column("connector_identity", sa.String(64), nullable=False),
        sa.Column(
            "conversation_turn_id",
            sa.String(36),
            sa.ForeignKey("conversation_turns.id"),
            nullable=False,
        ),
        sa.UniqueConstraint("message_key", name="uq_email_verified_provider_message"),
        sa.UniqueConstraint("thread_fingerprint", "message_key", name="uq_email_verified_message"),
        sa.UniqueConstraint("conversation_turn_id", name="uq_email_verified_turn"),
        *(
            _hex(name)
            for name in (
                "message_fingerprint",
                "message_key",
                "text_sha256",
                "connector_identity",
            )
        ),
        sqlite_with_rowid=False,
    )
    op.create_table(
        "email_inbound_approvals",
        sa.Column("message_fingerprint", sa.String(64), primary_key=True),
        sa.Column(
            "thread_fingerprint",
            sa.String(64),
            sa.ForeignKey("channel_thread_bindings.thread_fingerprint"),
            nullable=False,
        ),
        sa.Column("message_key", sa.String(64), nullable=False),
        sa.Column("text_sha256", sa.String(64), nullable=False),
        sa.Column("provider_received_at", sa.DateTime(), nullable=False),
        sa.Column("connector_identity", sa.String(64), nullable=False),
        sa.Column("operator_id", sa.String(32), nullable=False),
        sa.Column("approved_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("message_key", name="uq_email_inbound_approval_message"),
        *(
            sa.CheckConstraint(
                f"length({name})=64 AND {name} NOT GLOB '*[^0-9a-f]*'",
                name=f"ck_email_approval_{name}",
            )
            for name in (
                "message_fingerprint",
                "thread_fingerprint",
                "message_key",
                "text_sha256",
                "connector_identity",
            )
        ),
        sa.CheckConstraint("operator_id='ahmad'", name="ck_email_approval_operator"),
        sqlite_with_rowid=False,
    )
    for operation in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER email_verified_ingress_no_{operation.lower()} "
            f"BEFORE {operation} ON email_verified_ingress "
            "BEGIN SELECT RAISE(ABORT, 'Verified email ingress is append-only'); END"
        )
        op.execute(
            f"CREATE TRIGGER email_inbound_approvals_no_{operation.lower()} "
            f"BEFORE {operation} ON email_inbound_approvals "
            "BEGIN SELECT RAISE(ABORT, 'Email inbound approval is append-only'); END"
        )
    op.execute(
        "CREATE TRIGGER email_inbound_approvals_no_duplicate_insert "
        "BEFORE INSERT ON email_inbound_approvals "
        "WHEN EXISTS (SELECT 1 FROM email_inbound_approvals WHERE "
        "message_fingerprint=NEW.message_fingerprint OR message_key=NEW.message_key) "
        "BEGIN SELECT RAISE(ABORT, 'Email inbound approval is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER email_verified_ingress_no_duplicate_insert "
        "BEFORE INSERT ON email_verified_ingress "
        "WHEN EXISTS (SELECT 1 FROM email_verified_ingress "
        "WHERE message_fingerprint=NEW.message_fingerprint OR "
        "message_key=NEW.message_key OR "
        "(thread_fingerprint=NEW.thread_fingerprint AND message_key=NEW.message_key) OR "
        "conversation_turn_id=NEW.conversation_turn_id) "
        "BEGIN SELECT RAISE(ABORT, 'Verified email ingress is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER email_verified_ingress_requires_approval "
        "BEFORE INSERT ON email_verified_ingress "
        "WHEN NOT EXISTS (SELECT 1 FROM email_inbound_approvals "
        "WHERE message_fingerprint=NEW.message_fingerprint AND "
        "thread_fingerprint=NEW.thread_fingerprint AND message_key=NEW.message_key AND "
        "text_sha256=NEW.text_sha256 AND provider_received_at=NEW.provider_received_at AND "
        "connector_identity=NEW.connector_identity AND operator_id='ahmad') "
        "BEGIN SELECT RAISE(ABORT, 'Email inbound approval required'); END"
    )
    op.execute(
        "CREATE TRIGGER email_verified_ingress_no_unverified_insert "
        "BEFORE INSERT ON email_verified_ingress "
        "WHEN EXISTS (SELECT 1 FROM channel_ingress_observations "
        "WHERE message_key=NEW.message_key AND "
        "(message_fingerprint<>NEW.message_fingerprint OR "
        "thread_fingerprint<>NEW.thread_fingerprint OR "
        "text_sha256<>NEW.text_sha256 OR "
        "provider_received_at<>NEW.provider_received_at)) "
        "BEGIN SELECT RAISE(ABORT, 'Conflicting unverified email observation'); END"
    )
    op.execute(
        "CREATE TRIGGER channel_ingress_observations_no_email_verified_insert "
        "BEFORE INSERT ON channel_ingress_observations "
        "WHEN EXISTS (SELECT 1 FROM email_verified_ingress "
        "WHERE message_fingerprint=NEW.message_fingerprint OR "
        "message_key=NEW.message_key OR "
        "(thread_fingerprint=NEW.thread_fingerprint AND message_key=NEW.message_key)) "
        "BEGIN SELECT RAISE(ABORT, 'Email message already verified'); END"
    )


def downgrade() -> None:
    raise RuntimeError("Destructive downgrade is disabled; restore a reviewed backup instead")
