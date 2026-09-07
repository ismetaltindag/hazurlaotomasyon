"""Add isolated statement evidence and reconciliation decisions."""
from alembic import op
import sqlalchemy as sa

revision = 'c4312ef067ab'
down_revision = 'f49b430e2a12'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('bank_statements',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('fingerprint', sa.String(64), nullable=False, unique=True),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('account_label', sa.String(80), nullable=False),
        sa.Column('file_path', sa.String(512), nullable=False),
        sa.Column('file_type', sa.String(8), nullable=False),
        sa.Column('uploaded_by_id', sa.Integer(), sa.ForeignKey('personnel.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_table('bank_movements',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('statement_id', sa.Integer(), sa.ForeignKey('bank_statements.id', ondelete='CASCADE'), nullable=False),
        sa.Column('transacted_on', sa.DateTime(timezone=True), nullable=False),
        sa.Column('description', sa.String(240), nullable=False),
        sa.Column('amount', sa.Numeric(14,2), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('direction', sa.String(12), nullable=False),
        sa.Column('reference', sa.String(80)),
        sa.Column('signature', sa.String(64), nullable=False),
        sa.Column('decision', sa.String(24), nullable=False),
        sa.Column('receipt_id', sa.Integer(), sa.ForeignKey('receipts.id', ondelete='SET NULL')),
        sa.Column('decision_note', sa.String(240)),
        sa.Column('decided_by_id', sa.Integer(), sa.ForeignKey('personnel.id', ondelete='SET NULL')))
    for column in ('statement_id', 'signature', 'receipt_id'):
        op.create_index('ix_bank_movements_' + column, 'bank_movements', [column])


def downgrade():
    op.drop_table('bank_movements')
    op.drop_table('bank_statements')
