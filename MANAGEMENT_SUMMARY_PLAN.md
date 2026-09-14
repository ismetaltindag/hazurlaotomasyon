# Yönetici Özeti — Veri Sözleşmesi ve Backend Planı
Tarih: 2026-09-08. İlk tasarım sözleşmesi ve aşağıdaki Sprint 1 uygulama notları. Frontend veya migration oluşturulmadı.

## Sprint 1 — uygulanan sözleşme
- app/services/management_report.py::build_summary ve GET /panel/api/management-summary?month=YYYY-MM eklendi. Aktif admin gerekir; manager/staff erişimi yok. Cache-Control: no-store.
- İlk tasarımdaki value yerine amount; variance alanlarında current_amount/previous_amount; trend içinde expenses kullanılır. Son sprint isteğindeki data_quality ana alandır; data_confidence aynı coverage içeriğinin uyumluluk alias'ıdır, puan değildir.
- Tarihlerde start_date/end_date dahil gün etiketleridir; start/end_exclusive ISO sınırları sorgu kapsamını taşır. comparison_amount hizalı mevcut tutardır; amount ayın bugüne kadarki tamamı olabilir.
- Kayıt olmayan gelir/gider/trend null + empty; gerçek sıfır kayıt varsa 0.00. Parasal hesaplar Decimal, JSON değerleri decimal string.
- ledger.period_payments paid_on üzerinden dönem toplamını tek grup sorgusuyla verir. Açılış kesmesi uygulanmaz; bilanço bakiyesi hâlâ ledger.summary tarafından hesaplanır. Payment ve açılışta currency sütunu yoktur; mevcut yerel cari para birimi esas alınır.
- pricing.comparable_changes son iki onaylı belgeyi ürün/tedarikçi başına tek window sorgusuyla bulur. Şimdilik yalnızca TRY ve kg/lt, aynı bilinen KDV bazı/oranı karşılaştırılır. Adet/ambalaj, aynı belgedeki çoklu satır, yetersiz geçmiş veya uyumsuz çift dışlanır. Yeni uyumsuz alış atlanıp eski fiyatla değişim uydurulmaz. Top 10 ve excluded_pairs döner.
- finance_report.pending_reconciliation_count yalnızca eski kararı pending olan ham import satırlarını sayar. Tüm hesaplar/tüm zamanlar kapsamı ve dosyalar arası tekrar eleme yapılmadığı açıkça döner. Tutarları toplanmaz; hesap seçilmeyen aylık sınıflandırma null kalır.
- Alerts: mevcut Receipt durumları, health.duplicate_groups ve ledger açılış/stale kuralları. Veri alanı eksikliği/uyumsuzluğu ayrıca bildirilir. Banka satırları tek kontrol uyarısında sayılır; open_issues uyarı sayısıdır, banka hareketi sayısı değildir. Belirsiz parasal etki null.
- Gelir takvimi kapsaması ve tüm eski action_center kontrolleri henüz birleşmedi; alerts metadata'sında kapsam eksikleri belirtilir. Finansal hesapların currency alanı extraction varsayılanlarından bağımsız doğrulanmış sayılmaz.
- SQL sorgu sayısı tedarikçi sayısıyla artmaz; mevcut ledger servisinin tüm geçmiş okuma maliyeti korunur. N+1 yokluğu, no-autoflush, yalnızca SELECT ve ayrı DB testleri eklendi. PostgreSQL için yerel test URL'si mevcut değil; gerçek PostgreSQL doğrulaması yapılmadı.
- Aşağıdaki tasarım metnindeki henüz yok/sonraki sprint ifadeleri ilk planın durumudur; bu bölüm uygulanmış farkların kaydıdır. Backend/UI/finansal yazma kapsam sınırları değişmez.

