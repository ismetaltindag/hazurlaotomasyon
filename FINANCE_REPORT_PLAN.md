# Bağımsız Finans Raporu — uygulama planı

## Amaç
Ayın ekstre hareketlerini açıklamak; belge eşleştirmesi yapmamak ve gider/cari
kayıtlarını değiştirmemek. Mevcut banka Excel düzeltmesi korunur.

## Uygulama sırası
1. Testler: kalıcı Yeni Erdem kuralı, değişen işlem numaraları, benzer isimlerin
   karışmaması, çelişen kurallar, ay/hesap/para birimi ayrımı, mükerrer yükleme,
   yetki iptali ve gider/cari kayıtlarına dokunulmaması.
2. BankReportRule tablosu ve yalnızca bu tabloyu ekleyen Alembic migration.
   HAZ/Pietra ayrı veritabanlarını kullanmayı sürdürür; tenant şeması yok.
3. Bağımsız finans servis/API: mevcut BankStatement/BankMovement kayıtlarını
   okur. Kullanıcı onaylı ad desenleri kategoriye kalıcı bağlanır; belirsiz
   eşleşmeler sınıflandırılmadan gösterilir. Kurallar düzenlenebilir/silinebilir.
4. Sol menüde Finans Raporu: ayrı upload, ay/hesap/para birimi, aylık özet,
   kategori dağılımı, büyük ödemeler, sınıflandırma ve kural yönetimi.
   PDF için tarayıcı yazdırma görünümü; ayrıca Excel uyumlu CSV.
5. Tam test suite, izole PostgreSQL migration/kalıcılık/rekabet testleri,
   1366px ve 390px tarayıcı renderları. Commit/yayın otomatik yapılmaz.

## Doğruluk sınırları
- Giriş gelir, çıkış gider veya net hareket kâr olarak isimlendirilmez.
- Tek rapor tek hesap/kart ve tek para birimi içerir; kur dönüşümü yapılmaz.
- Aynı dosyadaki aynı bilgili iki hareket korunur. Örtüşen dosyalar arasındaki
  aynı bilgili tekrarlar adetleri korunarak tekilleştirilir ve açıkça raporlanır.
- Tarih aralığı hareket tarihidir; tüm ayın ekstresinin bulunduğunu garanti etmez.
- Kategori öğrenmesi kullanıcı kuralıdır; onaylanmamış AI tahmini kesin veri sayılmaz.
- Eski eşleştirme API'si çalışmaya devam eder, yeni rapor onu çağırmaz.

## Tamamlanma
647 test (PostgreSQL dahil), 1366/390 px render, kalıcı atama, yeni ekstre yükleme
ve bütün hareketleri içeren PDF doğrulandı. Ardından gelen açık yayın talebiyle
08.09.2026'da HAZ/Pietra yayını tamamlandı. Ayrıntılar FINANCE_REPORT.md içinde.
