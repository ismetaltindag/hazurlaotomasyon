# Kart ekstresi ve banka dökümü — ilk sürüm

Bağımsız aylık analiz ve kalıcı karşı taraf kategorileri artık Finans Raporu
modülündedir; bkz. [FINANCE_REPORT.md](FINANCE_REPORT.md). Aşağıdaki eşleştirme
akışı eski araç olarak korunur ve yeni finans raporu tarafından kullanılmaz.

Belge Ekle > Kart ekstresi / Banka dökümü üzerinden aktif admin ve manager
kullanıcılar Excel (.xlsx) veya PDF yükleyebilir. Her istek ve servis mutasyonu
Personnel kaydını yeniden doğrular. Orijinal dosya aynı yetkilerle indirilebilir.

## Finansal davranış

Ekstre hareketi gider değildir. Yükleme, eşleştirme, diğer kararlar ve geri alma
ExpenseRecord veya Payment tutarlarını değiştirmez. Kısmi ödeme eşleştirmesi de
cari borç düşmez; mevcut tedarikçi ödeme girişinin yerine geçmez.

Öneriler onaylı giderlerde aynı para birimi, yakın tarih (+/- 7 gün), yeterli
fatura tutarı, aynı tutar veya işyeri adı benzerliğinden üretilir. Kategoriler
mevcut giderden okunur. Bunlar kesin eşleşme değildir. Yönetici orijinal belgeyi
inceleyip karar verir. Bir fatura birden çok hareketle eşleşebilir, toplamları
fatura tutarını aşamaz. Bir hareket bu sürümde bir faturaya bağlanır.

Provizyon ekstreden saklanır; mevcut fişlerde ayrı provizyon alanı olmadığı için
provizyon temelli otomatik eşleştirme yapılmaz. Tam kart/IBAN yerine takma ad
kullanılmalıdır. Aynı dosya farklı hesap adıyla bile yeniden kayıt oluşturmaz.
Örtüşen ekstrelerde aynı hareket bilgileri uyarı üretir, otomatik silinmez.

Kararlar: giderle eşleştir, belgesi eksik, transfer, kart borcu ödemesi, iade,
mükerrer veya diğer. Kararlar audit log ile saklanır ve geri alınabilir.
Belgesi eksik kararı yeni gider oluşturmaz. Yeni fiş geldiğinde karar geri
alınıp eşleştirme yeniden yapılabilir. Gider silinirse bağlantı SET NULL olur;
ekstre ve audit geçmişi korunur.

## Dosya kapsamı

- Excel: indirilebilir tek sayfalı şablon. Kolonlar sırasıyla Tarih, Açıklama,
  Tutar, Para Birimi, Yön, Provizyon. Formüller kabul edilmez.
- Tarih: YYYY-MM-DD, DD.MM.YYYY veya DD/MM/YYYY. Tutar pozitif, en fazla iki
  ondalık basamaklı. Yön Giriş/Çıkış; TRY, USD, EUR, GBP açıkça belirtilir.
- Ziraat Bankası Hesap Hareketleri Excel dışa aktarımı doğrudan desteklenir.
  Tarih, Fiş No, Açıklama, İşlem Tutarı, Bakiye kolonları tanınır. Görsel stiller
  kullanılmaz; negatif tutar çıkış, pozitif tutar giriş, hesap başlığındaki TL
  TRY olarak alınır (USD/EUR/GBP de desteklenir). Borç/alacak kontrol toplamları
  okunan hareketlerle eşleşmezse dosyanın tamamı reddedilir. Fiş No provizyon
  olarak kullanılmaz; orijinal dosyadan görülebilir. Bilinmeyen satırlar atlanmaz.
  Diğer banka biçimleri için mevcut şablon kullanılmalıdır. Excel yapay zekâya gönderilmez.
- PDF: mevcut vision sağlayıcısının ayrı ekstre profili, sayfa başına okuma.
  Şifreli, eksik okunmuş, geçersiz veya zorunlu alanları eksik çıktı reddedilir.
  Gerçek banka örnekleriyle doğruluk oranı henüz ölçülmemiştir. Yapay zekâ
  complete=true dediğinde dahi yönetici dosyayla karşılaştırmalıdır.
- En fazla 8 MB, 300 hareket, PDF için 10 sayfa. Multipart gövdesi ayrıştırma
  öncesi ayrıca sınırlanır. XLSX açılmış boyut/dosya sayısı/oran kontrolleri vardır.
- Ekstre listesi son 100 yüklemeyi gösterir. Otomatik fatura alma, otomatik
  banka bağlantısı, gider oluşturma ve çok faturaya ödeme dağıtımı bu kapsamda yok.

## Şema ve yayın

c4312ef067ab yalnızca bank_statements ve bank_movements tablolarını ekler.
Mevcut tablolarda değişiklik yok. Uygulama açılışındaki mevcut Alembic akışı
migration'ı uygular; bu nedenle yalnızca frontend dosyalarını yayınlamak yeterli
değildir. HAZ/Pietra ayrı DB ve storage kullanmaya devam eder. Yeni orijinaller
storage/statements altında mevcut storage yedeğine dahildir.

Bu geliştirmede üretim migration'ı veya yayın yapılmadı. Migration önceki
şemadan başlayarak izole PostgreSQL 16'da, eski kayıtları koruyarak doğrulandı.

## Test

python -m pytest tests -q -p no:cacheprovider --tb=short

PostgreSQL testlerini dahil etmek için STATEMENT_TEST_DATABASE_URL değişkeni
postgresql+asyncpg://.../haz_statement_test adresini göstermeli. Host yalnızca
localhost/127.0.0.1 olabilir; bu DB mutlaka ayrılmış test DB'si olmalıdır.
Testler benzersiz geçici schema oluşturup yalnızca kendi schema'larını temizler.
Üretim veritabanı URL'si kullanılmamalıdır.
