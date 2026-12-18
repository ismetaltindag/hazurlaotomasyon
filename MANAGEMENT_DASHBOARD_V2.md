# Management Dashboard V2 — uygulama ve kabul notları

Branch: `feature/management-dashboard-v2`. Değişiklikler commit edilmeden incelemeye hazırlanmıştır. Push, merge ve deploy yapılmamıştır. Production veritabanına bağlantı kurulmamıştır.

## 1. Değişen dosyalar
- `app/db/models.py`: ürün inceleme zamanı ve not.
- `app/services/product.py`: birebir alias önceliği, tanıtılmamış liste, elle ürün seçimi, atomik eşleştirme/oluşturma.
- `app/services/recipe_input.py`, `curation.py`: aynı birebir çözümleyici ve alias çakışma koruması.
- `app/services/pricing.py`: canonical birime uymayan satırı fiyat havuzuna katmama; karşılaştırmada en yeni uyumsuz alışın üstünden atlamama.
- `app/services/ledger.py`: mevcut hesap hareketlerinden kronolojik bakiye ve panel audit olayları.
- `app/services/expense.py`: mevcut atomik gider düzeltmesine panel audit olayı.
- `app/services/supplier_registry.py`: eski adı alias olarak koruyan, çakışmayı reddeden tedarikçi düzenleme.
- `app/web/api.py`: mevcut servislerden dashboard, toplu inbox sorgusu, satır ürün bilgisi, cari hareket ve aylık özet.
- `app/web/routes.py`: yetkili yönetici endpointleri ve doğrulama.
- `app/web/templates/panel.html`, `app/web/static/panel.js`, `panel.css`: sekiz bölüm, ürün modalı, cari aksiyonları, responsive düzen.
- `migrations/versions/20260916_a291c8d06f45_product_review.py`: reversible migration.
- `tests/test_management_v2.py`: 10 yeni test.
- Bu belge: uygulama sınırları ve manuel kabul planı.

## 2. Yeni endpointler
Tüm yollar `/panel` altında; etkin admin/manager oturumu gerektirir:
- GET `/api/management/today`
- GET `/api/urunler/tanitilmamis?offset=0&limit=25`
- GET `/api/urunler/secenekler?q=...`
- POST `/api/urunler/alias`
- POST `/api/urunler/satirdan`
- PATCH `/api/satirlar/{line_item_id}/urun`
- PATCH `/api/tedarikciler/{supplier_id}`

Mevcut belge düzeltme, cari ödeme/borç/açılış ve belge yükleme endpointleri yeniden kullanılır.

## 3. DB / migration
Revision `a291c8d06f45`, önceki revision `f17b42d8a901`.
Product'a nullable `reviewed_at` ve `note` eklenir. Eski ürünler tahminle tanıtılmış sayılmaz; alanlar NULL kalır. Önceden mevcut birebir ProductAlias bağlantıları korunur. Downgrade iki yeni alanı kaldırır; mevcut ürün/alias/finansal kayıtları kaldırmaz. Downgrade inceleme zamanı ve not bilgisini kaybettirir.

Migration yalnızca test SQLite veritabanında upgrade/downgrade edilmiştir; production'a uygulanmamıştır.

## 4. Dashboard bölümleri
Bugün Kontrol Et; Finansal Özet; Onay Bekleyen/Eksik Bilgili Belgeler; Tanıtılmamış Ürünler; Fiyat Değişimleri; Tedarikçi Hesapları; Gün Sonu/Z Raporları; Eksik veya Sorunlu Kayıtlar.

Sıfır kontrol kartları sakin görünür. Kartlar ilgili bölüme, belgeye veya tedarikçiye gider. Finansal tutarlar backend'den gelir; onaylı aylık gider ile tüm dönemlerden bekleyen gider ayrıdır. KPI kalite durumu tam/kısmi/hesaplanamıyor olarak gösterilir. Kayıtlı tedarikçi borcu alacak bakiyelerinden ayrı mevcut kaynak tanımını korur. Z tarihi upload tarihinden üretilmez.

