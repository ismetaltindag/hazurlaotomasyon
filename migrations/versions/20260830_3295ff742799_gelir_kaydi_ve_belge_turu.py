"""gelir kaydi ve belge turu

Gelir tarafı açılıyor: gün sonu (Z) raporu fotoğrafı fiş akışının aynısından
geçip `daily_incomes`'a yazılıyor.

İki şey ekleniyor:

1. **`receipts.kind`** (`expense` | `income`, varsayılan `expense`). Belge
   makinesi tek kalıyor; ayrılan tek şey hangi şemayla okunduğu ve hangi
   tabloya yazıldığı. Mevcut kayıtların hepsi `expense` oluyor ve gider
   sorguları etkilenmiyor — `report.fetch_rows` `ExpenseRecord`'a inner join
   yaptığı için gelir belgeleri (gider kaydı olmayanlar) doğal olarak dışarıda
   kalıyor.
2. **`daily_incomes`** tablosu: rapor tarihi, Z no, KDV dahil ciro, KDV, ödeme
   türü kırılımı ve fiş sayısı. `report_date` üzerinde **unique kısıt yok**:
   iki yazarkasası olan işletme aynı gün iki Z raporu basar, kısıt ikinci
   kasayı sisteme sokulamaz hâle getirirdi. Aynı tarihe ikinci kayıt şüphe
   olarak bildirilir, engel değil.

`ReceiptKind`, `add_column` ile eklenen ilk yeni enum tipi. Postgres'te
`CREATE TYPE` ayrıca çalıştırılmak zorunda (önceki enum'lar `create_table` ile
geldiği için tip otomatik oluşuyordu); SQLite'ta `Enum.create` sessizce hiçbir
şey yapmıyor. Bunu atlamak "lokalde geçer, VPS'te migration patlar" demekti.

Revision ID: 3295ff742799
Revises: 9c1a4f7b2e51
Create Date: 2026-08-30 17:26:14.734256+03:00
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '3295ff742799'
down_revision: Union[str, None] = '9c1a4f7b2e51'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

receipt_kind = sa.Enum('expense', 'income', name='receiptkind')


def upgrade() -> None:
    op.create_table(
        'daily_incomes',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('receipt_id', sa.Integer(), nullable=False),
        sa.Column('report_date', sa.DateTime(timezone=True), nullable=True),
        sa.Column('z_number', sa.String(length=32), nullable=True),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('subtotal', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('vat_total', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('gross_total', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('cash_total', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('card_total', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('meal_card_total', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('other_total', sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column('ticket_count', sa.Integer(), nullable=True),
        sa.Column('approved_by_id', sa.Integer(), nullable=True),
        sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'created_at', sa.DateTime(timezone=True),
            server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False,
        ),
        sa.Column(
            'updated_at', sa.DateTime(timezone=True),
            server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ['approved_by_id'], ['personnel.id'],
            name=op.f('fk_daily_incomes_approved_by_id_personnel'),
        ),
        sa.ForeignKeyConstraint(
            ['receipt_id'], ['receipts.id'],
            name=op.f('fk_daily_incomes_receipt_id_receipts'),
        ),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_daily_incomes')),
        sa.UniqueConstraint('receipt_id', name=op.f('uq_daily_incomes_receipt_id')),
    )
    with op.batch_alter_table('daily_incomes', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_daily_incomes_report_date'), ['report_date'], unique=False
        )

    # Postgres'te tipi elle oluştur; SQLite'ta no-op.
    receipt_kind.create(op.get_bind(), checkfirst=True)
    with op.batch_alter_table('receipts', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                'kind', receipt_kind, server_default='expense', nullable=False
            )
        )
        batch_op.create_index(batch_op.f('ix_receipts_kind'), ['kind'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('receipts', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_receipts_kind'))
        batch_op.drop_column('kind')
    receipt_kind.drop(op.get_bind(), checkfirst=True)

    with op.batch_alter_table('daily_incomes', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_daily_incomes_report_date'))
    op.drop_table('daily_incomes')
