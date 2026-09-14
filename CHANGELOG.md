# Changelog

## v0.2.0 — 2026-09-14

- Gün sonu raporları ve günlük satış özeti içeren yönetici fişleri giderlerden ayrılır.
- Panel ve Telegram üzerinde gider belgesini gün sonu taslağına dönüştürme; hatada eski kaydı koruma, eşzamanlı istek koruması ve yönetici onayı.
- Gelir belgelerinde günlük ciro, tarih, Z numarası ve ödeme dağılımını gösteren panel ayrıntısı; onay sonrası güncel durum.
- Tedarikçi hesabında alış/borç/ödeme hareketleri, ödeme veya manuel borç girişi ve isteğe bağlı önceki borç.
- SupplierDebt tablosu ve Alembic e83c14b70a62 migration'ı.
- Canlıda mevcut yönetici özeti ve karşılaştırılabilir alış fiyatı değişiklikleri Git sürümüne dahil edildi.

### Validation

Yerel genel regresyon: 708 geçti, 5 PostgreSQL testi ayrı bağlantı olmadığı için atlandı. Son gelir/Z raporu testleri: 42 geçti. Playwright masaüstü ve mobil hesap, dönüştürme ve gelir onayı akışları geçti. AI/Telegram testleri mock kullanır.

### Deployment

Bu sürüm HAZ servisi için hazırlanmıştır. Pietra ayrı servis, veritabanı ve storage ile önceki sürümünde tutulur. Açılışta mevcut Alembic mekanizması yeni tabloyu ekler; eski kayıtlar dönüştürülmez veya otomatik onaylanmaz.
