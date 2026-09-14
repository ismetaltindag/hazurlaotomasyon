"""Manual supplier debt entries, separate from expenses and payments."""
from alembic import op
import sqlalchemy as sa

revision = "e83c14b70a62"
down_revision = "d6529a704e18"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "supplier_debts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("suppliers.id"), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("incurred_on", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.String(255)),
        sa.Column("entered_by_id", sa.Integer(), sa.ForeignKey("personnel.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("amount > 0", name="positive_amount"),
    )
    op.create_index("ix_supplier_debts_supplier_id", "supplier_debts", ["supplier_id"])
    op.create_index("ix_supplier_debts_incurred_on", "supplier_debts", ["incurred_on"])


def downgrade():
    op.drop_table("supplier_debts")
