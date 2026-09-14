# Hazurla UI System
Tarih: 2026-09-08. Gelecek geliştirmeler için standart; bu görevde HTML/CSS/JS değiştirilmedi.

## Mevcut durum
panel.html + panel.css + panel.js mevcut tasarım sisteminin temelidir. Tedarikçilerdeki açık tema, sakin marka rengi, KPI, uyarı listesi ve detay çekmecesi devam ettirilir.
Desktop sidebar yaklaşık 240px, içerik maksimum 1400px; son CSS katmanında 1200px ve altında drawer kullanılır. 1366px desktop kalıcı sidebar gösterir.
panel.css içinde eski/yeni selector ve breakpoint katmanları birikmiştir. panel.js monolitinde eski/yeni dashboard render fonksiyonları birlikte bulunur. finance.js/finance.css ve statements.js kendi yardımcılarını içerir; fetch/format/state davranışları tekrarlanır. Bu tespitler şimdi refactor gerekçesi değildir.

## Navigation
Hedef gruplama:
| Grup | Ekranlar |
|---|---|
| GENEL | Yönetici Özeti; Bugün Kontrol Et |
| OPERASYON | Belgeler; Tedarikçiler; Fiyat Değişimleri |
| FİNANS | Finans Raporu; Ay Sonu |
| MALİYET | Ürünler; Reçeteler |
| YÖNETİM | Personel & Yetkiler; Ayarlar |

Belge Ekle üstte ana eylem, Yardım altta yardımcı giriş olarak kalır. Yönetici Özeti yöneticinin genel görünümü; Bugün Kontrol Et operasyon kuyruğudur.
Mevcut menüde Yönetici Özeti yok. Ürün birim fiyatları, Reçeteler, Gelirler ve Tedarikçi alış analizi Diğer Araçlar altında; Personel ve yetkiler Ayarlar altında. Gelirler gibi çalışan işlevler hedef gruplamaya geçerken kaybedilemez; kesin yerleşimi ayrı UI işidir. Bu görev menüyü değiştirmez.

## Layout
- Desktop-first, responsive; 240px sabit sidebar, küçük header ve maksimum 1400px ortalanmış içerik.
- 1366px temel masaüstü testi; 1920px ekranda içerik sınırsız genişlemez.
- Tablet/telefon drawer; desktop hamburger yok. Drawer Escape ile kapanır, odağı geri verir.
- Sayfa padding 24–32px, kart aralığı 16–20px, bölüm aralığı 24–32px; telefonda padding 16px.
- Kartlar 12–16px radius, ince border, hafif shadow; uyarı dışındaki kartlarda sakin yüzey.
- Header: sayfa/breadcrumb ve kullanıcı/işletme menüsü. Finansal şirket seçicisi/konsolidasyon eklenmez.

## Typography
Profesyonel B2B: sayfa başlığı 24–30px, KPI 26–32px, kart başlığı 13–15px, body 14–15px, yardımcı 12–13px.
Her metin bold olmaz; başlık → değer → açıklama → eylem hiyerarşisi kurulur. Parasal değerlerde tabular rakamlar tercih edilir. Mevcut font ailesi korunur.

## Color System
Sıcak nötr sayfa, beyaz kart, koyu okunaklı metin ve mevcut sakin marka accent'i.
Green = sağlıklı/olumlu; amber = dikkat; red = kritik; blue = bilgi/eylem. Durum metni/ikon eşlik eder; renk tek başına anlam taşımaz.
Marka accent'i ve semantik uyarılar ayrıdır; her KPI farklı renkli kutu olmaz. Açık tema esas; dark tema aynı kontrast ve anlamı korur.

