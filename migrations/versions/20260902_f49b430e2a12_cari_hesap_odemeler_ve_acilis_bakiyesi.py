"""cari hesap: odemeler ve acilis bakiyesi

Eklemeli migration: mevcut hiçbir kolon değişmiyor, hiçbir veri taşınmıyor.

`payments` tablosu tedarikçiye yapılan ödemeleri tutuyor; `suppliers`'a
açılış bakiyesi alanları geliyor (sistem sıfırdan başladı, sistemden önceki
borç oradan geliyor). Bakiye SAKLANMIYOR, hareketlerden hesaplanıyor —
saklanan bakiye ile hesaplanan bakiye bir gün ayrışır ve hangisinin doğru
olduğu bilinmez (bkz. app/services/ledger.py).

Revision ID: f49b430e2a12
Revises: 898985099b2e
Create Date: 2026-09-02 23:16:31.695158+03:00
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'f49b430e2a12'
down_revision: Union[str, None] = '898985099b2e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# `PaymentMethod` enum'unun değerleri. Burada elle yazılıyor: migration
# modelden okumamalı, yoksa model ileride değişince bu revizyon geçmişi
# yeniden yazmış olur.
PAYMENT_METHODS = (
    "cash",
    "business_card",
    "personal_card",
    "bank_transfer",
    "credit",
    "unpaid",
    "other",
)


def _payment_method_type():
    """`paymentmethod` tipi — Postgres'te YENİDEN YARATILMAMALI.

    Tip zaten var: `expense_records.payment_method` onu kullanıyor. Postgres'te
    `create_table` içindeki `sa.Enum` varsayılan olarak `CREATE TYPE` yayar ve
    tip mevcutsa `DuplicateObject` verir — hata migration zincirinin TAMAMINI
    geri aldırır ve uygulama hiç açılmaz.

    Bu tuzağa bu projede bir kez düşüldü (çift unique kısıt, `4b573be8d2fe`):
    SQLite'ta sessizce geçen, Postgres'te açılışı engelleyen bir fark. O yüzden
    burada dialect'e göre ayrılıyor.
    """
    if op.get_bind().dialect.name == "postgresql":
        return postgresql.ENUM(
            *PAYMENT_METHODS, name="paymentmethod", create_type=False
        )
    return sa.Enum(*PAYMENT_METHODS, name="paymentmethod")


def upgrade() -> None:
    op.create_table(
        "payments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("supplier_id", sa.Integer(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        # Ödemenin YAPILDIĞI tarih; kaydın girildiği an `created_at`'te.
        sa.Column("paid_on", sa.DateTime(timezone=True), nullable=False),
        sa.Column("method", _payment_method_type(), nullable=True),
        sa.Column("note", sa.String(length=255), nullable=True),
        sa.Column("entered_by_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["entered_by_id"],
            ["personnel.id"],
            name=op.f("fk_payments_entered_by_id_personnel"),
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["suppliers.id"],
            name=op.f("fk_payments_supplier_id_suppliers"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payments")),
    )
    with op.batch_alter_table("payments", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_payments_paid_on"), ["paid_on"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_payments_supplier_id"), ["supplier_id"], unique=False
        )

    with op.batch_alter_table("suppliers", schema=None) as batch_op:
        # Hepsi nullable: `None` = "açılış bakiyesi girilmedi" ve bu 0'dan
        # farklı bir bilgi. Varsayılan 0 vermek, girilmemiş bakiyeyi "borcu
        # yoktu" saymak olurdu.
        batch_op.add_column(
            sa.Column("opening_balance", sa.Numeric(precision=14, scale=2), nullable=True)
        )
        batch_op.add_column(
            sa.Column("opening_balance_date", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(sa.Column("opening_balance_by_id", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("opening_balance_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("opening_balance_note", sa.String(length=255), nullable=True)
        )
        batch_op.create_foreign_key(
            batch_op.f("fk_suppliers_opening_balance_by_id_personnel"),
            "personnel",
            ["opening_balance_by_id"],
            ["id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("suppliers", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_suppliers_opening_balance_by_id_personnel"),
            type_="foreignkey",
        )
        batch_op.drop_column("opening_balance_note")
        batch_op.drop_column("opening_balance_at")
        batch_op.drop_column("opening_balance_by_id")
        batch_op.drop_column("opening_balance_date")
        batch_op.drop_column("opening_balance")

    with op.batch_alter_table("payments", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_payments_supplier_id"))
        batch_op.drop_index(batch_op.f("ix_payments_paid_on"))

    op.drop_table("payments")

    # `paymentmethod` tipi BİLEREK düşürülmüyor: bu revizyon onu yaratmadı ve
    # `expense_records` hâlâ kullanıyor. Düşürmek geri alma işlemini gider
    # tablosunu bozarak "başarılı" bitirirdi.
