"""Number tasks independently for each owner."""

from alembic import op
import sqlalchemy as sa

revision = "f32b4c7a8d19"
down_revision = "90168bbcda59"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("last_task_number", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column("tasks", sa.Column("number", sa.BigInteger()))
    op.execute("""
        WITH numbered AS (
            SELECT id, row_number() OVER (PARTITION BY user_id ORDER BY id) AS n
            FROM tasks
        )
        UPDATE tasks SET number = numbered.n FROM numbered WHERE tasks.id = numbered.id
    """)
    op.execute("""
        UPDATE users SET last_task_number = totals.n
        FROM (SELECT user_id, max(number) AS n FROM tasks GROUP BY user_id) AS totals
        WHERE users.telegram_id = totals.user_id
    """)
    op.alter_column("tasks", "number", nullable=False)
    op.create_unique_constraint("uq_tasks_user_number", "tasks", ["user_id", "number"])


def downgrade() -> None:
    op.drop_constraint("uq_tasks_user_number", "tasks", type_="unique")
    op.drop_column("tasks", "number")
    op.drop_column("users", "last_task_number")
