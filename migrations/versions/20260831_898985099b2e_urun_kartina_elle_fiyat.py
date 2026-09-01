"""urun kartina elle fiyat

Ürün kartına elle girilebilen referans fiyat.

Neden gerekiyor: reçete maliyetlerinin hesaplanamamasının baskın sebebi
eşleşmeyen malzeme değil, temel malzemelerin hiç okunabilir birim fiyatla fişe
girmemiş olması. Gerçek veride "TUZ" 18 reçetede, "KİMYON" 8 reçetede maliyeti
bloke ediyordu; 32 reçetenin yalnızca 1'inin maliyeti tamdı.

Neden ayrı kolonlar: fiyatın kaynağı bugüne kadar hep onaylı belgeydi
(`pricing.priced_filters`). Elle girilen değeri sahte bir `line_items` satırı
olarak yazmak, denetlenebilir bir belgeye dayanıyormuş gibi göstermek olurdu.
Ayrı kolonda durup `ProductPrice.source == "elle"` ile etiketleniyor ve belge
fiyatı varsa **hiç kullanılmıyor**.

Kim ve ne zaman girdiği de saklanıyor (`manual_price_by_id`, `manual_price_at`):
elle girilen bir sayı, kaynağı sorulabilir olmadıkça güvenilmez.

Revision ID: 898985099b2e
Revises: 3295ff742799
Create Date: 2026-08-31 20:39:04.785510+03:00
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '898985099b2e'
down_revision: Union[str, None] = '3295ff742799'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.add_column(sa.Column('manual_unit_price', sa.Numeric(precision=14, scale=4), nullable=True))
        batch_op.add_column(sa.Column('manual_price_unit', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('manual_price_vat_included', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('manual_price_vat_rate', sa.Numeric(precision=6, scale=4), nullable=True))
        batch_op.add_column(sa.Column('manual_price_note', sa.String(length=160), nullable=True))
        batch_op.add_column(sa.Column('manual_price_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('manual_price_by_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_products_manual_price_by_id_personnel'), 'personnel', ['manual_price_by_id'], ['id'])



def downgrade() -> None:
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_products_manual_price_by_id_personnel'), type_='foreignkey')
        batch_op.drop_column('manual_price_by_id')
        batch_op.drop_column('manual_price_at')
        batch_op.drop_column('manual_price_note')
        batch_op.drop_column('manual_price_vat_rate')
        batch_op.drop_column('manual_price_vat_included')
        batch_op.drop_column('manual_price_unit')
        batch_op.drop_column('manual_unit_price')

