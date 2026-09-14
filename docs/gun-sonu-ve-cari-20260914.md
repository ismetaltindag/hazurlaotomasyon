# Gün sonu raporu ve cari hesap güncellemesi

## Kullanım

- Telegram: /gunsonu yazıp raporu gönderin. Günlük satış özeti içeren yönetici fişi de gelir profiliyle okunur.
- Yanlışlıkla gider olarak yüklenen belge: panelde belge detayını açıp **Gün sonu (Z) raporu olarak oku** düğmesine basın.
- Telegram gider taslağında **Bu bir gün sonu (Z) raporu** düğmesi aynı servisi kullanır.
- Rapor günlük ciro, tarih, Z numarası ve ödeme dağılımıyla yeniden onaya gelir. Okunabilir ve doğrulanmış sonuç olmadan mevcut gider kaldırılmaz.
- X ara raporu kapanmış gün sonu olarak onaylanmaz. Normal alış fişindeki tek başına Z NO / EKÜ ibaresi gün sonu tespiti için yeterli değildir.

## Veri davranışı

Dönüştürme, eski gider/ürün satırlarının kaldırılması ve yeni gelir taslağının yazılmasını tek veritabanı işlemiyle yapar. Dosya korunur; işlem audit geçmişine yazılır. Hata durumunda geri alınır. Aynı belgeye eşzamanlı iki dönüştürme tek gelir kaydı oluşturur. Gelir yönetici onayından önce kesinleşmez.

Panel ve Telegram mevcut yetki kontrollerini kullanır. Personel yalnızca kendi onaylanmamış belgesini dönüştürebilir; gelir onayı yönetici/işletme sahibine aittir.

## Cari hesap

Tedarikçi detayındaki kutudan **Ödeme gir** veya **Borç ekle** seçilir. Önceden kalan borç isteğe bağlı ve başlangıçta kapalıdır. Manuel borçlar supplier_debts tablosunda, gider belgelerinden ve ödemelerden ayrı saklanır.

Migration: e83c14b70a62 (önceki d6529a704e18). Uygulamanın mevcut Alembic başlangıç akışı migration'ı uygular. Canlı veritabanına bu çalışma sırasında migration uygulanmadı.

## Doğrulama

- Genel test çalışması: 708 geçti, 5 atlandı; atlanan testler ayrı PostgreSQL test bağlantısı gerektiriyor.
- Son Z raporu/gelir kontrolleri: 42 geçti.
- Cari migration ileri/geri/ileri geçişi geçici SQLite veritabanında mevcut kayıt korunarak doğrulandı.
- Playwright: ödeme ve borç girişleri; giderden gün sonuna dönüştürme; ciro alanlarının gösterilmesi; onay; masaüstü ve mobil görünüm.
- AI yanıtları testlerde sahtedir; gerçek belge OCR doğruluğu bu test sayılarıyla ölçülmüş değildir.
- Gerçek Telegram mesajı, AI çağrısı veya canlı yayın yapılmadı.
