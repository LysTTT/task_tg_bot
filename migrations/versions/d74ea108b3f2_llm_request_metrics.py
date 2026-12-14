"""Record metadata for task parsing operations."""
from alembic import op
import sqlalchemy as sa

revision = "d74ea108b3f2"
down_revision = "c631ad7fe20b"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("llm_requests",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.telegram_id", ondelete="CASCADE"), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("input_kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("duration_ms >= 0", name="ck_llm_requests_duration"),
        sa.CheckConstraint("status IN ('success', 'error')", name="ck_llm_requests_status"),
        sa.CheckConstraint("input_kind IN ('text', 'voice')", name="ck_llm_requests_input_kind"))
    op.create_index("ix_llm_requests_user_id", "llm_requests", ["user_id"])


def downgrade():
    op.drop_index("ix_llm_requests_user_id", table_name="llm_requests")
    op.drop_table("llm_requests")
