# Finans Raporu

Sol menüdeki Finans Raporu, yüklenen banka/kart ekstreleri üzerinden bağımsız
aylık analiz sunar. Belge kontrolü yapmaz; gider, gelir veya cari kayıt oluşturmaz.

## Kullanım

1. Ekstre Yükle ile Excel/PDF ekle. Aynı hesap için aynı hesap adını kullan.
2. Ay, hesap/kart ve para birimini seç.
3. Giriş/çıkış/net hareket, kategori dağılımı, büyük ödemeler ve aylık özeti gör.
4. Bir hareketten Karşı tarafı tanıt seçeneğini aç. Örneğin açıklamada bulunan
   Yeni Erdem adını Tedarikçi ödemesi kategorisine bağla.
5. Aynı adı içeren banka çıkışları, sonraki yüklemeler dahil otomatik kategorilenir.
   Kart hareketleri ve girişler ayrı kural kapsamıdır. Tarih ve işlem numaraları
   tanıma metnine dahil edilmez. Benzer fakat farklı sözcükler eşleşmez.
6. Atamayı düzenle ile kategori/adı değiştir; Öğrenilen karşı taraflar bölümünden
   hatalı kuralı unuttur. İki kural çelişirse hareket otomatik sınıflandırılmaz.

Kurallar HAZ/Pietra'nın ayrı veritabanlarında saklanır. İlk atama kullanıcı
tarafından yapılır; bu sürüm kendiliğinden AI kategorisi tahmin etmez. Aylık
değerlendirme hesaplanmış verilerden üretilir. Kural değişikliği geçmiş aylara da
yansır; raporlar dondurulmuş muhasebe kayıtları değildir.

## Kapsam ve doğruluk

- Her rapor tek hesap/kart ve para birimi içindir; farklı paralar toplanmaz.
- Giriş satış, çıkış gider ve net hareket kâr veya hesap bakiyesi sayılmaz.
- Aynı dosya tekrar kayıt oluşturmaz. Örtüşen dosyalardaki tarih, açıklama,
  tutar, yön ve varsa referansı aynı hareketler maksimum tekrar adedi korunarak
  tekilleştirilir. Çıkarılan satırlar kaynaklarıyla gösterilir. İşlem kimliği
  bulunmadığında bu, aynı bilgili hareket karşılaştırmasıdır; banka mutabakatı
  garantisi değildir. Aynı dosya içindeki ayrı tekrarlar korunur.
- Tarih kapsamı hareket tarihleridir; tam ayın ekstresinin yüklendiği varsayılmaz.
- Sınıflandırılmamış hareketler toplamlardan atılmaz; ayrı kategoride gösterilir.
- PDF / Yazdır, bütün hareketleri içeren tarayıcı PDF çıktısı üretir. CSV çıktısı
  da tüm satırları içerir ve metin alanlarında Excel formül çalıştırılmasını önler.
- PDF ekstre okuma servisi bu çalışmada değiştirilmedi. Önceden bildirilen uzun
  PDF yanıtının kesilmesi/JSON hatası ayrı bir iş olarak açıktır. Excel okuma ve
  rapordan PDF üretme doğrulandı; bunlar PDF ekstre okumasından farklı akışlardır.

## Şema ve yayın

`d6529a704e18` migration'ı yalnızca `bank_report_rules` tablosunu ekler.
Mevcut tablolar değiştirilmez. Model ve migration birlikte yayınlanmalıdır.
08.09.2026 tarihinde kullanıcı onayıyla HAZ ve Pietra'da yayınlandı; commit
oluşturulmadı. İki veritabanı yedeklendi ve migration uygulandı. PostgreSQL dahil
647 test geçti. Canlıda hazır olma, panel, finans seçenekleri ve erişim denetimi
doğrulandı; Pietra'nın mevcut ekstresiyle rapor ve CSV yanıtları da doğrulandı.
HAZ'da henüz yüklenmiş ekstre olmadığından hesap listesi boş döndü.

Yayın: `haz-expense-agent:finance-v1-20260908`.
Yedekler: `/opt/haz-release-backups/finance-v1-20260908/`.
Geri dönüş imajı: `haz-expense-agent:rollback-finance-v1-20260908`; yeni migration
dosyasını içerdiği için kural tablosunu silmeden önceki arayüze dönüşü destekler.

Yeni API: `/panel/api/finans/secenekler`, `/rapor`, `/kurallar`, `/export.csv`.
API ve servis güncel aktif admin/manager kaydını kontrol eder. Eski ekstre
eşleştirme API'si korunur; yeni ekran bu API'nin karar/eşleştirme işlevlerini çağırmaz.

Tarayıcı kontrolleri: 1366 ve 390 piksel; yükleme, kalıcı öğrenme, yenileme,
29 hareketin tamamını içeren PDF, tedarikçiler görünümü ve yatay taşma kontrolü.
PostgreSQL kontrolleri geçici ayrı veritabanında; kural rekabeti, yeni bağlantıda
kalıcılık ve migration ileri/geri dönüşünde mevcut giderlerin korunması.