## Components
| Component | Standart |
|---|---|
| KPI Card | Başlık, değer, kapsam/tarih, gerekiyorsa tek bağlantı; en fazla 4 ana KPI. |
| Donut Chart | Az kategori, Diğer, tutar/pay metni ve tablo alternatifi; veri yoksa boş durum. |
| Trend Chart | Dönem ve seri açık; kısmi ay etiketli, eksik değer sıfır çizilmez. |
| Variance Bar | Mevcut/önceki dönem, mutlak ve yüzde değişim; önceki sıfırsa yüzde yok. |
| Alert List | Sorun, neden önemli, biliniyorsa parasal etki, tek eylem. |
| Data Table | Taraması kolay başlıklar, sağ hizalı para, tek ana aksiyon; mobil öncelikli kolonlar. |
| Status Badge | Metin + semantik renk; backend enum doğrudan gösterilmez. |
| Drawer | Kaynak belge, alanlar, satırlar, düzeltme ve geçmiş korunur; erişilebilir odak yönetimi. |
| Empty State | Veri bulunmadığını ve sonraki eylemi anlatır; sıfır finansal başarı mesajı değildir. |
| Loading State | Yerleşimi koruyan placeholder ve erişilebilir yükleniyor bildirimi. |
| Error State | Kısa kullanıcı mesajı + Tekrar dene; stack trace/provider ayrıntısı yok. |

Bunlar ortak sözleşmedir; hepsi bugün ayrı JS komponenti olarak mevcut değildir. Yeni framework/chart kütüphanesi bu dokümanla yetkilendirilmez.

## Interaction
Gör → Anla → Müdahale Et.
Örnek (yalnızca tasarım örneği, üretim verisi değil): Açık Borç / ₺314.500 / 8 tedarikçi / Hesapları Gör.
Aksiyon ilgili filtreli kayda gider; desteklenmeyen bağlantı veya sahte veri gösterilmez.
Kritik eylemler yalnızca ikon olmaz; hedefler en az 44px civarı, görünür klavye focus, alan yanında validation. Tabloda birincil Detay, ikincil işlemler erişilebilir menüde.

## Financial UX Rules
- TL ve diğer para birimleri açık ve sağ hizalı; para birimleri toplanmaz.
- Cari borç anlık, gider/ciro dönemlik ise kartlar bunu açıkça söyler.
- Önceki dönem tarihleri ve karşılaştırılan gün sayısı gösterilir.
- Gider artışı otomatik fiyat artışı veya kâr düşüşü diye yorumlanmaz.
- Banka nakit akışı, Z cirosu ve tedarikçi borcu farklı kavramlardır.
- Grafik metin/tablo eşdeğeri sunar; hover tek bilgi kanalı değildir.
- Kaynak/güncellik uyarısı rakamın yanında; sahte güven yüzdesi yok.
- Boş, hesaplanamayan ve gerçek sıfır ayrılır. Teknik hata boş veri gibi gösterilmez.

## JS Architecture Direction
Gelecek hedef; bu görevde panel.js bölünmez:
```text
app/web/static/
  core/
    api.js
    format.js
    state.js
  components/
    kpi-card.js
    donut-chart.js
    trend-chart.js
    variance-bars.js
    alert-list.js
    data-table.js
    drawer.js
  modules/
    management-summary.js
    documents.js
    suppliers.js
    finance.js
    month-end.js
```
Önce yeni ekran mevcut bileşen/yardımcıları kullanır. Sonraki sınırlı çıkarımlar davranış testleriyle yapılır; toplu yeniden yazım yapılmaz. Frontend gösterim formatlar; kanonik finansal toplam veya bakiye hesaplamaz.

## AI DEVELOPMENT CONTEXT
- Önce panel.html içindeki ilgili bölüm, panel.css içindeki son ilgili selector ve panel.js renderer okunur.
- Finans ekranı: finance.js/finance.css; eski ekstre akışı: statements.js. Ortak stiller kopyalanmaz.
- Tedarikçiler tasarımını ve belge drawer işlevlerini koru; 1366px/390px render ile doğrula.
- Finansal değerler mevcut backend servislerinden gelir; anlam için ARCHITECTURE.md ve MANAGEMENT_SUMMARY_PLAN.md kullan.
- Bu dosya hedef standarttır; mevcut menü/JS organizasyonu değişmiş sayılmaz.