## 5. Ürün eşleştirme akışı
Yeni otomatik açılan ürünler inceleme bekler. Yönetici ham fiş adını mevcut karta bağlar veya yeni kart açar. ProductAlias normalize ada birebir kaydedilir; farklı ürüne sessizce taşınamaz. Açık alias, önceden otomatik açılmış ham ad kartından önce çözülür. Boyut tokenları korunur; fuzzy/semantik birleştirme yoktur.

Varsayılan yalnızca seçili satırdır. “Geçmiş satırları da bağla” açıkça seçilirse yalnızca aynı normalize ada sahip, iptal/reddedilmiş/işlenmekte olmayan gider satırları taşınır. Tek satırdaki yanlış bağlantı, hatırlama seçeneği kapatılarak değiştirilebilir; var olan kalıcı alias değişmez.

Yeni kart, alias, satır bağlantıları ve audit tek transaction içindedir. Hata tüm işlemi geri alır. Ürün kartı birimi kg/lt/adet standardındadır; API gr/ml girişini mevcut units servisiyle kg/lt'ye normalize eder. Satırın miktarı veya parasal tutarı değiştirilmez.

## 6. Audit
Yeni olaylar: assign_product_alias, create_product_from_line_item, change_line_item_product, edit_expense, edit_supplier, add_supplier_payment, manual_supplier_adjustment.
Mevcut AuditLog kullanılır: actor, timestamp, source=panel, old/new ve ilgili referanslar. Ürün olayları ham ad, normalized_alias, hedef ürün, etkilenen satır sayısı ve eski satır bağlantılarını içerir.
Eski edit_fields/payment_add/supplier_debt_add olayları mevcut tüketiciler ve regression uyumluluğu için korunmuştur; aynı transaction'da yeni olay adı da yazılır. Bu nedenle bu işlemlerde iki audit olayı görülebilir; iki finansal hareket oluşmaz.

## 7. Testler
Yeni testler: tanıtılmamış ürün; alias ve gelecek çözümleme; farklı boyutun ayrı kalması; çakışma; staff engeli; yeni kart + alias rollback; finansal toplamların değişmemesi; geçmiş isim kapsamı; birim güvenliği; HTTP auth/validation; upload tarihinin Z tarihine dönüşmemesi; inbox'ın tek sorgu olması; tedarikçi yeniden adlandırma ve cari bakiye; migration round-trip.
Mevcut fiyat/recipe/curation/integrity testleri de çalıştırılmıştır. Son tam paket: `python -m pytest -q -p no:cacheprovider --tb=short` → **752 geçti, 5 atlandı, 6 mevcut deprecation uyarısı**. `node --check app/web/static/panel.js` ve `git diff --check` başarılı. Son Chromium senaryosu da başarılı.

Yerel Chromium kabul testi gerçek panel route'larını bellek içi SQLite ile çağırır. Masaüstü ve 390px mobilde örnek satır belge detayından bağlanmış, alias/audit/gelecek çözümleme doğrulanmış; sayfa hatası ve yatay taşma kontrol edilmiştir.

## 8. Bilerek yapılmayanlar
LLM/AI ürün önerisi, embedding, fuzzy auto-link, extraction değişikliği, POS/banka entegrasyonu, stok/ERP, yeni frontend framework, recipe yeniden yazımı, production işlemleri.
Ambalaj dönüşümü Phase 2'dir. Ürün adındaki 200ML kesin hacim kabul edilmez. Adet satırı lt kartına bağlanabilir fakat doğrulanmış dönüşüm olmadan lt fiyat havuzuna girmez ve yöneticiye uyarı gösterilir. Phase 2'de yönetici onaylı paket hacmi ve dönüşüm geçmişi gerekir.
Manuel borç mevcut pozitif borç kaydıdır; keyfi negatif finansal düzeltme eklenmemiştir. Yanlış borç için mevcut auditli silme kullanılır.