## Önceki planla karşılaştırma
| Konu | Önceki Finans Raporu planı | Bu plan |
|---|---|---|
| Amaç | Tek hesap/dönem banka-kart analizi | Şirketin kayıtlı gelir, gider, cari ve kontrol görünümü |
| Finansal kaynak | BankMovement, BankReportRule | report, income, ledger, pricing, health servisleri |
| Banka rolü | Nakit hareketi/kategori analizi | Ayrı kontrol kapsamı; ciro veya gider yerine geçmez |
| Ortak karar | Deterministik hesap, ayrı şirketler, finansal yazma yok | Aynen korunur |
| Bu faz | Mevcut modülün çalışma mantığı referans | Yalnızca sözleşme; yeni ekran/servis sonraki sprint |

Önceki yaklaşımı genişletir; banka raporunu genel muhasebe kaynağına dönüştürmez. İlk backend sprintinde hazır gelir/gider/cari metrikleri önceliklidir; karşılaştırılabilir fiyat ve birleşik kontrol eksikleri açıkça işaretlenir.

## Endpoint ve erişim
Öneri: GET /panel/api/management-summary?month=YYYY-MM
app/web/routes.py router prefix'i /panel; dolayısıyla önerilen yol mevcut yapıya uygundur.
Tek veri sağlayıcı: gelecekte app/services/management_report.py. Route yalnızca giriş doğrulama, güncel yetki ve serialization yapar. Web api.py modülünü servis içinden çağırmaz; kendi HTTP endpointlerine istek atmaz.
auth.require_api_user + require_admin_personnel ile güncel aktif Personnel ve admin rolü kontrol edilir. Mevcut require_admin_role yalnızca admin kabul eder; V1 bu politikayı izler. Manager/staff 403; oturumu geçersiz/pasif kullanıcı mevcut auth davranışıyla reddedilir. Yeni CFO rolü yaratılmaz; manager erişimi ayrı ürün/yetki kararı gerektirir.
Şirket yalnızca çalışan uygulamanın DB/config bağlamıdır; company_id ile diğer şirkete geçiş yok.
Salt okunur; kayıt, eşleştirme kararı, sınıflandırma kuralı veya audit mutasyonu üretmez. Yanıt Cache-Control: no-store. Geçersiz ay 422; gelecek ay V1 kapsamı dışında 422.

## Ortak veri kuralları
- schema_version: 1; generated_at UTC ISO tarih-saat; business_name yalnızca mevcut config.
- Bütün hesaplar backend Decimal; JSON para ve yüzdeleri decimal string, sayımlar integer. UI formatlar.
- Her blok availability: ready / partial / empty / unavailable ve reason_codes taşır. Dizi alanlarının durumları section_status altında tutulur.
- empty: sorgu başarılı, uygun kayıt yok. unavailable: güvenle üretilemiyor. Hata boş veri gibi sunulmaz.
- Gerçek boş kümenin toplamı 0.00 olabilir, count=0 ve empty ile birlikte. Eksik/uyumsuz finansal alan null + uyarı; sessiz sıfırlama yok.
- API entity nesnesi type/id taşır; web adapter yalnızca mevcut ekranlara güvenli bağlantı üretir.
- Aynı request zamanı yakalanır. Tek AsyncSession üzerinde paralel sorgu çalıştırılmaz. İlk sürüm ayrı servis sorgularının tek transaction snapshot garantisi varmış gibi konuşmaz; kesin snapshot gerekirse ayrı PostgreSQL tasarımı/testi gerekir.
- report.fetch_rows ve income.fetch_rows şu an currency ayırmıyor. V1 desteklenen para birimi TRY olsa bile kayıtlardaki currency önkontrol edilmelidir; karışık/desteklenmeyen durumda etkilenen toplam unavailable olur. Döviz çevrimi veya yeni toplama mantığı icat edilmez. Mevcut extraction varsayılanlarının doğruluğu ayrıca uyarıdır.

