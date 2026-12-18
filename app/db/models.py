"""SQLAlchemy modelleri — PRD §Veritabanı + §22 (audit).

Şema **Alembic ile** yönetiliyor (`migrations/`); uygulama açılışta
`alembic upgrade head` çalıştırıyor (bkz. app/db/init.upgrade_schema). Bu
dosyada bir kolon eklemek tek başına yeterli değildir — karşılığında bir
revizyon üretilmeli, yoksa üretimdeki veritabanı o kolonu hiç görmez.

`Base.metadata.create_all` yalnızca testlerde kullanılıyor: testler her
çalıştırmada boş bir veritabanı kuruyor, orada migration zinciri gereksiz.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    MetaData,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.core.enums import (
    DocumentType,
    MergeStatus,
    PaymentMethod,
    PaymentStatus,
    ReceiptKind,
    ReceiptStatus,
    RecipeType,
    Role,
)


# Kısıtların adı olmak zorunda: SQLite'ta kolon eklemek tabloyu yeniden kurmayı
# gerektiriyor (batch mode) ve isimsiz bir foreign key yeniden kurulamıyor —
# "Constraint must have a name" hatası tam olarak bu. Kural şimdi konuluyor
# çünkü sıradaki modüller (ürün, reçete, cari) şemayı defalarca değiştirecek.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Personnel(Base, TimestampMixin):
    """Yetkili kullanıcı — PRD §Personel yetkilendirmesi."""

    __tablename__ = "personnel"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, index=True, nullable=False
    )
    name: Mapped[str] = mapped_column(String(128))
    role: Mapped[Role] = mapped_column(Enum(Role), default=Role.staff)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    receipts: Mapped[list["Receipt"]] = relationship(back_populates="uploader")


class Category(Base, TimestampMixin):
    """Gider kategorisi — DB'den yönetilebilir (PRD §15)."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    label_tr: Mapped[str] = mapped_column(String(128))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class Supplier(Base, TimestampMixin):
    """Tedarikçi hafızası — PRD §20.1.

    `name` insan için (ilk görülen yazım), eşleştirme `normalized_name` ve
    `sort_key` üzerinden yapılır (bkz. services/supplier.py).
    """

    __tablename__ = "suppliers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(256), index=True)
    # Türkçe karakterleri katlanmış, unvan eki atılmış kanonik ad.
    normalized_name: Mapped[str] = mapped_column(
        String(256), index=True, server_default="", default=""
    )
    # Sözcükleri alfabetik sıralanmış hâli — sıra farkı aynı firmayı ayırmasın.
    sort_key: Mapped[str] = mapped_column(
        String(256), index=True, server_default="", default=""
    )
    tax_number: Mapped[str | None] = mapped_column(String(32), index=True)
    default_category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id")
    )

    # --- Açılış bakiyesi (cari) ---
    # Sistem sıfırdan başladı; tedarikçilere sistemden önceki borç burada.
    #
    # **None ile 0 aynı şey DEĞİL.** None = "hiç girilmedi", 0 = "borcu yoktu".
    # İkisini karıştırmak, girilmemiş bir bakiyeyi sıfır sayıp eksik borç
    # göstermek olur — bu projedeki "sessiz sıfır yok" kuralının tam konusu.
    opening_balance: Mapped[float | None] = mapped_column(Numeric(14, 2))
    # Bakiyenin geçerli olduğu tarih. Bu tarihten ÖNCEKİ alış ve ödemeler
    # bakiyenin içinde sayılır, tekrar toplanmaz (bkz. services/ledger.py).
    opening_balance_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    opening_balance_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("personnel.id")
    )
    opening_balance_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    opening_balance_note: Mapped[str | None] = mapped_column(String(255))
    common_payment_method: Mapped[PaymentMethod | None] = mapped_column(
        Enum(PaymentMethod)
    )
    transaction_count: Mapped[int] = mapped_column(default=0)
    last_document_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Bu tedarikçi bir başkasıyla birleştirildiyse hedefi gösterir. Satır
    # silinmiyor: birleştirme önerileri ona FK ile bağlı ve denetim geçmişinin
    # "hangi kayıttan birleşildi" bilgisini koruması gerekiyor. Çözümleme bu
    # işaretçiyi takip eder, ölü satıra eşleşmez.
    merged_into_id: Mapped[int | None] = mapped_column(
        ForeignKey("suppliers.id"), index=True
    )

    # Alias'lar bilerek ORM ilişkisi DEĞİL. Async oturumda `supplier.aliases`
    # erişimi lazy yükleme tetikleyip MissingGreenlet'e düşüyor; ilişki hiçbir
    # yerde gerekmiyordu. Silme zaten FK'deki ON DELETE CASCADE ile korunuyor.


