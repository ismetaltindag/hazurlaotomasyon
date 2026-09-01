"""Sorgular veritabanı lehçesine bağlı olmasın.

Bu dosyanın var olma sebebi bir asimetri: **her test SQLite'ta koşuyor, prod
ise Postgres.** Yani SQLite'a özgü bir SQL fonksiyonu kullanmak 356 testin
hiçbirini bozmaz, yalnızca VPS'te çalışma anında patlar — hem de bir hata
mesajıyla değil, o ekranın hiç açılmamasıyla.

Gerçek örnek: `health.duplicate_groups` bir süre `group_concat` ve `date()`
kullanıyordu (ikisi de SQLite'a özgü; Postgres karşılıkları `string_agg` ve
`::date`). Veri sağlığı kartı lokalde kusursuz çalışıyor, Postgres'te
patlıyordu. Testler bunu göremedi çünkü hepsi SQLite'taydı.

İki farklı şey kontrol ediliyor:

1. **Yasak fonksiyon listesi** — kaynak kodda geçiyor mu (yorumlar hariç).
2. **Alembic zinciri** — migration'lar ham SQLite SQL'i içeriyor mu.

Not: Bu bir dilbilgisi taraması, tam bir kanıt değil. Gerçek güvence iki
lehçede de koşan bir entegrasyon testidir; o Postgres konteyneri CI'a
girdiğinde eklenmeli. O gün gelene kadar bu dosya asimetriyi görünür tutuyor.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "app"
MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"

# SQLAlchemy `func.<ad>` ile çağrıldığında doğrudan SQL'e geçen, SQLite'a özgü
# fonksiyonlar. Postgres karşılıkları yorumda.
SQLITE_ONLY_FUNCS = {
    "group_concat": "Postgres: string_agg",
    "strftime": "Postgres: to_char / date_trunc",
    "julianday": "Postgres: tarih çıkarma",
    "datetime": "Postgres: to_timestamp",
    "sqlite_version": "—",
}

# `func.date(...)` de SQLite'a özgü: Postgres'te `date()` diye bir fonksiyon
# yok, cast (`::date`) ya da `date_trunc` gerekiyor. Ayrı tutuluyor çünkü
# Python'daki `date` tipiyle aynı adı taşıyor ve karışmasın.
SQLITE_ONLY_FUNC_DATE = "date"

RAW_SQLITE_SQL = (
    "INSERT OR REPLACE",
    "INSERT OR IGNORE",
    "PRAGMA ",
    "sqlite_master",
    "AUTOINCREMENT",
)


def _func_calls(path: Path) -> list[tuple[int, str]]:
    """Kaynaktaki `func.<ad>(...)` çağrılarını (satır, ad) olarak döner."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if (
            isinstance(callee, ast.Attribute)
            and isinstance(callee.value, ast.Name)
            and callee.value.id == "func"
        ):
            found.append((node.lineno, callee.attr))
    return found


@pytest.mark.parametrize("path", sorted(APP.rglob("*.py")), ids=lambda p: p.name)
def test_no_sqlite_only_sql_functions(path):
    """`func.group_concat`, `func.strftime`, `func.date` vb. kullanılmıyor.

    AST üzerinden bakılıyor: yorumlarda ve docstring'lerde bu adların geçmesi
    serbest (nitekim `health.py` neden kullanılmadığını anlatıyor), asıl
    aranan şey gerçek çağrı.
    """
    offenders = []
    for lineno, name in _func_calls(path):
        if name in SQLITE_ONLY_FUNCS:
            offenders.append(f"{path.name}:{lineno} func.{name}() — {SQLITE_ONLY_FUNCS[name]}")
        elif name == SQLITE_ONLY_FUNC_DATE:
            offenders.append(
                f"{path.name}:{lineno} func.date() — Postgres'te yok; "
                "gün bazlı gruplama Python'da yapılmalı (bkz. health.duplicate_groups)"
            )
    assert not offenders, "Lehçeye bağlı sorgu: " + " | ".join(offenders)


def test_coalesce_and_count_stay_allowed():
    """Taramanın gerçekten çalıştığının kanıtı: standart fonksiyonlar serbest.

    `func.coalesce`, `func.count`, `func.sum`, `func.min` her iki lehçede de
    var ve kod bunları yoğun kullanıyor. Bu test yasak listesinin fazla geniş
    olmadığını gösteriyor — yoksa "hiçbir şey bulamadı" ile "her şeyi yasakladı"
    ayırt edilemezdi.
    """
    used = {name for path in APP.rglob("*.py") for _, name in _func_calls(path)}
    assert {"coalesce", "count", "sum"} <= used


@pytest.mark.parametrize(
    "path", sorted(MIGRATIONS.rglob("*.py")), ids=lambda p: p.name
)
def test_migrations_have_no_raw_sqlite_sql(path):
    """Alembic zinciri Postgres'te de baştan koşabilmeli.

    HAZ sıfırdan Postgres'te başlıyor, yani baseline dahil tüm zincir orada
    çalışacak. `batch_alter_table` sorun değil (Postgres'te normal ALTER'a
    düşüyor); ham SQLite SQL'i sorun.
    """
    source = path.read_text(encoding="utf-8")
    offenders = [needle for needle in RAW_SQLITE_SQL if needle in source]
    assert not offenders, f"{path.name}: ham SQLite SQL -> {offenders}"