## Dönem ve karşılaştırma
İşletme saat dilimi config.timezone (mevcut Europe/Istanbul); aralıklar [start, end).
Ay verilmezse mevcut ay. Mevcut ay KPI aralığı ay başından bugünün sonuna; kapalı ay tam takvim ayıdır.
report.month_to_date_comparison mevcut ay karşılaştırmasını önceki ayla eşit gün sayısına kırpar. Ay uzunluğu farkında KPI kapsamı ile karşılaştırma kapsamı ayrı döner; truncated ve days açıklanır. Kapalı ay, önceki tam takvim ayıyla karşılaştırılır.
period: timezone, requested_month, start, end_exclusive, is_partial, comparison_start, comparison_end_exclusive, current_comparison_start, current_comparison_end_exclusive, comparison_days, comparison_truncated.
Cari bakiye as_of_now; seçilen ay sonu bakiyesi değildir. Banka analizinin kendi UTC ay kapsamı ayrıca belirtilir; gelir/gider aralığıyla sessizce birleştirilmez.

## Yanıt iskeleti
Aşağıdaki alan şeması JSON değerleri için sözleşmedir; örnek üretim tutarı içermez:
```text
schema_version
generated_at
business_name
period { dönem ve karşılaştırma sınırları }
kpis { revenue, expenses, supplier_debt, open_issues }
expense_categories [ { category, category_id, amount, share } ]
variance [ { category, current, previous, absolute_change, percentage_change } ]
supplier_summary [ { supplier_id, supplier_name, purchases, payments, balance, status } ]
price_changes [ { product_id, product_name, supplier_name, previous_price, current_price, percentage_change } ]
alerts [ { id, severity, type, title, description, monetary_impact, entity } ]
trend [ { period, start, end_exclusive, is_partial, revenue, expense } ]
data_confidence { coverage, warnings }
section_status { her dizi için availability, reason_codes, kapsam }
```
Her KPI: value, currency (parasal ise), count (uygunsa), scope, availability, reason_codes. scope selected_period / aligned_comparison / as_of_now gibi açık etiket taşır. Kaynak/uyarı metadata'sı değerle birlikte sunulur.

## Alanların kaynakları ve hesapları
| Alan | Mevcut kaynak/servis | Backend işlemi ve kapsam | Boş/eksik davranışı |
|---|---|---|---|
| kpis.revenue | income.build_summary; onaylı DailyIncome | gross, KDV dahil; seçilen rapor tarihi dönemi | Kayıt yoksa empty; bu işletmenin hiç ciro yapmadığı iddiası değildir. |
| kpis.expenses | report.build_range_report/fetch_rows; onaylı ExpenseRecord | Report.total; seçilen dönem. Belge tarihi yoksa mevcut created_at fallback korunur ve uyarılır. | Boş küme empty; eksik toplamın mevcut sıfır fallback'i güvenilir tutar diye gizlenmez. |
| kpis.supplier_debt | ledger.summary | total_debt; yalnızca pozitif mevcut bakiyeler, as_of_now | total_credit ayrıca metadata; eksik açılış partial. |
| kpis.open_issues | Ortak alert okuyucusu henüz yok; api.build_action_center referans | Normalleştirilmiş tüm uyarıların kararlı id'lerine göre sayı; görünüm limiti öncesi | Mevcut action_center.count konu/bucket sayısıdır, kayıt sayısı olarak alınmaz. Üretilemezse null. |
| expense_categories | Aynı dönem Report satırları/by_category | Tutar ve toplam içindeki pay; atanmamış ayrı kategori | Toplam 0 ise share=null; gider bloğu güvensizse pay da unavailable. |
| variance | Aynı report servisi, hizalı iki aralık; report.change_percent | Kategori birleşimi, current−previous ve değişim yüzdesi | Önceki 0 ise percentage_change=null, base_zero; yalnızca bir dönemde kategori yoksa o tarafta 0. |
| supplier_summary | ledger.summary + dönem report satırları | En yüksek pozitif mevcut bakiyeler; dönem alışları supplier_id ile gruplanır | Dönem ödeme okuyucusu eksikliği aşağıda; eksik açılış status/warning. |
| price_changes | pricing.priced_filters ve LineItem/Receipt verisi | Karşılaştırılabilir son iki alış için mevcut public servis eksik | Şimdilik [] + unavailable/not_implemented; örnek fiyat üretilmez. |
| alerts | health.data_health/duplicate_groups, ledger.summary, income.missing_days; mevcut action_center referans | Kaynak kontrollü uyarı birleştirme; finansal düzeltme yapmaz | Bölüm erişilemiyorsa partial/unavailable; sessiz sağlıklı durumu yok. |
| trend | report.trailing_months_range, report ve income servisleri | Son 6 takvim ayı; seçilen aya göre sınırlar, son dönem kısmiyse işaretli | Kayıtsız dönem empty/count=0; eksik veri ile gerçek sıfır ayrılır. |
| data_confidence | Onay/kuyruk sayıları, health, ledger; isteğe bağlı eski banka kararları | Ayrı kapsamlı coverage ve warnings; puan yok | Desteklenmeyen ölçüm null/unavailable; sıfır sorun uydurulmaz. |