class SupplierAlias(Base, TimestampMixin):
    """Bir tedarikçinin bilinen yazımları.

    Yönetici "bu ikisi aynı firma" dediğinde buraya bir satır düşer; aynı yazım
    bir daha sorulmaz. Öğrenme mekanizması bu tablo.
    """

    __tablename__ = "supplier_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(
        ForeignKey("suppliers.id", ondelete="CASCADE"), index=True
    )
    raw_name: Mapped[str] = mapped_column(String(256))
    normalized_name: Mapped[str] = mapped_column(String(256), unique=True, index=True)
    sort_key: Mapped[str] = mapped_column(String(256), index=True)


class SupplierMergeSuggestion(Base, TimestampMixin):
    """"Bu ikisi aynı firma olabilir" önerisi — karar yöneticinin.

    `source` yeni açılmış (şüpheli) tedarikçi, `candidate` mevcut olan.
    Kabul edilirse source'un kayıtları candidate'a taşınır ve adı alias olur.
    """

    __tablename__ = "supplier_merge_suggestions"

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey("receipts.id"), index=True)
    source_supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    candidate_supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    score: Mapped[float] = mapped_column(Numeric(4, 3))
    status: Mapped[MergeStatus] = mapped_column(
        Enum(MergeStatus), default=MergeStatus.pending, index=True
    )
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("personnel.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Receipt(Base, TimestampMixin):
    """Yüklenen belge + AI çıktısı + durum makinesi (PRD §17)."""

    __tablename__ = "receipts"

    id: Mapped[int] = mapped_column(primary_key=True)
    uploader_id: Mapped[int] = mapped_column(ForeignKey("personnel.id"))
    status: Mapped[ReceiptStatus] = mapped_column(
        Enum(ReceiptStatus), default=ReceiptStatus.received, index=True
    )
    # Gider belgesi mi gün sonu (Z) raporu mu. Varsayılan `expense`, yani
    # mevcut kayıtların hepsi ve fotoğraf atan personelin her belgesi gider;
    # gelir yolu yalnızca `/gunsonu` ile açılıyor. Gider sorguları bu kolonu
    # bilmek zorunda değil: `ExpenseRecord`'a inner join yaptıkları için gelir
    # belgeleri (gider kaydı olmayanlar) doğal olarak dışarıda kalıyor.
    kind: Mapped[ReceiptKind] = mapped_column(
        Enum(ReceiptKind), default=ReceiptKind.expense, index=True,
        server_default=ReceiptKind.expense.value,
    )

    # Dosya
    file_path: Mapped[str | None] = mapped_column(String(512))
    file_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    perceptual_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    mime_type: Mapped[str | None] = mapped_column(String(64))

    # AI ham çıktısı (structured output) + güven puanları
    raw_extraction: Mapped[dict | None] = mapped_column(JSON)
    field_confidence: Mapped[dict | None] = mapped_column(JSON)
    model_used: Mapped[str | None] = mapped_column(String(64))

    # Personel açıklaması
    note: Mapped[str | None] = mapped_column(Text)

    uploader: Mapped["Personnel"] = relationship(back_populates="receipts")
    expense: Mapped["ExpenseRecord | None"] = relationship(
        back_populates="receipt", uselist=False
    )


class ExpenseRecord(Base, TimestampMixin):
    """Onaylandığında kesinleşen gider kaydı — PRD §21.3 export satırları."""

    __tablename__ = "expense_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("receipts.id"), unique=True)

    document_type: Mapped[DocumentType] = mapped_column(
        Enum(DocumentType), default=DocumentType.receipt
    )
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), index=True)
    supplier_name: Mapped[str | None] = mapped_column(String(256))
    # Belgede okunan vergi/TC no — tedarikçi kimliğinin en güçlü anahtarı.
    # Belgeye ait olduğu için burada da saklanır (tedarikçininki değişebilir).
    tax_number: Mapped[str | None] = mapped_column(String(32), index=True)
    document_number: Mapped[str | None] = mapped_column(String(64))
    document_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    currency: Mapped[str] = mapped_column(String(3), default="TRY")

    # Para alanları — DECIMAL (float değil!)
    subtotal: Mapped[float | None] = mapped_column(Numeric(14, 2))
    vat_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    grand_total: Mapped[float | None] = mapped_column(Numeric(14, 2))

    payment_method: Mapped[PaymentMethod | None] = mapped_column(Enum(PaymentMethod))
    payment_status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus), default=PaymentStatus.unknown
    )
    is_undocumented: Mapped[bool] = mapped_column(Boolean, default=False)

    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("personnel.id"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    receipt: Mapped["Receipt"] = relationship(back_populates="expense")


class DailyIncome(Base, TimestampMixin):
    """Gün sonu (Z) raporundan çıkan ciro kaydı — giderin gelir karşılığı.

    `ExpenseRecord` ile bilerek simetrik: aynı belge makinesinden geçiyor, aynı
    şekilde onaylandığında kesinleşiyor.

    Farklı kasalar aynı gün rapor verebilir. Onaylı raporlar tarih + kasa +
    Z numarası üzerinden tekil kimlik alır; eski kimliği eksik kayıtlar
    yönetim raporunda kısmi veri olarak gösterilir.
    """

    __tablename__ = "daily_incomes"

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("receipts.id"), unique=True)

    # Z raporunun kapsadığı işletme günü (saat kısmı anlamsız).
    report_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    z_number: Mapped[str | None] = mapped_column(String(32))
    register_id: Mapped[str | None] = mapped_column(String(64))
    # Only approved reports claim an identity; drafts and rejected copies may coexist.
    approved_identity: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    currency: Mapped[str] = mapped_column(String(3), default="TRY")

    # Para alanları — DECIMAL. `gross_total` müşterinin ödediği, yani KDV dahil.
    subtotal: Mapped[float | None] = mapped_column(Numeric(14, 2))
    vat_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    gross_total: Mapped[float | None] = mapped_column(Numeric(14, 2))

    # Ödeme türü kırılımı — Z raporunda basılı. Dört kolon, alt tablo değil:
    # yazarkasa sabit bir küme basıyor ve kırılım her ekranda toplamla birlikte
    # sorgulanıyor. Toplamı `gross_total`'a eşit değilse **sessizce
    # düzeltilmiyor**, uyarılıyor (panel düzeltmesindeki aynı kural).
    cash_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    card_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    meal_card_total: Mapped[float | None] = mapped_column(Numeric(14, 2))
    other_total: Mapped[float | None] = mapped_column(Numeric(14, 2))

    # Gün içinde kesilen fiş sayısı — ortalama sepet için.
    ticket_count: Mapped[int | None] = mapped_column()

    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("personnel.id"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    receipt: Mapped["Receipt"] = relationship()


class Product(Base, TimestampMixin):
    """Ürün kartı — fiş satırlarının bağlandığı kalem.

    Tedarikçiden farklı olarak burada **bulanık eşleştirme yok**: "TAM YAĞLI
    SÜT 1L" ile "YARIM YAĞLI SÜT 1L" karakter olarak çok benzer ama farklı
    ürün. Yalnızca birebir normalize ad ya da yöneticinin tanımladığı takma ad
    eşleşir; gerisi yeni kart açar.
    """

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(256), index=True)
    normalized_name: Mapped[str] = mapped_column(String(256), unique=True, index=True)
    # kg | lt | adet — reçete ile fişin ortak dili (bkz. services/units.py)
    base_unit: Mapped[str | None] = mapped_column(String(8))
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    merged_into_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id"), index=True
    )

    # Legacy and automatically extracted cards remain unreviewed until a manager acts.
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(255))

    # Elle girilen referans fiyat. Belgeden gelen fiyatın **yerine geçmez**,
    # yalnızca hiç belge fiyatı yokken kullanılır ve her ekranda "elle
    # girildi" diye etiketlenir (`ProductPrice.source == "elle"`).
    #
    # Neden gerekiyor: reçete maliyetlerinin açılmamasının baskın sebebi
    # eşleşmeyen malzeme değil, temel malzemelerin hiç okunabilir birim
    # fiyatla fişe girmemiş olması (gerçek veride "TUZ" 18 reçetede, "KİMYON"
    # 8 reçetede maliyeti bloke ediyordu). Bir kez "TUZ 15 TL/kg" yazmak
    # onlarca reçeteyi açıyor.
    #
    # Neden ayrı kolon: fiyatın kaynağı bugüne kadar hep onaylı belgeydi
    # (`pricing.priced_filters`). Elle girilen değeri sahte bir satır kalemi
    # olarak yazmak, denetlenebilir bir belgeye dayanıyormuş gibi göstermek
    # olurdu — bu tabloda durup ayrı etiketleniyor.
    manual_unit_price: Mapped[float | None] = mapped_column(Numeric(14, 4))
    manual_price_unit: Mapped[str | None] = mapped_column(String(8))
    # Elle fiyatin KDV tabani **sorulmak zorunda**. Recete motoru KDV tabanini
    # satir kalemlerinden okuyor; elle fiyat girilen urunde satir kalemi hic
    # yok, dolayisiyla taban bilinmezse maliyet yine hesaplanamiyor (fiyat
    # girildigi halde!). Tahmin etmiyoruz: %20'ye varan sessiz hata olurdu.
    manual_price_vat_included: Mapped[bool | None] = mapped_column(Boolean)
    manual_price_vat_rate: Mapped[float | None] = mapped_column(Numeric(6, 4))
    manual_price_note: Mapped[str | None] = mapped_column(String(160))
    manual_price_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    manual_price_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("personnel.id")
    )


