"""Add recurrence settings to personal tasks."""
from alembic import op
import sqlalchemy as sa

revision = "b52fdc9081a2"
down_revision = "a413e29c7d10"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tasks", sa.Column("recurrence", sa.String(7), nullable=True))
    op.add_column("tasks", sa.Column("recurrence_day", sa.Integer(), nullable=True))
    op.add_column("tasks", sa.Column("recurrence_time", sa.Time(), nullable=True))
    op.create_check_constraint("task_recurrence", "tasks", "recurrence IN ('daily', 'weekly', 'monthly')")
    op.create_check_constraint("ck_tasks_recurrence_schedule", "tasks",
        "recurrence IS NULL OR (due_at IS NOT NULL AND recurrence_day BETWEEN 1 AND 31 "
        "AND recurrence_day IS NOT NULL AND recurrence_time IS NOT NULL)")


def downgrade():
    op.drop_constraint("ck_tasks_recurrence_schedule", "tasks", type_="check")
    op.drop_constraint("task_recurrence", "tasks", type_="check")
    op.drop_column("tasks", "recurrence_time")
    op.drop_column("tasks", "recurrence_day")
    op.drop_column("tasks", "recurrence")