Kategori kimliği report satırındaki category_id ile korunur; etiketten tek başına kimlik oluşturulmaz. Birleşmiş tedarikçilerde mevcut kanonik supplier_id esas alınır.
Variance tutar dağılımını açıklar; miktar/fiyat ayrıştırması olmadan değişimin nedenini fiyat artışı diye ilan etmez. Otomatik AI anlatımı V1 backend işi değildir.

### Tedarikçi sözleşmesi
balance ve status ledger.summary çıktısından gelir. purchases seçilen dönemdeki tüm onaylı alışları ifade eder; yalnızca veresiye alış değildir. Bu ayrım alan açıklamasında ve purchases_scope içinde döner.
payments seçilen dönemde girilmiş Payment toplamı olarak hedeflenir. ledger.summary.paid ve ledger.detail ödeme listesi açılış tarihi kapsamındadır; bunları aylık toplam diye kullanmak yanlıştır.
V1 için payments=null ve unavailable/period_reader_required dönebilir. Tamamlama gerektiğinde ledger içine küçük, salt okunur dönem ödeme okuyucusu eklenir; management_report yeni bakiye formülü yazmaz.
opening_balance_known, last_payment_on ve balance_as_of ek metadata'dır. Durumlar ledger uyarılarından üretilir; hiçbir ödeme kaydı olmaması tek başına kesin borç gecikmesi değildir.

### Fiyat değişimi sözleşmesi
İleride pricing içinde public okuyucu gerekir: aynı ürün, aynı tedarikçi, karşılaştırılabilir birim/para birimi/KDV bazı, iki onaylı kaynak belge ve deterministik tarih/id sırası.
Ek alanlar: supplier_id, unit, currency, vat_basis, previous_receipt_id, current_receipt_id, previous_date, current_date.
Son fiyat seçilen aralığın içinden; önceki uygun alış başlangıçtan önce olabilir. Önceki fiyat 0 veya baz belirsizse yüzde yok/karşılaştırma dışı uyarı.
pricing.product_price dönem ağırlıklı ortalaması, dönem dışı son fiyat ve manuel fallback sunar; bu çıktı iki alış arasındaki artış yerine kullanılamaz. Manuel fallback kaynak fatura sayılmaz.

### Uyarı ve veri güveni sözleşmesi
Her alert id = type + entity kimliği; aynı konu aynı kayıtta yinelenmez. Bir belge farklı iki sorun taşıyabilir; open_issues uyarı sayısıdır, affected_documents ayrı belge sayısıdır. Şiddet critical/warning/info; sınıflandırma açık testlerle sabitlenir.
monetary_impact yalnızca kaynakla doğrulanabiliyorsa amount/currency/basis içerir; şüpheli mükerrer tutar kesin kayıp değildir. Birbiriyle örtüşen uyarı etkileri toplanmaz.

