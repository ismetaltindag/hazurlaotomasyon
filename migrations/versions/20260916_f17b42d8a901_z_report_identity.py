"""Register identity and a unique claim for approved Z reports.

Existing records remain untouched: a register cannot be inferred from an old
report. Management exposes this missing identity until a manager corrects it.
"""
from alembic import op
import sqlalchemy as sa

revision = "f17b42d8a901"
down_revision = "e83c14b70a62"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("daily_incomes", sa.Column("register_id", sa.String(64), nullable=True))
    op.add_column("daily_incomes", sa.Column("approved_identity", sa.String(64), nullable=True))
    op.create_index("ix_daily_incomes_approved_identity", "daily_incomes",
                    ["approved_identity"], unique=True)


def downgrade():
    op.drop_index("ix_daily_incomes_approved_identity", table_name="daily_incomes")
    op.drop_column("daily_incomes", "approved_identity")
    op.drop_column("daily_incomes", "register_id")