def _enum_add_columns(path: Path) -> list[int]:
    """`add_column(...)` çağrılarından **içinde enum olanların** satırları.

    Dosyada `add_column` ve `sa.Enum(` birlikte geçiyor diye bakmak yetmiyor:
    `tedarikci_kimligi` migration'ında enum `create_table` içinde (tip orada
    otomatik oluşuyor), `add_column`'lar ise düz String. Kaba kontrol onu
    hatalı işaretliyordu — çağrının kendi ağacına bakmak gerekiyor.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def is_enum_call(node) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Enum"
        )

    # Modül düzeyinde `receipt_kind = sa.Enum(...)` biçimi — enum'u bir kez
    # tanımlayıp hem `.create()` hem `add_column` için kullanmak **tercih
    # edilen** desen, o yüzden dedektör adı da çözmek zorunda. Yalnızca çağrıya
    # bakan bir kontrol bu iyi deseni "enum yok" sanıyordu.
    enum_names = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign) and is_enum_call(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        name = callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", "")
        if name != "add_column":
            continue
        for inner in ast.walk(node):
            if is_enum_call(inner) or (
                isinstance(inner, ast.Name) and inner.id in enum_names
            ):
                lines.append(node.lineno)
                break
    return lines


def test_new_enum_columns_create_their_type():
    """`add_column` ile eklenen enum tipi Postgres'te ayrıca oluşturulmalı.

    `create_table` içindeki enum'un tipi otomatik oluşuyor, `add_column`
    içindekinin oluşmuyor — Postgres'te "type does not exist" ile migration
    patlar. `ReceiptKind` bu durumdaki ilk kolon; `Enum.create(checkfirst=True)`
    çağrısı olmadan eklenirse bu test uyarır.
    """
    for path in sorted(MIGRATIONS.rglob("*.py")):
        lines = _enum_add_columns(path)
        if not lines:
            continue
        source = path.read_text(encoding="utf-8")
        assert ".create(op.get_bind(), checkfirst=True)" in source, (
            f"{path.name}:{lines} add_column ile enum eklenmiş ama tip "
            "oluşturulmuyor — Postgres'te migration patlar"
        )


def test_enum_add_column_detector_is_precise():
    """Dedektör `create_table` içindeki enum'u işaretlemiyor.

    Bu testin işi, yukarıdaki kontrolün fazla geniş olmadığını göstermek:
    `tedarikci_kimligi` migration'ında hem `add_column` hem `sa.Enum` var ama
    ikisi ayrı çağrılarda — orada uyarı çıkmamalı.
    """
    supplier = next(MIGRATIONS.rglob("*tedarikci_kimligi.py"))
    assert _enum_add_columns(supplier) == []

    income = next(MIGRATIONS.rglob("*gelir_kaydi_ve_belge_turu.py"))
    assert _enum_add_columns(income), "kind kolonu enum add_column olarak bulunmalı"


def test_models_compile_to_valid_postgres_ddl():
    """Şemanın tamamı Postgres lehçesinde derleniyor.

    HAZ sıfırdan Postgres'te başlıyor, ama her test SQLite'ta koşuyor. Bu
    kontrol sunucu gerektirmeden tip eşlemesini doğruluyor: SQLite her tipi
    hoş görür (hepsini metne indirir), Postgres görmez. Derlenmeyen bir tip
    ancak `docker compose up` anında ortaya çıkardı.

    Tam bir kanıt değil (kısıtların çalışma anı davranışını ölçmüyor) ama
    "tip Postgres'te yok" sınıfını buradan yakalıyoruz.
    """
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    from app.db.models import Base

    pg = postgresql.dialect()
    failures = []
    for table in Base.metadata.sorted_tables:
        try:
            CreateTable(table).compile(dialect=pg)
            for index in table.indexes:
                CreateIndex(index).compile(dialect=pg)
        except Exception as exc:  # noqa: BLE001 - hangi tablo olduğu önemli
            failures.append(f"{table.name}: {type(exc).__name__}: {exc}")

    assert not failures, "Postgres DDL derlenemedi: " + " | ".join(failures)
    assert len(Base.metadata.sorted_tables) >= 14


def test_timestamps_keep_timezone_on_postgres():
    """Tarih kolonları Postgres'te TIMESTAMP WITH TIME ZONE olarak çıkıyor.

    Rapor dönem sınırları yerel saatte hesaplanıp UTC olarak bindleniyor;
    saat dilimi taşımayan bir kolon ay başı/sonu kayıtlarını yanlış döneme
    düşürürdü ve bu SQLite'ta (tzinfo'yu hiç saklamadığı için) görünmezdi.
    """
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from app.db.models import Base

    pg = postgresql.dialect()
    for name, column in (
        ("expense_records", "document_date"),
        ("daily_incomes", "report_date"),
        ("receipts", "created_at"),
    ):
        ddl = str(CreateTable(Base.metadata.tables[name]).compile(dialect=pg))
        line = next(l for l in ddl.splitlines() if l.strip().startswith(column + " "))
        assert "TIMESTAMP WITH TIME ZONE" in line, f"{name}.{column}: {line.strip()}"

