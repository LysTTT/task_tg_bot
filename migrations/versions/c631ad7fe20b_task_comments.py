"""Add personal task comments."""
from alembic import op
import sqlalchemy as sa

revision = "c631ad7fe20b"
down_revision = "b52fdc9081a2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("task_comments",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("task_id", sa.BigInteger(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("task_id", "message_id", name="uq_task_comments_message"))
    op.create_index("ix_task_comments_task_id", "task_comments", ["task_id"])


def downgrade():
    op.drop_index("ix_task_comments_task_id", table_name="task_comments")
    op.drop_table("task_comments")