class ProductAlias(Base, TimestampMixin):
    """Bir ürünün bilinen yazımları — fişten fişe değişen kısaltmalar."""

    __tablename__ = "product_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True
    )
    raw_name: Mapped[str] = mapped_column(String(256))
    normalized_name: Mapped[str] = mapped_column(String(256), unique=True, index=True)


class LineItem(Base, TimestampMixin):
    """Fişin tek bir ürün satırı.

    `supplier_id` ve `document_date` bilerek burada da tutuluyor (gider
    kaydında da varlar): fiyat geçmişi sorguları "şu üründen şu dönemde ne
    ödedim" biçiminde ve üç tablolu join olmadan çalışsınlar diye.
    """

    __tablename__ = "line_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[int] = mapped_column(
        ForeignKey("receipts.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column(default=0)

    raw_name: Mapped[str] = mapped_column(String(256))
    normalized_name: Mapped[str] = mapped_column(String(256), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)

    # Temel birime çevrilmiş miktar; çevrilemediyse ikisi de NULL kalır.
    quantity: Mapped[float | None] = mapped_column(Numeric(14, 4))
    unit: Mapped[str | None] = mapped_column(String(8))
    quantity_raw: Mapped[str | None] = mapped_column(String(64))

    amount: Mapped[float | None] = mapped_column(Numeric(14, 2))
    unit_price: Mapped[float | None] = mapped_column(Numeric(14, 4))

    # Satır tutarı KDV dahil mi? Fişten fişe değişiyor: ÖKC fişinde satırlar
    # genel toplama, e-faturada ara toplama denk geliyor. Tahmin etmiyoruz —
    # satır toplamını ara toplam ve genel toplamla karşılaştırıp buluyoruz
    # (bkz. services/line_items._detect_vat_basis). Belirlenemezse NULL.
    vat_included: Mapped[bool | None] = mapped_column(Boolean)
    # Belgenin efektif KDV oranı (KDV / ara toplam). İki KDV görünümü arasında
    # çevirmek için gerekli.
    vat_rate: Mapped[float | None] = mapped_column(Numeric(6, 4))

    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id"), index=True)
    document_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )


