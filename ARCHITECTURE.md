# HAZURLA Architecture
Tarih: 2026-09-08. Kod incelemesine dayanan mevcut durum; hedefler ayrıca belirtilmiştir.

## 1. Product Definition
Hazurla, restoran/horeca işletmelerinin belge, gider, tedarikçi/cari, ödeme, alış fiyatı, reçete maliyeti, Z raporu, banka analizi ve kontrol süreçlerini yönetir. Telegram bir toplama kanalıdır; ürün yalnızca bot veya yasal muhasebe sistemi değildir. Banka analizi gider defterinin yerine geçmez.

Mevcut yapı: Python/FastAPI, python-telegram-bot, async SQLAlchemy/PostgreSQL; panel vanilla HTML/CSS/JS. Giriş noktası app/main.py; modeller app/db/models.py; HTTP paneli app/web/routes.py. SQLite testleri PostgreSQL davranışının kanıtı değildir.

## 2. Financial Sources of Truth
| Gerçek | Kanonik kayıt ve mevcut servis | Sınır |
|---|---|---|
| Gider/alış | ExpenseRecord + Receipt; report.fetch_rows / build_range_report | Yalnızca onaylı Receipt raporlanır; gider kaydı onaydan önce taslak olarak oluşur. |
| Gelir | DailyIncome + onaylı Receipt; income.build_summary | Z raporu kaynaklı gross KDV dahil, net KDV hariçtir. Banka girişi ciro değildir. |
| Cari bakiye | Supplier açılışı + onaylı veresiye alışlar + Payment; ledger.summary/detail | Bakiye ayrı bir banka veya AI toplamından türetilmez. |
| Cari ödeme | Payment; ledger.add_payment/delete_payment | Tedarikçi seviyesindedir; faturaya otomatik dağıtım değildir. |
| Alış fiyatı | Onaylı Receipt üzerindeki LineItem; pricing.priced_filters/product_price | Product.manual_unit_price ayrı, açıkça etiketli fallback kaynaktır. |
| Banka analizi | BankStatement, BankMovement, BankReportRule; statements ve finance_report | Analiz/eşleştirme verisi; gider, gelir veya cari ödeme kaynağı değildir. |

Parasal hesaplar Decimal/SQL Numeric ile yapılır. Mevcut report.ReportRow para birimi taşımaz ve rapor sorguları para birimine göre ayrılmaz; bu nedenle koşulsuz çoklu para birimi desteği varmış gibi sunulamaz.

## 3. Expense Flow
Telegram fotoğraf/PDF (app/bot/handlers.py) veya web ZIP (app/services/bulk_import.py)
→ expense.create_receipt: dosya/hash ve Receipt
→ provider extraction
→ expense.apply_extraction: normalize.parse_money/parse_date/reconcile_totals
→ supplier_registry.resolve, taslak ExpenseRecord, line_items.store
→ ödeme bilgisine göre needs_information / pending_approval
→ expense.approve
→ onaylı gider raporları.

Kategori mevcut uygulamada tedarikçinin default_category_id alanından gelir. AI finansal toplamın sahibi değildir; normalizasyon yalnızca eldeki veriyi işler. LineItem, birim ve miktar normalizasyonundan sonra fiyat havuzuna onayla girer.

Mevcut açıklar: expense.apply_extraction extracted currency/document_type alanlarını ExpenseRecord oluştururken aktarmıyor; model varsayılanları devreye giriyor. approve içinde bütün zorunlu alanları ve eşzamanlı geçişleri garanti eden ortak kapı yok. Web toplu import processing_failed yönetiyor; bütün giriş kanalları için aynı retry garantisi varsayılmamalı. Bunlar bu dokümantasyon göreviyle düzeltilmedi.

## 4. Supplier / Ledger Flow
Supplier ve SupplierAlias kimliği supplier_registry üzerinden çözülür; benzer ad otomatik şirket birleştirme gerekçesi değildir.
ledger.summary mevcut kuralı:
- Açılış tutarı + credit/unpaid onaylı alışlar − Payment.
- Açılış tarihi varsa önceki alış/ödemeler kapsam dışıdır; sınır dahil edilir.
- Cash/card/transfer alışlar açık borca tekrar eklenmez.
- Eksik açılış ile açıkça girilmiş sıfır farklıdır.
- Pozitif bakiyeler total_debt; negatifler ayrı total_credit. Netleştirilmez.
- ledger.detail aynı açılış kapsamındaki alış/ödemeleri gösterir; seçilen ayın tüm hareketleri değildir.

ledger.add_payment, delete_payment ve set_opening_balance finansal mutasyon servisleridir. Rapor servisi bunları çağırmaz. Onaylı belgenin mükerrer şüphesi bakiyeden kendiliğinden düşülmez.

