# Finansal veri bütünlüğü düzeltmeleri — 16 Eylül 2026

## R1: Tedarikçi birleştirme

Ödeme, manuel borç, gider, ürün satırı ve alias kayıtları açılış bakiyesiyle
birlikte tek transaction içinde taşınır. Taşınan kayıt kimlikleri ve önceki
açılış bilgileri audit kaydında saklanır. İşlem başarısızsa tamamı geri alınır.
Karara bağlanmış veya hedefi birleşmiş öneri tekrar uygulanamaz.

Açılış politikası: iki bakiye de bilinmiyorsa bilinmiyor olarak kalır.
İki bakiye biliniyor ve kesim tarihleri aynıysa toplamları alınır. Tarihler
farklıysa veya yalnızca bir bakiye biliniyorsa önce mutabakat gerekir;
otomatik tarih taşıma veya eksik bakiyeyi sıfır sayma yapılmaz.

## R2, R3, R6: Belge düzeltmesi ve dönemler

Panel düzeltmeleri tek atomik servis kullanır. Kanonik tedarikçi ve tarih
gider ile ürün satırlarında birlikte güncellenir. Belgedeki serbest metin
tedarikçi adı ile kayıtlı tedarikçi seçimi ayrı alanlardır.

Ödeme şekli temizlenen onaylı gider bilgi bekliyor durumuna döner ve eski onay
bilgileri kaldırılır. Ödeme şekli tamamlanınca yeniden yönetici onayı gerekir.
Bu geçiş, Sheets eşitlemesinde de onaylı satırın kaldırılmasını tetikler.

Tutar değişikliği ürün miktarlarını/fiyatlarını otomatik ölçeklemez. Ürün
satırları belge toplamlarıyla uzlaşmıyorsa KDV tabanı bilinmiyor olur ve
kullanıcıya kontrol uyarısı verilir.

Tarih önceliği belge tarihi, ardından gider kaydının oluşturulma tarihidir.
Ürün ve reçete sorguları aynı politikayı kullanır. Eski satırlarda tarih
boş veya giderden farklıysa fiyatların dönem dağılımı bu düzeltmeyle değişebilir;
ham belge tarihleri geriye dönük yeniden yazılmaz. Panel eksik tarih için
hangi kayıt tarihinin kullanıldığını belirtir.

## R4: Z kimliği

Tarih + kasa kimliği + Z numarası onayda zorunludur. Farklı kasalar ve farklı Z
numaraları aynı gün onaylanabilir. Sayısal Z numaralarında baştaki sıfırlar,
kimliklerde harf büyüklüğü ve fazladan boşluklar normalize edilir. Onaylı
kimlik veritabanındaki tekil anahtarla da korunur. Ret kimlik rezervasyonunu
serbest bırakır. Kimlik düzeltmeleri denetlenir ve yeni bir mükerrer oluşturamaz.

Kasa kimliği OCR şemasında okunur; eksikse panelde belgeden tamamlanır.
Eski raporlara varsayılan kasa yazılmaz, mevcut ciro silinmez. Eski eksik
kimlikler yönetim raporunda kısmi veri ve uyarı olarak gösterilir.

Şema geçişi: `f17b42d8a901`, önceki sürüm `e83c14b70a62`.
Yeni kolonlar nullable olduğu için mevcut gelir kayıtları korunur.
Uygulama sürümüyle birlikte normal migration akışında uygulanmalıdır.

## R5: Yönetim veri kalitesi

KPI ve aylık ciro serileri `quality_status` alanında `complete`, `partial`
veya `unavailable` taşır. Eksik kapanmış gün, eksik Z kimliği, henüz başlamamış
gelir takibi ve açık olan bugün kısmi olarak belirtilir. Mükerrer kimlikli
onaylı rapor varsa ilgili dönem tutarı kullanılamıyor olur.

Eksik gün kontrolü mevcut gelir ekranıyla aynı takvim varsayımını kullanır:
ilk onaylı gelir gününden itibaren takvim günleri; bugün hariç. İşletmenin
kapalı gün takvimi ve kasa başına beklenen rapor takvimi henüz tanımlı değildir.
Dolayısıyla tam durumu, bilinen gün kapsamı ve kimlik kontrollerini ifade eder;
her kasanın bütün raporlarının alındığına dair mutabakat değildir.

Kısmi/kullanılamayan dönemler üzerinden büyüme yüzdesi üretilmez.
Yeni bir kâr KPI'sı veya banka hareketinden muhasebe kaydı oluşturulmaz.