coverage ölçümleri her biri value, scope, availability ve gerekiyorsa denominator içerir:
- approved_documents: seçilen dönemde onaylı gider ve gelir ayrı; tarih bazı belirtilir.
- pending_documents: mevcut operasyon kuyruğu; seçilen ay harcamasıyla aynı kapsam değildir.
- supplier_opening_balance_warnings: ledger'ın raporladığı hesaplar içinde eksik açılış; tüm Supplier tablosunun eksiksiz sayımı diye sunulmaz.
- duplicate_suspects: health.duplicate_groups şüphesi; onaylı/draft kapsamı ve ekstra kayıt sayısı açık.
- missing_income_days: income.missing_days, ilk kayıt ve bugün istisnaları belirtilir; çalışma günü takvimi doğrulaması yok.
- unmatched_bank_movements: ancak eski BankMovement karar kapsamı açık tanımlanırsa; pending kararlar belgelenmemiş gider diye adlandırılmaz. Daha doğru etiket pending_reconciliation_movements.
- unclassified_bank_movements: finance_report.monthly.unknown_count; farklı ölçüm, seçili hesap/para birimi/ay kapsamı. Yönetici endpoint'inde hesap seçimi yoksa V1 null/not_selected.

health.data_health toplam tutarı tüm statüleri kapsayabilir; duplicate_share yönetici güven skoru olamaz. api.build_inbox expense alanları odaklıdır; gelir Receipt'lerini aynı eksik alan testiyle sınıflandırmak yanlıştır. Ortak kind-aware okuyucu için sonraki sprintte küçük servis çıkarımı gerekir; web mantığı kopyalanmaz.
Banka seçimi olmadan farklı hesap/para birimi raporları otomatik toplanmaz. HAZ/Pietra hiçbir koşulda birleştirilmez.

## Hazırlık ve teknik riskler
Hazır: onaylı gider/gelir toplamları, kategori grupları, dönem yardımcıları, güncel cari bakiye ve temel veri sağlığı.
Kısmen hazır: merkezi uyarılar, dönem ödeme dökümü, güvenilir para birimi/eksik alan kapsaması.
Yeni public okuma servisi gerekiyor: iki kaynaklı karşılaştırılabilir fiyat değişimi. Mevcut verinin varlığı tamamlanmış ürün özelliği değildir.
Büyük JS/CSS refactor, yeni framework, migration, otomatik banka finans kaydı bu planın parçası değildir.

## Sonraki tek sprint: salt okunur backend sözleşmesi
Onaydan sonra management_report.py + endpoint + sözleşme testleri: önce hazır gelir/gider/cari/kategori/trend; eksik bloklarda açık unavailable. Finansal normalizasyon, ödeme veya onay davranışı değiştirilmez.
Testler: mevcut report/income/ledger sonuçlarıyla eşitlik; pending/rejected dışlama; ay/gün sınırları; önceki 0; eksik açılış; karışık currency reddi; boş veriler; güncel Personnel yetkisi; finansal tablolarda yazma yok.
PostgreSQL entegrasyonunda gerçek Numeric/tarih davranışı ve ayrı şirket bağlantısı doğrulanır; SQLite tek başına yeterli değildir. Frontend ayrı onaylı sonraki adımdır.

## AI DEVELOPMENT CONTEXT
- Önce ARCHITECTURE.md; sonra report.build_range_report, income.build_summary, ledger.summary, pricing.priced_filters.
- Uyarı kaynakları health.py; api.py::build_action_center yalnızca mevcut sunum referansıdır.
- Auth: app/web/auth.py; route prefix: app/web/routes.py. Banka: finance_report.monthly, finansal yazma yok.
- İlgili testler: test_report.py, test_ledger.py, test_income.py, test_price_pool.py, test_finance_report.py, test_panel_authorization.py; PostgreSQL testleri ayrıca.
- UI için UI_SYSTEM.md; para birimi/KDV/tarih kapsamını gizleme, frontend toplam hesaplamasın.
- Bu plan implementasyon değildir. Yönetici servisi muhasebe mantığını yeniden tanımlamaz.