## 9. Production öncesi manuel testler
Önce production benzeri, anonimleştirilmiş PostgreSQL staging kopyasında migration upgrade/downgrade ve yeniden upgrade deneyin. Yedek/geri dönüş planını doğrulayın.
- Admin ve manager eşleştirebilsin; staff ve oturumsuz istek reddedilsin.
- Mevcut ürüne bağlama, yeni kart, alias çakışması, yalnızca satır düzeltmesi ve açık geçmiş kapsamını deneyin.
- Onaylı belge tarih/tedarikçi/kategori/ödeme düzeltmesini deneyin; LineItem senkronizasyonu ve ödeme boşaltılınca needs_information davranışını kontrol edin.
- Onaylı/bekleyen tutarları mevcut raporlarla karşılaştırın.
- Cari ödeme, manuel borç, açılış, tedarikçi adı/vergi numarası düzenlemesi ve belge açmayı deneyin. Her adımda audit ve son ekstre bakiyesini karşılaştırın.
- Eksik Z tarihi/kasa/Z no, aynı gün farklı kasa, mükerrer Z ve Telegram eksik alan tamamlama akışını deneyin.
- Mobilde ürün modalı, cari tablo yatay kaydırması ve klavye ile kapatma/odak davranışını kontrol edin.
- Bekleyen/reddedilmiş fiyatları ve farklı birimdeki son alışları kıyaslamaya katmadığını doğrulayın.

### Örnek fiş için adım adım
1. Staging'e “SÜTAŞ 200ML%18YAĞ.KR”, “5 x 64,50”, “322,50 TL” satırlı gider kaydı ekleyin. Dashboard'da Tanıtılmamış Ürünler'de görünmeli.
2. Belgeyi Gör'e basın; satırın Ürün kartı alanı Tanıtılmamış olmalı.
3. Ürüne Bağla'ya basın.
4. KREMA kartını arayıp seçin. “Bu fiş adını sonraki belgeler için hatırla” açık, geçmiş satırlar seçeneği varsayılan kapalı olsun.
5. Kaydet: normalize ham ad için ProductAlias oluşmalı.
6. Seçili LineItem.product_id KREMA id'si olmalı; 322,50 TL gider tutarı aynı kalmalı.
7. assign_product_alias ve change_line_item_product audit olaylarını actor/source=panel/old/new/satır sayısıyla kontrol edin.
8. Aynı normalize ada sahip yeni fiş satırı oluşturun. Tekrar seçim sormadan KREMA'ya bağlanmalı. SÜT 500ML gibi farklı isim kendiliğinden bağlanmamalı.
9. Eşleştirme ve ürün çözümleme sırasında ek AI çağrısı olmadığını çağrı günlüklerinden doğrulayın. Yeni belgenin mevcut OCR süreci bu özellikten bağımsızdır.
KREMA lt birimindeyse adet satırı için ambalaj dönüşümü uyarısı beklenir; 200 ml regex ile çıkarılmaz.

## 10. Riskler / sınırlar
- Legacy otomatik kartlar ilk kullanımda çok sayıda inceleme işi oluşturabilir; yanlış otomatik backfill yerine bu bilinçli tercih edilmiştir.
- Tarihsel satırlar varsayılan taşınmaz. Aynı isim geçmişte birden çok belgede varsa açık geçmiş seçeneği gerekebilir.
- Yerel testler SQLite kullanır; PostgreSQL eşzamanlı transaction/unique conflict davranışı staging'de ayrıca doğrulanmalıdır.
- Liste sınırları görünürdür: ürünler sayfalıdır, fiyat değişimleri en yüksek 10, bekleyen bölüm ilk 25 ve tüm belgeler bağlantısı, sorun listesi ilk 30. Tam problem sayısı ayrıca gösterilir.
- Ambalaj dönüşümü tanımlanana kadar adet→lt/kg alışlarından reçete maliyeti üretilemez.
