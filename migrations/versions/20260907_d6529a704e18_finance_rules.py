"""Add business-local learned finance report rules without altering expense data."""
from alembic import op
import sqlalchemy as sa

revision = 'd6529a704e18'
down_revision = 'c4312ef067ab'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('bank_report_rules',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('direction', sa.String(12), nullable=False),
        sa.Column('pattern', sa.String(120), nullable=False),
        sa.Column('counterparty', sa.String(120), nullable=False),
        sa.Column('category', sa.String(32), nullable=False),
        sa.Column('updated_by_id', sa.Integer(), sa.ForeignKey('personnel.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))


def downgrade():
    op.drop_table('bank_report_rules')
