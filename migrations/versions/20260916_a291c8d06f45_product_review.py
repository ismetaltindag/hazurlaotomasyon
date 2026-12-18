"""Explicit product review state; never infer canonical cards from legacy data."""
from alembic import op
import sqlalchemy as sa

revision = "a291c8d06f45"
down_revision = "f17b42d8a901"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("products", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("products", sa.Column("note", sa.String(255), nullable=True))


def downgrade():
    with op.batch_alter_table("products") as batch:
        batch.drop_column("note")
        batch.drop_column("reviewed_at")
