"""recete satis kdv orani

Menü fiyatı müşterinin gördüğü **KDV dahil** fiyat olarak kabul edildi
(karar: İsmet, 2026-08-28). Food cost'u aynı tabanda karşılaştırmak ve fiyat
önerisini geri çevirmek için satış KDV oranı gerekiyor.

Oran neden reçete bazında: yiyecek-içecek hizmetiyle alkollü içeceğin satış
KDV'si aynı değil, sistemde hem tabak hem kokteyl reçetesi var. Kolon
**nullable**: boş bırakılan reçete türünün config'teki varsayılanını
kullanır, yani mevcut 32 reçetenin hiçbiri elle doldurulmak zorunda değil.

Revision ID: 9c1a4f7b2e51
Revises: 14a59614a091
Create Date: 2026-08-28 00:00:00.000000+03:00
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '9c1a4f7b2e51'
down_revision: Union[str, None] = '14a59614a091'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('recipes', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('menu_vat_rate', sa.Numeric(precision=6, scale=4), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table('recipes', schema=None) as batch_op:
        batch_op.drop_column('menu_vat_rate')