## 5. Income Flow
Telegram Z raporu → income.create_receipt → extraction → income.apply_extraction → taslak DailyIncome → income.approve → income.fetch_rows/build_summary.
Aynı gün birden fazla kasa/Z kaydı mümkündür; kontrol uyarısı tek günlük kayıt zorunluluğu değildir.
Gelir dönemi report_date ile seçilir. Eksik gün kontrolü income.missing_days üzerinden gelir; hiç gelir kaydı olmaması sağlıklı/tam kapsama anlamına gelmez.
income.profitability içindeki gelir−gider farkı stok, tahakkuk ve diğer muhasebe unsurlarını içermez; yasal net kâr veya gerçek ürün satış maliyeti olarak adlandırılmaz.

## 6. Bank / Finance Report Flow
Bank statement data is a reconciliation / analysis source.
It must NOT silently create or mutate expense/cari records.

statements.import_file → deterministik Excel okuyucu veya PDF extraction → BankStatement/BankMovement.
Eski statements.detail/decide/undo akışı belge adayları ve hareket kararları yönetir; gider veya Payment oluşturmaz.
Yeni finance_report.monthly hesap/dönem/para birimi bazında analiz, kurallar, kategori dağılımı ve kontrol uyarıları üretir. save_rule/delete_rule yalnızca sınıflandırma kuralı/audit yazar.
Bilinmeyen kategori belgelenmemiş gider demek değildir. Banka net hareketi kâr, ciro veya hesap bakiyesi değildir. Kart harcaması ve kart borcu ödemesi gider olarak iki kez sayılmaz.

Dosyalar arası tekrar eleme mevcut hareket imzasına bağlıdır; muhasebesel mükerrerlik garantisi değildir. Finans raporunun UTC ay sınırları ile gider raporunun işletme saat dilimi sınırları farklıdır.

## 7. AI Boundaries
AI: belge extraction, sınıflandırma önerisi, düşük güvenli alanların yorumlanması; ileride isteğe bağlı yönetici anlatımı.
AI: kanonik toplam, otomatik banka kaynaklı ExpenseRecord/Payment, sessiz finansal değişiklik veya son muhasebe kararı üretmez.
Öneri, normalizasyon, onay ve raporlama birbirinden ayrılır. Belirsiz veri sıfır veya varsayılan para birimiyle güvenilir hale gelmez.

## 8. HAZ / Pietra Isolation
HAZ ve Pietra iki ayrı şirkettir. docker-compose.yml içindeki app_haz/app_pietra ayrı env, veritabanı ve storage kullanır; aynı PostgreSQL sunucusu şirketlerin aynı finansal veri kümesi olduğu anlamına gelmez.
Gider, cari, gelir, banka, kapanış ve yönetici raporları ayrı kalır. Ortak finans ekranı veya tenant migration bu fazın konusu değildir.

## 9. Reporting Architecture
Mevcut dashboard orkestrasyonu app/web/api.py::build_dashboard/build_action_center içindedir. Sprint 1 ile bağımsız app/services/management_report.py::build_summary eklendi; mevcut dashboard/UI buna geçirilmedi.
/panel/api/management-summary aktif admin için salt okunur aggregation sunar. Dönemlik ödeme okuyucusu ledger, karşılaştırılabilir fiyat okuyucusu pricing, bekleyen banka karar sayısı finance_report içinde kalır; yeni bakiye veya gelir hesabı oluşturulmaz.
Dönem, erişim, eksik veri ve uygulanmış kapsam MANAGEMENT_SUMMARY_PLAN.md içindeki Sprint 1 bölümündedir. Frontend ve migration yoktur.

## 10. Architecture Rules
- Finansal servisleri yeniden kullan; aynı bakiyeyi ikinci bir formülle hesaplama.
- Frontend kanonik toplam hesaplamaz; backend sonuçlarını sunar.
- Rapor agregasyon yapabilir, muhasebe kuralını yeniden tanımlayamaz.
- AI rakamları kaynak gerçek değildir; kaynak belgeye ulaşım korunur.
- Tarih kapsamı, para birimi, KDV bazı ve onay durumu açık olmalıdır.
- Eksik veri, sıfır ve desteklenmeyen hesap ayrı durumlarıdır.
- Güncel Personnel yetkisi auth.py üzerinden kontrol edilir; cookie rolüne güvenilmez.
- Mevcut davranış değişikliği ayrı testli iş olur; bu doküman değişiklik yetkisi değildir.

## AI DEVELOPMENT CONTEXT
- Model: app/db/models.py. Gider: expense.py + report.py; cari: ledger.py; gelir: income.py; fiyat: pricing.py (app/services altında).
- Banka: statements.py + finance_report.py; FINANCE_REPORT.md ve STATEMENT_IMPORT.md import ayrıntıları içindir.
- Panel: app/web/routes.py, api.py, auth.py; panel.html, panel.css, panel.js. UI_SYSTEM.md hedef standardı verir.
- Önce ilgili servis sembolü ve testi okunur; tüm repo taranmaz. Mevcut finans kuralları, onay filtresi ve şirket izolasyonu korunur.
- Sonraki rapor işi MANAGEMENT_SUMMARY_PLAN.md üzerinden; frontend/migration ve finansal yazma eklenmez.