class Recipe(Base, TimestampMixin):
    """Tabak, kokteyl ya da ara hazırlık reçetesi.

    `portions` kaç porsiyon çıktığı: maliyet **porsiyon başına** raporlanır,
    reçetenin tamamı için değil. 4 kişilik bir sosun toplam maliyeti menü
    fiyatı belirlemeye yaramaz.
    """

    __tablename__ = "recipes"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), index=True)
    normalized_name: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    recipe_type: Mapped[RecipeType] = mapped_column(
        Enum(RecipeType), default=RecipeType.dish, index=True
    )
    portions: Mapped[float] = mapped_column(Numeric(10, 3), default=1)
    # Ara hazırlıklarda çıkan miktar (ör. 2,5 lt sos) — üst reçete bundan
    # ne kadar kullandığını yazabilsin diye.
    yield_quantity: Mapped[float | None] = mapped_column(Numeric(12, 4))
    yield_unit: Mapped[str | None] = mapped_column(String(8))
    # Müşterinin gördüğü fiyat, yani **KDV dahil** satış fiyatı.
    menu_price: Mapped[float | None] = mapped_column(Numeric(12, 2))
    # Satış KDV oranı. Menü fiyatı KDV dahil tutulduğu için food cost'u aynı
    # tabanda karşılaştırmak (KDV hariç maliyet / KDV hariç fiyat) ve fiyat
    # önerisini müşteriye gösterilecek biçime çevirmek için gerekiyor.
    # Boşsa reçete türünün config'teki varsayılanı kullanılır: yiyecek-içecek
    # hizmetiyle alkollü içeceğin satış KDV'si aynı olmadığı için tek global
    # oran yetmiyor (bkz. services/recipe.menu_vat_rate).
    menu_vat_rate: Mapped[float | None] = mapped_column(Numeric(6, 4))
    notes: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class RecipeItem(Base, TimestampMixin):
    """Reçetenin bir satırı — ya bir ürün ya da bir alt reçete.

    İkisinden **tam olarak biri** dolu olur. Alt reçete desteği şart: restoran
    reçeteleri iç içe (bir sos beş tabakta kullanılır) ve bunu sonradan
    eklemek maliyet motorunu baştan yazmak demekti.
    """

    __tablename__ = "recipe_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    recipe_id: Mapped[int] = mapped_column(
        ForeignKey("recipes.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column(default=0)

    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    sub_recipe_id: Mapped[int | None] = mapped_column(ForeignKey("recipes.id"), index=True)
    # Eşleşmemiş malzeme adı — ürün kartı bulunamadıysa saklanır ki satır
    # kaybolmasın ve kullanıcı neyin eksik olduğunu görsün.
    raw_name: Mapped[str] = mapped_column(String(256))

    quantity: Mapped[float] = mapped_column(Numeric(14, 4))
    unit: Mapped[str] = mapped_column(String(8))  # kg | lt | adet
    # Fire/zayiat yüzdesi: 100 gr soğanın 10 gr'ı kabuk. 10 -> maliyet %10 artar.
    waste_percent: Mapped[float] = mapped_column(Numeric(5, 2), default=0)
    note: Mapped[str | None] = mapped_column(String(160))


class Payment(Base, TimestampMixin):
    """Tedarikçiye yapılan ödeme — cari bakiyenin eksi tarafı.

    **Ödeme belirli bir faturaya bağlanmıyor.** Türkiye'de tedarikçiyle
    çalışma şekli bu: ay içinde alınır, toplu ödenir. Her ödemede fatura
    seçmek zorunlu olsa giriş sürtünmesi artardı ve bu modülün gerçek riski
    kod değil, **ödemeyi girme alışkanlığı** — girilmeyen ödeme bakiyeyi
    yanlış ama güvenilir görünümlü yapar.

    Kaybedilen bir şey yok: "hangi fatura ödenmedi" sorusu, ödemeleri en eski
    faturadan başlayarak (FIFO) okuma anında dağıtarak türetilebilir. Yani
    yaşlandırma sonradan, veri modeli değişmeden açılabilir.
    """

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(
        ForeignKey("suppliers.id"), index=True
    )

    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    # Ödemenin YAPILDIĞI tarih — kaydın girildiği tarih değil. İkisi aynı
    # olmuyor: akşam verilen para ertesi gün giriliyor ve bakiye tarihi
    # yanlış olursa aylık mutabakat tutmaz.
    paid_on: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # Nakit / havale / kart. `credit` ve `unpaid` burada anlamsız: bir ödemeyi
    # "veresiye" yapmak diye bir şey yok.
    method: Mapped[PaymentMethod | None] = mapped_column(Enum(PaymentMethod))
    note: Mapped[str | None] = mapped_column(String(255))

    entered_by_id: Mapped[int | None] = mapped_column(ForeignKey("personnel.id"))

    supplier: Mapped["Supplier"] = relationship()


class SupplierDebt(Base, TimestampMixin):
    """Elle girilen cari borç; gider belgesi veya ödeme değildir."""

    __tablename__ = "supplier_debts"
    __table_args__ = (CheckConstraint("amount > 0", name="positive_amount"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    incurred_on: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    note: Mapped[str | None] = mapped_column(String(255))
    entered_by_id: Mapped[int | None] = mapped_column(ForeignKey("personnel.id"))


class AuditLog(Base):
    """Değiştirilemez işlem geçmişi — PRD §22."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("personnel.id"))
    action: Mapped[str] = mapped_column(String(64))  # upload/extract/edit/approve/reject...
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey("receipts.id"), index=True)
    old_value: Mapped[dict | None] = mapped_column(JSON)
    new_value: Mapped[dict | None] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(String(32), default="telegram")


class BankStatement(Base, TimestampMixin):
    """Import evidence only; never contributes to expense or ledger totals."""
    __tablename__ = 'bank_statements'
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    account_label: Mapped[str] = mapped_column(String(80))
    file_path: Mapped[str] = mapped_column(String(512))
    file_type: Mapped[str] = mapped_column(String(8))
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey('personnel.id', ondelete='SET NULL'))


class BankMovement(Base):
    __tablename__ = 'bank_movements'
    id: Mapped[int] = mapped_column(primary_key=True)
    statement_id: Mapped[int] = mapped_column(ForeignKey('bank_statements.id', ondelete='CASCADE'), index=True)
    transacted_on: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    description: Mapped[str] = mapped_column(String(240))
    amount: Mapped[float] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(String(3))
    direction: Mapped[str] = mapped_column(String(12))
    reference: Mapped[str | None] = mapped_column(String(80))
    signature: Mapped[str] = mapped_column(String(64), index=True)
    decision: Mapped[str] = mapped_column(String(24), default='pending')
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey('receipts.id', ondelete='SET NULL'), index=True)
    decision_note: Mapped[str | None] = mapped_column(String(240))
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey('personnel.id', ondelete='SET NULL'))


class BankReportRule(Base, TimestampMixin):
    """Business-local, user-confirmed statement classification; no ledger effects."""
    __tablename__ = 'bank_report_rules'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    direction: Mapped[str] = mapped_column(String(12))
    pattern: Mapped[str] = mapped_column(String(120))
    counterparty: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(32))
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey('personnel.id', ondelete='SET NULL'))
