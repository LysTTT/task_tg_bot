"""Deduplicate saving a task draft across retries."""
from alembic import op
import sqlalchemy as sa

revision = "a413e29c7d10"
down_revision = "81e5ac9b17d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("creation_key", sa.Text(), nullable=True))
    op.create_unique_constraint("uq_tasks_user_creation_key", "tasks", ["user_id", "creation_key"])


def downgrade() -> None:
    op.drop_constraint("uq_tasks_user_creation_key", "tasks", type_="unique")
    op.drop_column("tasks", "creation_key")
