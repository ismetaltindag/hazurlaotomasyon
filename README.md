# HAZ Expense Agent

Telegram üzerinden fiş/fatura toplayan, Claude ile okuyup yapılandıran ve yönetici
onayından sonra gider kaydına dönüştüren MVP. Ayrıntılı kapsam: `../HAZ_EXPENSE_AGENT_PRD.md`.

## Teknoloji

- **Python 3.12**, FastAPI, python-telegram-bot (async)
- **Vision:** Claude **Sonnet 5** (default) + **Opus 4.8** fallback (düşük güvende re-run)
- **DB:** PostgreSQL (SQLAlchemy async)
- **Görüntü:** Pillow (kalite), ImageHash (mükerrer pHash)

## Proje yapısı

```
app/
  config.py            # .env ayarları
  main.py              # FastAPI + webhook/polling başlatma
  core/enums.py        # Durumlar, ödeme yöntemleri, kategoriler
  db/
    models.py          # Personnel, Receipt, ExpenseRecord, Supplier, Category, AuditLog
    session.py         # async engine/session
    init.py            # dev şema + kategori/admin seed
  assets/
    DejaVuSans.ttf     # muhasebe paketi altlıkları (Pillow fontunda Türkçe yok)
  vision/
    base.py            # VisionProvider ABC + ExtractionProfile + ExtractionResult
    schema.py          # gider JSON Schema (PRD §11) + prompt + EXPENSE_PROFILE
    schema_income.py   # Z raporu şeması + prompt (kümülatif toplam yasağı)
    claude_provider.py # Sonnet 5 + Opus fallback, profil bazlı structured output
  services/
    normalize.py       # TR para/tarih normalizasyonu + KDV matematiği
    duplicate.py       # SHA-256 + pHash + Hamming mesafesi
    quality.py         # görüntü kalite kontrolü (PRD §13)
    expense.py         # durum makinesi orkestrasyonu (PRD §17)
    income.py          # gün sonu (Z) raporu -> ciro, kârlılık, eksik günler
    reminder.py        # akşam gün sonu hatırlatması (bağımlılıksız zamanlayıcı)
    bookkeeping.py     # muhasebe paketi: belge PDF'i + Excel + manifest
    report.py          # dönemsel rapor + Excel export (PRD §21)
    health.py          # veri sağlığı ölçümleri
  bot/
    handlers.py        # /start, /rapor, /muhasebe, /gunsonu, foto/PDF, callback
    keyboards.py       # inline butonlar (PRD §18.3)
    setup.py           # Application kurulumu
  web/                 # panel: routes.py + api.py + templates/ + static/
tests/                 # 346 test — modül başına bir dosya
```

## Rapor ve Excel export

Yönetici/admin `/rapor` yazar, inline butondan dönem seçer (Bugün, Son 7 gün,
Bu ay, Geçen ay, Tüm zamanlar). Bot önce metin özeti (toplam, KDV, ödeme şekli
ve tedarikçi kırılımı), ardından iki sayfalı `.xlsx` gönderir:

- **Giderler** — kayıt başına bir satır, dondurulmuş başlık + otomatik filtre,
  altta toplam satırı
- **Özet** — dönem toplamları; ödeme şekli, tedarikçi, kategori ve ay kırılımları

Notlar:

- Rapora **yalnızca `approved`** kayıtlar girer; bekleyen taslaklar sayılmaz.
- Dönem sınırları yerel saatte (`TIMEZONE`) hesaplanır, sorguya UTC olarak
  bindlenir — SQLite tzinfo saklamadığı için bu şart.
- Belge tarihi okunamamış kayıtlarda yükleme tarihi kullanılır (`coalesce`),
  böylece hiçbir onaylı kayıt rapor dışında kalmaz.
- Fişte ara toplam basılı değilse `reconcile_totals` onu genel toplam − KDV
  ile tamamlar (tahmin değil, aritmetik). Üç alandan ikisi bilinmiyorsa
  hiçbir şey türetilmez.

## Muhasebe paketi (`/muhasebe`)

Ay sonunda muhasebeciye tek seferde gönderilecek paket. Yönetici `/muhasebe`
yazar, **kaydı olan** aylardan birini seçer; bot iki (gerekirse üç) dosya
gönderir:

| Dosya | İçerik |
|---|---|
| `..._muhasebe_2026-07.xlsx` | Gider tablosu + Özet + **Muhasebe Paketi** (manifest) sayfası |
| `..._belgeler_2026-07.pdf` | Kapak/manifest sayfası, ardından belge görüntüleri |

Fotoğraflar A4'e yerleştirilir ve alt şeride belge kimliği basılır. **Tutar ve
belge no sağa sabit, kısalan tek şey tedarikçi adı** — ilk sürümde altlık tek
metin olarak kısaltılıyordu ve gerçek veride "Gürmar Urla - 136 (Gürsan Süt ve
Et Ürün. Besi. Gıda İnş. …" satırı doldurup **tutarı** kırpıyordu; belgeyi
tanımlayan en önemli alan kırpılan alan olmuştu.

e-Fatura PDF'leri **olduğu gibi** eklenir, sayfa sayıları korunur. Onlara damga
basmak ancak belgenin üstünü kapatarak mümkün olurdu; belgeyi bozmak
etiketlemekten kötü. O sayfaları manifest ve PDF içi yer imleri tanımlıyor.

### Manifest: iki dosyayı elle eşleştirmemek için

Manifest hem PDF'in kapağında hem Excel'in üçüncü sayfasında: hangi fiş, hangi
bölümün kaçıncı sayfasında. Kapağın kaç sayfa olacağı **belge sayısından
önceden** hesaplanıyor (`_cover_page_count`), çünkü kapak belgelerden önce
geliyor ve yanlış hesaplanırsa manifestteki her numara kayar. Regresyon testi:
`test_bookkeeping.py::test_package_pages_match_manifest`.

### Font neden repoda

`app/assets/DejaVuSans.ttf` (757 KB) bilerek repoda. Pillow'un `load_default()`
fontunda Türkçe karakter yok — "Fiş" **"Fi□"** basıyor — ve Docker imajında hiç
sistem fontu bulunmuyor, yani sistem fontuna güvenmek "İsmet'in Windows'unda
çalışır, VPS'te kutucuk basar" demekti. Nöbetçi test:
`test_vendored_font_has_turkish_glyphs`.

### Sessiz kırpma yok

Paket `TELEGRAM_MAX_UPLOAD_BYTES` (50 MB) sınırını aşarsa **belge sınırından**
bölünür ve "bölüm 1/2, 2/2" olarak gönderilir; her bölümün kendi kapağı ve
kendi manifesti olur, sayfa numaraları bölüm içinde sayılır. Tek başına sınırı
aşan bir belge bölünemez — kendi bölümüne konur ve uyarı verilir. Hiçbir durumda
belge düşürülmez.

Dosyası bulunamayan belge Excel'de kalır, manifestte "dosya yok" yazar ve
uyarıya girer. Excel toplamı **eksilmez**: gider kaydı duruyor, yalnızca
görüntüsü yok.

### Mükerrer: karar kullanıcının, uyarı her durumda

Ay içinde mükerrer şüphesi varsa bot önce sorar: *fazlalıkları çıkar* ya da
*hepsini gönder*. Hangi kopyanın doğru olduğunu sistem bilmiyor (gerçek veride
bazı ürünlerin satırları yalnızca "fazlalık" sayılan kopyalarda okunmuş), o
yüzden karar otomatikleştirilmedi.

Ama **hepsini gönder** seçilse bile uyarı paketin içinde kalır — kapak
sayfasında ve Excel manifestinin ilk satırında. Sessiz kalmak, muhasebecinin
aynı faturayı iki kez işlemesi demek. Tanım `services/health.py` ile aynı
yerden geliyor: iki farklı "mükerrer" tanımı, iki farklı sayı demek.

Gerçek veride ölçüm (Temmuz 2026): 12 belge, 13 sayfa, 2,8 MB; 4 mükerrer grup
(6 fazlalık fiş) tespit edildi ve uyarıya yazıldı.

```bash
python scripts/shot_package.py 2026 7   # paketi üret + kapağı PNG olarak dök
```

## Gelirler ve gün sonu (Z) raporu (`/gunsonu`)

Sistem artık tek yönlü değil: ciro da giriliyor, yani **kâr/zarar** görünüyor.

Giriş yolu: `/gunsonu` yazın, ardından Z raporunun fotoğrafını gönderin.
Fiş akışının tamamı yeniden kullanılıyor — kalite kontrolü, Claude okuma +
Opus fallback, yönetici onayı, denetim kaydı, bildirim.

**Otomatik tip tespiti YOK.** Bir Z raporunu fiş sanmak günün cirosunu gider
yazmak, bir fişi Z raporu sanmak da o günün cirosunu tek fişe indirmek demek;
ikisi de sessiz ve pahalı. Tipi kullanıcı söylüyor. İşaret ilk belgede
tüketiliyor (`/iptal` ile de temizlenir), böylece akışta bir hata olsa bile
sonraki fiş sessizce ciro olarak okunmaz.

Şema tarafı: `receipts.kind` (`expense` | `income`) ile belge makinesi tek
kalıyor. **Gider sorguları etkilenmiyor**, çünkü `report.fetch_rows`
`ExpenseRecord`'a inner join yapıyor ve gelir belgelerinin gider kaydı yok —
doğal olarak dışarıda kalıyorlar. Ciro `daily_incomes` tablosunda.

### En pahalı tuzak: kümülatif toplam

Yazarkasa Z raporunda **iki** toplam basıyor: o günün satışı ve cihazın ilk
kullanımından beri biriken kümülatif toplam ("KÜM. TOPLAM", "GENEL TOPLAM",
"TOPLAM Z"). İkincisini günün cirosu sanmak tek bir günü milyonlarca liralık
gelir gibi gösterir ve grafiği tamamen bozar.

`vision/schema_income.py` promptu bu ayrımı açıkça yasaklıyor ve emin
olunamadığında tutarı **null bırakmasını** istiyor: yanlış tutar vermek, tutar
vermemekten çok daha kötü. Nöbetçi test:
`test_income.py::test_prompt_forbids_cumulative_totals` — yasak promptan
düşerse yakalar, çünkü onu üreten satır başka hiçbir testte görünmez.

Fallback profili de ayrı: giderde `supplier_name` kritik, Z raporunda öyle bir
alan **yok**. Eksik alanın güvenini 0 sayıp her raporu Opus'a göndermek fiş
başına maliyeti iki katına çıkarırdı (`ExtractionProfile.critical_fields`).

### Sessiz düzeltme yok

İki kontrol yapılıyor, ikisi de farklı şeyi yakalıyor:

- **KDV matematiği** — ara toplam + KDV = ciro tutuyor mu (okuma hatası).
- **Ödeme kırılımı** — nakit + kart + yemek kartı toplamı ciroya eşit mi
  (eksik okunan ödeme satırı). Tolerans 1,00 TL: yazarkasa kuruş yuvarlıyor.

Tutmayan hesap **uyarılır, sayı değiştirilmez**. Panel düzeltmesindeki ve
maliyet motorundaki aynı kural.

Ciro ya da tarih okunamadıysa rapor **onaya gönderilemez** (`needs_information`);
yönetici neyi onayladığını bilmeden onaylamamalı.

Aynı güne ikinci rapor **engellenmiyor**, şüphe olarak bildiriliyor: iki
yazarkasası olan işletme aynı gün iki Z raporu basar ve kısıt ikinci kasayı
sisteme sokulamaz hâle getirirdi.

### Panelde: Gelirler sekmesi + Özet'te brüt kâr

| Yer | Ne |
|---|---|
| Özet · "Ciro ve brüt kâr" | ay başından bugüne ciro, gider/ciro oranı, brüt kâr, ortalama fiş |
| Gelirler sekmesi | dönemsel ciro özeti, gün gün ciro grafiği, rapor tablosu |
| Veri sağlığı | "N günün gün sonu raporu girilmemiş" |

**Ciro yoksa hiçbir sayı üretilmiyor.** "0 TL ciro, −26.076 TL brüt zarar"
teknik olarak doğru ama işletmeyi tam gider kadar zararda gösterir; ciro
*bilinmiyor* olmakla *sıfır* olmak aynı şey değil. Kart o durumda sayı yerine
gerekçe yazıyor ve **payload'da tutarlar `null` gidiyor**, sıfır değil — arayüz
gizlese bile veriyi okuyan (duman testi, ileride bir export) yanlış sayıyı
görmesin.

Aynı sebeple: fiş sayısı okunmamışsa ortalama sepet **üretilmiyor** (sıfır
değil), ve ödeme kırılımında hiç okunmamış tür listelenmiyor.

**Eksik gün sayımı ilk gelir kaydından başlıyor.** Sistem gelir toplamaya bir
tarihte başladı; öncesine "girilmemiş" demek o gün hiç satış yapılmadığı değil
*verinin olmadığı* anlamına gelir — "Son 6 ay" grafiğinde boş ayı sıfırla
doldurmama kuralının aynısı. Hiç gelir kaydı yoksa liste boş: özelliği yeni
kullanmaya başlayana "30 gün eksik" yazmak, kullanılmamış bir modülü hata gibi
göstermek olurdu. Bugün de sayılmıyor (gün kapanmadı, rapor da basılmadı).

Not: **kâr yeşil, gider kırmızı.** Palet gidere göre kurulu (`--series-8`
kırmızı = harcama arttı); kârda işaret ters olduğu için değişkenler bilerek
takas ediliyor. Aynı değişkeni kopyalamak kârı kırmızı gösteriyordu.

### Akşam hatırlatması

`INCOME_REMINDER_HOUR` (varsayılan 23:30) saatinde bot yönetici/adminlere
"bugünün Z raporu girilmedi" yazıyor. Üç kural:

- **Önce veriye bakar.** O gün için kayıt varsa hiç mesaj atmaz. Girdiği hâlde
  hatırlatma alan kullanıcı bildirimleri kapatır, sonra gerçekten gerekli olanı
  da görmez.
- **Geçmiş günü kovalamaz.** Yalnızca içinde bulunulan günü sorar; "3 gün önce
  girmediniz" hatırlatma değil suçlama. Eksik günler panelde duruyor.
- **Bozuk saat değerinde kapalı kalır**, varsayılana düşmez: yanlış saatte
  hatırlatmak hiç hatırlatmamaktan kötü.

Yeni bağımlılık **eklenmedi**. APScheduler ya da PTB JobQueue tek bir günlük
tetik için fazla; `lifespan` içinde günde bir uyanan bir asyncio görevi aynı işi
yapıyor (`services/reminder.py`). Bu kod tabanı oturum imzasını bile stdlib ile
yapıyor.

```bash
python scripts/seed_income_demo.py        # paneli görmek için örnek Z raporları
python scripts/seed_income_demo.py --sil  # geri al (uydurma ciro DB'de kalmasın)
```

## Google Sheets canlı senkron (opsiyonel)

Açıkken her onaylanan gider tabloya satır olarak yazılır; reddedilen ya da
onaydan çıkan kayıt tablodan silinir. Sütun düzeni Excel'deki "Giderler"
sayfasıyla aynıdır.

**Doğruluk kaynağı DB'dir, tablo bir yansımadır.** Satırlar "Fiş No"
sütunundan bulunup güncellenir (upsert), bu yüzden aynı fişin iki kez
senkronlanması ikinci satır açmaz. Tablo elle bozulursa `/senkronize` onu
veritabanından baştan kurar.

### Kurulum

1. [Google Cloud Console](https://console.cloud.google.com/) → yeni proje aç.
2. **APIs & Services → Library** → *Google Sheets API*'yi etkinleştir.
3. **APIs & Services → Credentials → Create credentials → Service account**.
   Oluştur, sonra **Keys → Add key → JSON** ile anahtarı indir.
4. İndirilen dosyayı proje köküne `google-credentials.json` adıyla koy.
   (`.gitignore`'da — repoya girmez.)
5. Google Drive'da bir tablo oluştur. Servis hesabının e-postasını
   (JSON içindeki `client_email`, `...@...iam.gserviceaccount.com`) tabloya
   **Düzenleyen** olarak paylaş — bu adım atlanırsa bot tabloyu göremez.
6. Tablo URL'sinden kimliği al:
   `https://docs.google.com/spreadsheets/d/`**`BU_KISIM`**`/edit`
7. `.env`'i doldur:

```env
GOOGLE_SHEETS_ENABLED=true
GOOGLE_CREDENTIALS_FILE=./google-credentials.json
GOOGLE_SPREADSHEET_ID=BU_KISIM
GOOGLE_WORKSHEET_NAME=Giderler
```

8. Botu yeniden başlat, Telegram'dan `/tablo` yaz — bağlantı kuruluysa tablo
   adını ve linkini döner. Ardından `/senkronize` ile mevcut onaylı kayıtları
   tabloya aktar.

### Komutlar (yönetici/admin)

| Komut | Yetki | İş |
|---|---|---|
| `/rapor` | yönetici+ | Dönem seç, özet + Excel al |
| `/muhasebe` | yönetici+ | Ay seç, muhasebeciye gidecek PDF + Excel paketi al |
| `/gunsonu` | personel+ | Gün sonu (Z) raporu gönder — ciro kaydı |
| `/iptal` | personel+ | Bekleyen gün sonu işaretini temizle |
| `/tedarikci` | yönetici+ | Karar bekleyen tedarikçi sorularını listele |
| `/recete` | yönetici+ | Tabak/kokteyl porsiyon maliyetleri |
| `/receteekle` | yönetici+ | Metinden reçete gir veya güncelle |
| `/tablo` | yönetici+ | Sheets bağlantısını doğrula, linki al |
| `/senkronize` | yönetici+ | Tabloyu DB'den baştan kur |
| `/temizle` | **yalnızca admin** | Tüm kayıtları sil (geri alınamaz) |

## Arşivle ve temizle (panel, yalnızca admin)

Ay başında defteri sıfırlamak için. Giderler sekmesinin altındaki kart:
tarih seçilir, düğmeye basılır — belgeler ZIP olarak arşivlenir, kayıtlar
veritabanından silinir.

**İkinci bir "emin misiniz?" sorusu yok.** Kullanıcı temizle dediğinde
temizleniyor. Güvence soruda değil **sırada**:

```
arşiv üret → diske yaz → doğrula (boyut + ZIP bütünlüğü) → ancak sonra sil
```

Bu adımların herhangi biri patlarsa istisna yukarı çıkar ve **hiçbir kayıt
silinmemiş olur**. Ters sıra tek bir disk hatasında kayıtları geri dönüşsüz
kaybettirirdi. Nöbetçi test:
`test_archive.py::test_nothing_is_deleted_when_archive_cannot_be_written`.

Sorunun yerine kartta **silinecek kayıtların tamamı listeli** duruyor — fiş no,
tarih, tedarikçi, tutar, durum, belgesi var mı. Soru bilgi vermez, liste verir.

### Arşivin içeriği

| Yol | Ne |
|---|---|
| `belgeler/fis-0002_2026-07-24_Gurmar_Urla_136….jpg` | belgelerin **orijinal** dosyaları |
| `kayitlar.xlsx` | silinen her kayıt: durumu ve arşivdeki dosya adı (Giderler + Gelirler) |
| `ARSIV.txt` | ne zaman, kim, hangi kesme tarihi, kaç kayıt, toplamlar |

Biçim bilerek ZIP + orijinal dosyalar, muhasebe paketindeki gibi birleştirilmiş
PDF değil: bu bir **teslim değil yedek**. Orijinal bozulmadan durmalı ki
gerektiğinde yeniden yüklenebilsin. `zipfile` stdlib — yeni bağımlılık yok.

Arşivler `storage/arsiv/` altında kalıyor ve kartın altından indirilebiliyor.
Tarayıcı indirmeyi kaçırsa bile veri kaybı yok; dosya sunucuda.

### Kapsam kuralları

- **Kesme tarihi dışlayıcı:** 1 Eylül seçilince 31 Ağustos gider, 1 Eylül kalır.
- **Her durum gider**, yalnızca onaylılar değil: amaç defteri sıfırlamak, ekranda
  görünmeyen ama veritabanını dolduran taslak/reddedilen kayıtları bırakmak
  "temizlendi" demeyi yanlış kılardı.
- **Ekranda gösterilen tutar yalnızca onaylı** olan: bekleyen/reddedilen kayıtlar
  zaten raporlara girmiyordu, onları da sayan bir rakam "şu kadar gider
  siliniyor" derken olduğundan büyük görünürdü.
- **Etkin tarih üç kaynaktan**, bu sırayla: gider belge tarihi → gelir rapor
  tarihi → yükleme tarihi. Gider kaydı hiç oluşmamış belgeler (okunamayan fiş)
  de kapsamda.
- **Geçersiz tarih varsayılana düşmüyor**, hata veriyor: "1 Eylül" yazmak
  isteyip yanlış yazan biri için sessizce başka bir tarihi silmek, hata
  vermekten çok daha kötü.

### Silinen ve korunan

Silinen: fişler, gider/gelir kayıtları, satır kalemleri, diskteki belge
görüntüleri, Sheets satırları.

Korunan: personel, kategoriler, tedarikçiler, ürün kartları, reçeteler ve
**denetim kaydı**. `audit_log`'un varlık sebebi değiştirilemez geçmiş tutmak;
onu da silen bir temizlik kendi izini yok ederdi. Satırların `receipt_id`'si
NULL'lanıyor (olmayan fişe FK kalmasın) ve temizliğin kendisi `purge_scoped`
olarak audit'e yazılıyor.

Dosyalar **DB commit'inden sonra** siliniyor: veritabanı işlemi patlarsa
görüntüler yerinde kalır, tersi telafi edilemez.

### Gerçek veride prova (2026-08-31)

Veritabanının kopyası üzerinde, 1 Ağustos kesme tarihiyle: 12 kayıt arşivlendi
ve silindi, 12 belge dosyası ZIP'e girdi (1,6 MB), fiş sayısı 15 → 3, satır
kalemi 49 → 10, kalan kayıtlar Ağustos'un üç fişi.

## Tüm kayıtları silme (`/temizle`)

Test verisini temizlemek için. **Yalnızca admin** çalıştırabilir; yönetici rolü
yetmez.

İki adımlı: komut önce ne silineceğini sayılarla gösterir, silme ancak
butona basılınca olur. Onay butonu, gösterildiği andaki fiş sayısını taşır —
sen onay beklerken personel yeni fiş yollarsa sayı tutmaz ve işlem iptal edilir.
Böylece onayladığından fazlası silinmez.

| Silinen | Korunan |
|---|---|
| Fişler (`receipts`) | Personel ve roller |
| Gider kayıtları (`expense_records`) | Kategoriler |
| Diskteki fiş görüntüleri | **Denetim kaydı (`audit_log`)** |
| Google Sheets satırları | |

Denetim kaydı bilerek korunuyor: varlık sebebi değiştirilemez geçmiş tutmak,
onu da silen bir komut kendi izini yok ederdi. Satırların `receipt_id` alanı
NULL'lanır (artık olmayan fişe FK kalmasın) ve silme işleminin kendisi
`purge_all` olarak audit'e yazılır — kim, ne zaman, kaç kayıt.

Görüntü dosyaları DB commit'inden **sonra** silinir: veritabanı işlemi
patlarsa görüntüler yerinde kalır, tersi telafi edilemez.

### Davranış notları

- Sheets hatası **onayı geçersiz kılmaz**. Kayıt DB'de kesinleşir, onay
  mesajına "tabloya yazılamadı" uyarısı eklenir; `/senkronize` ile toparlanır.
- gspread senkron çalışır; her çağrı `asyncio.to_thread` ile event loop
  dışına alınır, yoksa bot ağ isteği boyunca donar.
- Para alanları tabloya **sayı** olarak yazılır (Sheets toplayabilsin),
  tarihler ISO (`YYYY-MM-DD`) olarak — tablo dili ne olursa olsun doğru okunur.

## Şema değişiklikleri (Alembic)

Şema `Base.metadata.create_all` ile değil **Alembic revizyonlarıyla** yönetilir.
Fark kritikti: `create_all` yalnızca olmayan tabloyu oluşturur, mevcut tabloya
kolon eklemez — dört modül şemayı sürekli değiştirirken sessizce eksik kolonlu
bir veritabanı kaçınılmazdı.

```bash
python -m alembic revision --autogenerate -m "ne yaptigi"
python -m alembic upgrade head
python -m alembic current
```

Uygulama açılışta `db.init.upgrade_schema()` ile kendini `head`'e çeker
(ayrı thread'de: `migrations/env.py` kendi event loop'unu açıyor).

İki tuzak, ikisi de çözülü:

- **SQLite batch mode.** SQLite kolon eklerken tabloyu yeniden kurar ve
  **isimsiz kısıtı yeniden kuramaz**. Bu yüzden `models.NAMING_CONVENTION`
  var; kurulmadan önce "Constraint must have a name" hatası alınıyordu.
- **Sahte fark.** Autogenerate, isimlendirme kuralından önce oluşmuş isimsiz
  kısıtlar için "eksik" sanıp yeniden ekleme önerebiliyor. Üretilen revizyonu
  **uygulamadan önce okuyun**; gereksiz `create_unique_constraint` satırlarını
  silin.

## Tedarikçi kimliği

Aynı firma fişten fişe farklı yazılıyor ("MİGROS", "MACROCENTER (MIGROS
TICARET A.S.)", "Pietra Social Turizm" / "Tourism"). Artık her gider kaydı bir
`suppliers` satırına bağlanıyor ve rapor/panel **kimlikten** gruplanıyor.

Eşleştirme sırası (`services/supplier_registry.py`), kesinden belirsize:

| # | Anahtar | Sonuç |
|---|---|---|
| 1 | Vergi/TC no | otomatik eşleşir |
| 2 | Normalize ad | otomatik eşleşir |
| 3 | Bilinen yazım (alias) | otomatik eşleşir |
| 4 | Sıradan bağımsız anahtar | otomatik eşleşir |
| 5 | Bulanık benzerlik ≥ %80 | **yeni kayıt açılır, yöneticiye sorulur** |

5. adım bilerek otomatik değil: iki farklı firmayı tek cariye toplamak sessizce
yanlış bakiye üretir, aynı firmayı ikiye bölmek yalnızca raporda iki satır
gösterir. Karar Telegram'da, onay mesajındaki "🔗 Aynı firma / 🔀 Ayrı firma"
düğmeleriyle veriliyor; reddedilen çift bir daha sorulmaz.

Normalizasyon (`services/supplier.py`) Türkçe karakterleri ASCII'ye katlar
(termal yazıcılar Türkçe basmıyor, OCR İ/I'yı karıştırıyor) ve **yalnızca
hukuki biçim** eklerini atar (A.Ş., Ltd., Şti., "ve"). "GIDA", "TURİZM" gibi
faaliyet sözcükleri korunur — onları da atmak "X İnşaat" ile "X Turizm"i aynı
firma yapardı.

Birleşen tedarikçi satırı **silinmez**, `merged_into_id` ile hedefi gösterir:
öneri kayıtları ona FK ile bağlı ve denetim geçmişinin hangi kayıttan
birleşildiğini koruması gerekiyor. Çözümleme bu işaretçiyi izler.

```bash
python scripts/supplier_preview.py          # normalize hâli + şüpheli çiftler
python scripts/backfill_suppliers.py        # eski kayıtları bağla (kuru)
python scripts/backfill_suppliers.py --uygula
```

## Ürün kartı ve fiyat geçmişi

Fiş satırları baştan beri okunuyordu ama yalnızca `receipts.raw_extraction`
JSON'ında duruyordu. Artık `line_items` tablosunda: miktar temel birime
(`kg` / `lt` / `adet`) çevrilir, birim fiyat `tutar / miktar` ile türetilir
(fişlerin çoğunda birim fiyat basılı değil).

- **Birim normalizasyonu** `services/units.py` — deterministik, LLM'e
  bırakılmaz. Bir birim hatası tabak maliyetini 1000 katına çıkarır.
  Tanınmayan birimde `None` döner; uydurulmaz.
- **Ürün eşleştirmede bulanıklık YOK** (`services/product.py`). Tedarikçiden
  farkı bu: ürün adlarını ayıran şey küçük bir token oluyor — "SUT 1L" /
  "SUT 500ML", "TAM YAGLI" / "YARIM YAGLI". %90 benzerlik normaldir ve
  birleştirmek maliyeti sessizce yanlışlar. Emin olunmayan yeni kart açar.
- **Fiyat** `services/pricing.py` — dönemin **miktar ağırlıklı** ortalaması
  (toplam harcama / toplam miktar). Basit ortalama 0,2 kg'lık alışla 50 kg'lık
  alışı eşit sayardı. Dönemde alış yoksa en son alışa düşer ve `donem_disi`
  olarak işaretlenir; arayüz bunu göstermek zorunda.

### Fiyat havuzu: tek tanım, yalnızca onaylı belgeler

Fiyatla ilgili her hesap — dönem ortalaması, son alış, fiyat alarmı, reçete
maliyeti, menü kârlılığı — `pricing.priced_filters()` üzerinden geçer.
**Geçerli fiyat satırının tek tanımı orada.** İkinci bir kopya çıkarsa iki
ekran farklı sayı gösterir; nitekim `recipe._vat_context` bir süre kendi
koşulunu kullanıyordu ve fiyatı onaylı belgeden alıp KDV tabanını reddedilmiş
belgeden okuyabiliyordu.

Havuza yalnızca **onaylanmış** (`approved`) belgenin satırı girer. Bekleyen,
reddedilen, okunamayan ya da taslak belge fiyat geçmişine girmez — onaylanmamış
bir belge "bu ürüne şu parayı ödedim"in kanıtı değil. Bunun bedeli bazı
ürünlerin "yeterli veri yok"a düşmesi; karar (İsmet, 2026-08-28) bu bedeli
kabul ediyor: yanlış veriyle fiyat göstermek, veri olmadığını göstermekten
kötü.

Aynı kural "o tarihte ne aldım" sorusunda da geçerli (`purchases_on_date`):
onaylanmamış bir fişteki satır henüz bir alış değil.

**Bu filtre mükerrer kopyaları çözmez.** Birebir kopyalar hâlâ aynı belgeyi
iki kez sayıyor; ölçümü `scripts/price_pool_audit.py` veriyor.

```bash
python scripts/price_pool_audit.py               # havuz denetimi (salt okuma)
python scripts/backfill_line_items.py            # kuru
python scripts/backfill_line_items.py --uygula
python scripts/dump_prices.py all                # fiyat listesi
```

## Reçete ve tabak/alkol maliyeti

Reçete Telegram'dan metin olarak girilir (`/receteekle`), maliyet ürün
kartlarının dönem fiyatından hesaplanır:

```
/receteekle
Menemen | 4 porsiyon | menü 180
yumurta | 6 adet
domates | 400 gr | fire 10
yeşil biber | 150 gr
```

- İlk satır başlık; `tip: kokteyl` / `tip: hazırlık` türü değiştirir.
- `fire 10` zayiat yüzdesi (kabuk, kayıp) — maliyeti %10 artırır.
- `menü 180` satış fiyatı; food cost yüzdesi bundan çıkar.
- Aynı adı yeniden göndermek reçeteyi **günceller**.
- `/recete` bütün porsiyon maliyetlerini listeler.

Hesap: `satır = miktar × birim fiyat × (1 + fire%)`, porsiyon maliyeti bunların
toplamının porsiyon sayısına bölümü.

**Alkol maliyeti ayrı bir mekanizma değil:** şişe litre fiyatından geliyor.
70 cl'lik 700 TL'lik cin → 1.000 TL/lt; 30 ml servis → 30 TL. Birim dönüşümü
(`services/units.py`) bunu hallediyor.

### Tasarımın tek kuralı: sessiz sıfır yok

Bir malzemenin fiyatı yoksa, birimi tutmuyorsa ya da ürün kartına
bağlanmamışsa maliyet **0 TL diye görünmez**; o satır işaretlenir ve reçete
"eksik" sayılır. Eksik maliyetli reçetede porsiyon tutarı ve food cost yüzdesi
**hiç gösterilmez**. Gerekçe: eksik olduğu bilinen bir maliyet düzeltilir,
eksik olduğu bilinmeyen bir maliyetle menü fiyatı belirlenir.

Yakalanan durumlar: ürün kartına bağlanmamış malzeme · o üründen hiç alış yok ·
reçete kg diyor alışlar adet cinsinden · alış belgesinde KDV tabanı
belirlenemedi · alt reçetenin kendi maliyeti eksik · döngüsel alt reçete.

### KDV: iki görünüm birden

Karar (2026-08-04) her iki maliyetin de gösterilmesiydi. Bunun için satır
fiyatlarının KDV dahil mi hariç mi olduğunu bilmek gerekiyor ve bu **fişten
fişe değişiyor**:

| Belge | Satırlar toplamı | Sonuç |
|---|---|---|
| ÖKC fişi (Migros) | genel toplama eşit | KDV **dahil** |
| e-Fatura (META) | ara toplama eşit | KDV **hariç** |

Tahmin etmiyoruz: `services/line_items.detect_vat_basis` satır toplamını iki
belge toplamıyla karşılaştırıp hangisine yakınsa onu seçiyor, eşit uzaklıkta
ise `None` bırakıyor. Oran da belgeden geliyor (KDV / ara toplam).

### Menü fiyatı KDV dahil, food cost aynı tabanda

Karar (İsmet, 2026-08-28): `recipes.menu_price` **müşterinin gördüğü fiyat**,
yani KDV dahil. Maliyet ise KDV hariç hesaplanıyor. İkisini doğrudan bölmek
food cost'u satış KDV'si kadar (%10–20) **olduğundan iyi** gösterir ve menü
fiyatı bu iyimser sayıya göre konur. Bu yüzden tabanlar hiç karıştırılmıyor:

```
food cost (hariç) = KDV hariç porsiyon maliyeti / KDV hariç menü fiyatı
food cost (dahil) = KDV dahil porsiyon maliyeti / KDV dahil menü fiyatı
```

Alış KDV oranı (belgeden **ölçülüyor**) ile satış KDV oranı aynı olmadığı için
iki yüzde farklı çıkar. İkisi de doğru; ekran hangisini gösterdiğini **yazmak
zorunda**. Panelde ve Telegram'da etiket bu yüzden "food cost · hariç / hariç"
biçiminde.

**Satış KDV oranı reçete bazında.** Tek global oran yetmiyor: yiyecek-içecek
hizmetiyle alkollü içeceğin satış KDV'si aynı değil, sistemde hem tabak hem
kokteyl reçetesi var. Sıra: `recipes.menu_vat_rate` (doluysa) → reçete türünün
`.env` varsayılanı (`MENU_VAT_RATE_DISH`, `MENU_VAT_RATE_COCKTAIL`). Hiçbir
oran koda gömülü değil.

**Menü fiyatı önerisi** (`suggested_price_incl`) karşılaştırılabilir tabanda
hesaplanıp müşteriye gösterilecek biçime çevriliyor: `KDV hariç maliyet /
hedef food cost`, sonra `× (1 + satış KDV)`. Hedef `TARGET_FOOD_COST_PERCENT`
(varsayılan %30). Eksik maliyetli reçetede öneri **üretilmez** — yarım
maliyetten fiyat önerisi, sessiz sıfırın menü fiyatına sızması olurdu.

### Alt reçeteler

Bir sos beş tabakta kullanılıyorsa ayrı reçete olarak girilir
(`tip: hazırlık`) ve üst reçetede malzeme gibi anılır. Çıktı miktarı
(`2,5 lt`) yazılırsa birim maliyet ondan, yazılmazsa porsiyon maliyetinden
hesaplanır. Döngü (A→B→A) yakalanıyor ve reçeteyi eksik yapıyor.

```bash
python scripts/demo_recipe.py            # mevcut ürünlerle örnek reçete
python scripts/demo_recipe.py --temizle  # örnekleri sil
```

## Web paneli (`/panel`)

Rapor **ve** çalışma ekranı. Raporlanan sayılar Telegram'daki `/rapor` ile
**aynı** veriden (`services/report.py`) gelir, kendi sorgusu yoktur. İki yerde
iki farklı toplam çıkması bu yüzden mümkün değil.

Beş sekme. Açılış sekmesi **Özet** dönemsiz; kalanlar ortak dönem filtresini
paylaşır.

- **Özet** — yönetici dashboard'u: KPI şeridi + aksiyon merkezi. Aşağıya bkz.
- **Giderler** — hero toplam, dört stat tile (kayıt / ara toplam / KDV / fiş
  başına ortalama), aya göre kolon grafiği, ilk 8 tedarikçi yatay çubuk, ödeme
  şekli yığın çubuk + legend, kategori ve kayıt tabloları.
- **Tedarikçiler** — kimliğe bağlı tedarikçi listesi (vergi no, bilinen yazım
  sayısı, dönem harcaması) ve karar bekleyen birleştirme soruları.
- **Ürünler** — harcamaya göre ilk 10 ürün ve birim fiyat tablosu (dönem
  ortalaması, alış sayısı, son alış tarihi, "dönem dışı fiyat" işareti).
- **Reçeteler** — porsiyon maliyeti (KDV hariç/dahil), menü fiyatı iki tabanda,
  food cost ve eksik satırların gerekçeleri.

Cari sekmesi kabukta duruyor, modülü geldiğinde açılacak. Her sekme
`/panel/api/<sekme>` altından kendi verisini çeker; yeni modül eklemek
`panel.js`'teki `TABS` haritasına bir satır.

### Özet sekmesi: işletme kontrol merkezi

Üç soruya bakılır bakılmaz cevap veriyor: bugün ne harcandı, bu ay ne harcandı,
**benim müdahale etmem gereken ne var.**

**Dönem seçicisine bilerek bağlı değil** ve sekme açıkken filtre çubuğu
gizleniyor. KPI'lar mutlak (bugün / bu ay / geçen ayın aynı gün aralığı),
aksiyon listesi de dönemden bağımsız: "bu ay" seçiliyken geçen ayın bekleyen
fişini gizlemek, ona bir daha kimsenin bakmaması demek.

**Karşılaştırma kısmi ay hizalı.** Ayın 12'sindeyken "bu ay 26.000 TL, geçen ay
180.000 TL" demek 12 günü 31 güne kıyaslar ve her ay başı işletme çöküyormuş
gibi gösterir. Kıyas bu yüzden **aynı gün aralığı** üzerinden: 1–12 Ağustos ile
1–12 Temmuz (`report.month_to_date_comparison`).

İki kenar durum ayrıca ele alınıyor:

- **Geçen ay daha kısaysa** (31 Mart ↔ 28 Şubat) kıyas penceresi kısa olanla
  sınırlanır ve bu ekranda **yazılır**. "Bu ay" KPI'sı kırpılmaz — o gerçek
  aylık toplam; kırpılan yalnızca yüzdenin tabanı.
- **Geçen ay hiç kayıt yoksa** yüzde **gösterilmez** (`change_percent` None
  döner). Sıfırdan artışın yüzdesi yoktur; "+%100" uydurmak olurdu.

Yön hem renkle hem **sözcükle** veriliyor ("+%12,4 artış"): renk tek kanal
olamaz.

### Dikkat gerekenler (aksiyon merkezi)

Müdahale gereken her şey tek listede, en pahalı gecikme üstte — onay bekleyen
bir fiş para akışını durdurur, eşleşmemiş bir reçete malzemesi yalnızca maliyeti
eksik bırakır.

| Kova | Kaynak |
|---|---|
| fiş onay bekliyor | `pending_approval` + ödeme şekli dolu |
| fişte ödeme şekli eksik | onaylanamaz durumda |
| fişte mükerrer şüphesi var | `duplicate_suspected` |
| belge okunamadı | `processing_failed` + `quality_check_failed` |
| fişin tutarı ya da tarihi okunamadı | gider kaydında boş kritik alan |
| belgede düşük güvenli alan var | `field_confidence < 0,70` |
| tedarikçi birleştirme kararı bekliyor | `supplier_merge_suggestions` |
| reçete malzemesi ürün kartına bağlanmadı | `recipe_items.product_id` boş |
| reçetenin maliyeti hesaplanamıyor | maliyet motoru "eksik" dedi |

**Kovalar bölümleme değil, mercek.** Ödeme şekli eksik bir fiş aynı zamanda
tutarı okunamamış olabilir; iki kovada da görünür. Bu yüzden KPI'daki
"problemli belge" sayısı kovaların **toplamı değil, tekil fiş sayısı** — yoksa
aynı fiş üç kez sayılıp olduğundan büyük bir yığın gösterirdi.

Satıra tıklanınca ilgili kayda inilir: fiş kovalarında Giderler sekmesine geçip
kuyruk o kovaya **daralır** (tek fiş varsa doğrudan belge açılır), diğerlerinde
ilgili sekmeye geçilir. Daraltma görünür ve tek tıkla geri alınabilir —
gizli bir filtre "başka bekleyen iş yok" yanılgısı üretir.

Sıfır olan kova listelenmez; hiçbiri yoksa "Bekleyen iş yok" yazar. Boş durum
bir veri eksikliği değil, başarı bildirimi.

### Özet'teki diğer kartlar

**Değişim nereden geldi.** "+%12,4" tek başına eyleme dönüşmüyor; kırılım
dönüşüyor: *"Et ve tavuk +8.400 TL"*. Kategori ve tedarikçi farkları aynı iki
rapordan hesaplanıyor, ek sorgu yok. Sıralama farkın **büyüklüğüne** göre
(işaretine değil) — en büyük düşüş de en büyük artış kadar bilgi taşır.
Sıfırdan yüzde üretmek yerine sözcük kullanılıyor: `yeni` / `kayboldu`. İlk beş
kalemden sonrası katlanıyor ama toplamı yazılıyor (sessiz kesme yok).

**Veresiye alımlar.** Ağustos'un %98'i veresiye ve bu görünmüyordu. Kart
tedarikçi kırılımıyla veriliyor ki **kâğıt defterle karşılaştırılabilsin**.
**Bakiye değil:** ödemeler sistemde hiçbir yere girilmiyor, dolayısıyla
elimizde yalnızca veresiye *alım* toplamı var. Uyarı metni sunucudan geliyor
(`_credit_block`), böylece ekranda "borç" yazma riski kaynağında kesiliyor.
Cari defteri geldiğinde kart yerinde kalır, yanına ödenen/kalan gelir.

**Son 6 ay.** Kayıt bulunmayan ay **sıfırla doldurulmuyor**: sistem Temmuz
2026'da veri toplamaya başladı, öncesine 0 TL yazmak "o ay hiç harcama
yapılmadı" demek olurdu — doğrusu "o ayın verisi yok". Kaç ayda kayıt olduğu
grafiğin altında yazıyor.

**Veri sağlığı.** Panel doğru hesaplasa da altındaki veri eksikse sonuç yanlış
olur ve hiçbir uyarı çıkmaz; "sessiz sıfır yok" kuralının dashboard karşılığı
bu kart (`services/health.py`). Üç ölçüm: kategorisiz onaylı kayıt, mükerrer
şüpheli fiş (harcama toplamındaki payıyla), fiyatı hiç olmayan ürün kartı.
Mükerrer tanımı `scripts/price_pool_audit.py` ile **aynı yerden** geliyor —
iki farklı tanım, iki farklı sayı demek.

Yükleme hatası artık sekmeden bağımsız bir şeritte gösteriliyor: eskiden
Giderler sekmesinin hero satırına yazılıyordu ve başka sekmedeyken hiç
görünmüyordu.

Tasarım kararları:

- **Her grafiğin tablo ikizi var** (kart başındaki Grafik/Tablo düğmesi). Hiçbir
  değer yalnızca tooltip'te ya da yalnızca renkte durmuyor.
- **Renk varlığa sabit.** Ödeme yöntemi → renk eşlemesi `web/api.py`
  `PAYMENT_SLOTS`'ta duruyor; dönem değişip sıralama değişse de Nakit'in rengi
  değişmez. `test_panel.py` bu eşlemenin `report.PAYMENT_TR` ile ayrışmasını
  yakalar.
- **Tedarikçi çubukları tek renk.** Uzunluk zaten büyüklüğü söylüyor; rengi de
  büyüklüğe bağlamak tek boş kanalı harcardı.
- Açık/koyu tema ayrı ayrı seçildi (otomatik ters çevirme değil). Palet iki modda
  da renk körlüğü ayrımı için doğrulandı.
- Dış JS/CSS kütüphanesi yok; grafikler elle çiziliyor. Panel sayfası kendi
  kaynakları dışında hiçbir şey yüklemez (CSP `default-src 'none'`).

### Fiş detayı, onay ve düzeltme

Panel artık salt okuma değil. Giderler sekmesinde iki giriş noktası var:

- **Karar bekleyenler kartı** (en üstte, yalnızca dolu olduğunda görünür).
  Onay bekleyen, bilgi bekleyen, mükerrer şüpheli ve okunamayan fişler burada.
  **Dönem filtresine bilerek bağlı değil:** "bu ay" seçiliyken geçen ayın
  bekleyen fişi gizlenirse ona bir daha kimse bakmaz.
- **Kayıtlar tablosunda satıra tıklamak** (klavyeyle de: satır odaklanır,
  Enter açar).

İkisi de aynı **yan paneli** açar: solda belgenin özgün görüntüsü, sağda okunan
alanlar. Alanların hepsi düzeltilebilir — tedarikçi, belge no, tarih, belge
tipi, kategori, ödeme şekli, ara toplam, KDV, genel toplam.

- **Kategori burada atanır.** Daha önce hiçbir yerde atanmadığı için raporda
  her satır "(atanmadı)" görünüyordu; veri ancak bu ekranla oluşmaya başlar.
- **Modelin düşük güven verdiği alanlar işaretlenir** ("şüpheli" rozeti).
  Eşik, fallback modelini tetikleyen eşikle aynı (0.70): orada "yeniden oku"
  diyorsak burada "gözle kontrol et" demeliyiz.
- **Onay/ret yalnızca yan panelde**, belgenin görüntüsünün yanında. Listeden
  tek tıkla onay, belgeye bakmadan onaylamayı kolaylaştırırdı; bu sistemin tek
  amacı ise belgeye bakılması.
- Onay/ret Telegram'daki butonlarla **birebir aynı** sonucu doğurur: aynı
  servis çağrısı, aynı Google Sheets senkronu, personele aynı bildirim.
- Ödeme şekli seçilmemiş fiş onaylanamaz (409) — kuyrukta sebebi yazar.

**Tutar yazımı.** Form alanı `parse_form_money` ile okunur, fişten okunan
serbest metni ayrıştıran `normalize.parse_money` ile **değil**. Kural katı ve
TR yazımına göre: `1.234,56` → 1234,56 · `1234.56` → 1234,56 · `1.234` → 1234.
Okunamayan girdi sessizce sıfırlanmaz, hata döner.

**Toplamlar tutmuyorsa düzeltilmez, söylenir.** Ara toplam + KDV ≠ genel toplam
olduğunda uyarı gösterilir ama girilen sayı korunur: belgeye bakan kişinin
yazdığı değer bizim aritmetiğimizden yetkilidir.

**Denetim kaydı.** Yalnızca gerçekten değişen alanlar `audit_log`'a yazılır
(`action="edit_fields"`, `source="panel"`), eski→yeni değeriyle. Her kaydetmede
tüm alanları loglamak denetim kaydını okunmaz yapardı. Geçmiş yan panelin
altında okunabilir biçimde listelenir (`Kategori: — → Market`, teknik alan adı
ve id değil).

**Fiş görselleri** statik olarak servis edilmez; tek yol `/panel/fis/{id}/gorsel`
ve oturum şarttır. Yol veritabanından gelse de `STORAGE_DIR` kökünün altında
olduğu ayrıca doğrulanır.

**Yetki her istekte yeniden doğrulanır.** Çerez 12 saat geçerli; bu sürede kişi
pasife alınmış ya da rolü düşürülmüş olabilir. "Kim" sorusunun cevabı çerezde,
"hâlâ yetkili mi" sorusununki veritabanında (`_acting_personnel`).

### Giriş ve yetki

Panele **yalnızca yönetici ve işletme sahibi** girer; personel giremez. Yetki
`personnel` tablosundan okunur — panelin ayrı kullanıcı/şifre deposu yoktur,
yoksa aynı yetki iki yerde tutulup biri güncellenmeden kalırdı.

Prod girişi **Telegram Login Widget** ile:

1. `.env`: `PANEL_BASE_URL=https://alan-adiniz`, `TELEGRAM_BOT_USERNAME=botunuz`
   (@ olmadan), `PANEL_SESSION_SECRET=<uzun rastgele değer>`.
2. BotFather → `/setdomain` → alan adını bota tanıt. **Bu adım atlanırsa widget
   çalışmaz.**
3. `https://alan-adiniz/panel` → Telegram ile giriş.

Oturum, HttpOnly + SameSite=Lax, HTTPS'te Secure imzalı çerezde tutulur
(`PANEL_SESSION_HOURS`, varsayılan 12 saat). İmza stdlib HMAC-SHA256 ile
üretilir; ek bağımlılık yok.

**Lokal geliştirme:** `PANEL_DEV_PASSWORD` doldurulursa şifreyle giriş açılır
(Telegram alan adı gerekmez) ve oturum ilk aktif admin adına kurulur. Yayına
almadan önce **boşaltılmalı** — dolu bırakılırsa açılışta uyarı loglanır.

### Duman testi

```bash
python scripts/smoke_panel.py     # HTTP yüzeyi + JSON şekli + giriş akışı
python scripts/dump_summary.py all    # panelin gördüğü veriyi terminale bas
python scripts/shot_panel.py      # gerçek tarayıcıda aç, ekran görüntüsü + hata raporu
```

`shot_panel.py` (Playwright, `pip install playwright && playwright install
chromium`) sunucu testlerinin göremediği katmanı kapatır: JSON doğru gitse de
JS onu render ederken patlayabilir ve geriye boş bir kutu kalır. Script paneli
açar, fiş detayını tıklar, `scripts/_shots/` altına görüntü yazar ve şunları
rapor eder — JS hataları, 4xx/5xx istekler, boş kalan yan panel, kabından taşan
elemanlar.

> **Neden gerekti:** `.drawer { display: flex }` kuralı tarayıcının
> `[hidden] { display: none }` kuralını ezdiği için yan panel `hidden`
> yazmasına rağmen sayfanın sağ yarısını kaplıyor ve tıklamaları yutuyordu.
> Sunucu tarafı tamamen sağlıklıydı; hata yalnızca tarayıcıda görünüyordu.
> Kural artık `[hidden] { display: none !important }` ile bir kez sabitlendi.

## İki işletme: HAZ + Pietra (ayrı kurulum)

**Karar: multi-tenant refactor DEĞİL, ayrı kurulum.** Her işletme kendi
konteyneri, kendi veritabanı ve kendi Telegram botuyla çalışıyor; paylaşılan
tek şey kod imajı.

Gerekçe kod miktarı değil. Multi-tenant için ~10 tabloya `business_id` ve 14
servis modülündeki her sorguya filtre eklenirdi; asıl risk şu: **bir sorguda
filtre unutulursa iki işletmenin verisi sessizce karışır** ve 356 testin hiçbiri
bunu yakalamaz, çünkü hepsi tek işletme varsayıyor. Ayrı kurulumda o hata yapı
gereği imkânsız.

Bedeli bilinçli: **birleşik görünüm yok.** "İki işletmede toplam ne harcadım"
panelde cevaplanmıyor, tedarikçi/ürün kartları paylaşılmıyor, aynı menü varsa
reçete iki kez giriliyor. Şemalar birebir aynı kaldığı için birleşik rapor
sonradan bir okuma scripti (`UNION ALL`) olur — şema göçü gerekmez.

### Kodda ne değişti (neredeyse hiçbir şey)

Ayrılması gereken her şey zaten `.env`'den okunuyordu. Eklenen tek ayar
`BUSINESS_NAME`; onun dışında yapılan iş, kullanıcıya görünen 5 metinden gömülü
"HAZ" adını sökmek oldu:

| Yer | Öncesi | Sonrası |
|---|---|---|
| Panel başlığı ve giriş sayfası | `HAZ` | `{{BUSINESS}}` |
| Rapor dosya adı | `HAZ_giderler_…xlsx` | `Pietra_giderler_…xlsx` |
| Excel "Özet" sayfası başlığı | `HAZ Gider Raporu` | `Pietra · Gider Raporu` |
| FastAPI servis adı | sabit | ayardan |

`report.business_slug()` tek tanım (muhasebe paketi de onu kullanıyor) ve
Türkçe karakteri ASCII'ye katlıyor: `"Pietra Şişli/Bar"` → `Pietra_Sisli_Bar`.
Nöbetçi test `test_two_businesses.py` — biri tekrar "HAZ" gömerse **AST**
üzerinden yakalar (docstring ve yorumlar serbest).

### Kurulum

```bash
# 1) Env dosyaları
cp deploy/haz.env.example    deploy/haz.env
cp deploy/pietra.env.example deploy/pietra.env
#    ikisini de doldurun; hangi alanın neden AYRI olması gerektiği
#    dosyaların içinde satır satır yazıyor

# 2) Postgres şifresi — compose'un okuduğu kök .env
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
#    NOT: bu dosya compose'un env'i. Lokal geliştirmedeki uygulama .env'i ile
#    aynı ada sahip ama VPS'te yalnızca bu satır bulunur.

# 3) Alan adları + Caddy
$EDITOR deploy/Caddyfile        # haz.ALAN-ADINIZ / pietra.ALAN-ADINIZ + e-posta

# 4) Ayağa kaldır
docker compose up -d --build
docker compose logs -f app_haz
```

Sonra **BotFather'da her bot için ayrı `/setdomain`** (`haz.…` ve `pietra.…`).
Bu adım atlanırsa Telegram Login Widget çalışmaz ve panele girilemez.

### İzolasyonun üç sınırı

| Sınır | Nasıl | Neden yapı gereği güvenli |
|---|---|---|
| Telegram | iki ayrı bot token'ı | personel hangi bota atarsa o işletmeye yazılır |
| Veritabanı | aynı Postgres, ayrı veritabanı | sorguda filtre diye bir şey yok |
| Fiş görüntüleri | ayrı storage kökü | `/panel/fis/{id}/gorsel` kökü doğruluyor |

Doğrulama (Docker gerektirmez — uygulamayı iki ayrı süreç olarak çalıştırıp
verilerin karışmadığını ölçer):

```bash
python scripts/verify_split.py
```

**`.dockerignore` kritik.** İki işletme aynı imajı paylaşıyor; imaja gömülü bir
`.env`, HAZ'ın bot token'ını Pietra konteynerine de taşırdı. Dikkat edilen
nokta: `*.env` tek başına **yetmiyor**, Docker ignore desenleri dizin ayracını
geçmediği için `deploy/haz.env` eleniyor sanılıp imaja girebilirdi —
`deploy/*.env` ayrıca yazılmak zorunda.

### HAZ sıfırdan başlıyor (karar: İsmet, 2026-08-30)

Mevcut SQLite verisi (`haz.db`) Postgres'e taşınmıyor. Kaybolan: 15 fiş,
155 ürün kartı, 32 reçete. Reçeteler **elle girilmemişti** — menü Excel'inden
içe aktarılmıştı, yani geri gelmesi tek komut:

```bash
python scripts/import_menu.py "…/HAZ URLA MUTFAK MENÜ RECİPE1.xlsx"           # kuru
python scripts/import_menu.py "…/HAZ URLA MUTFAK MENÜ RECİPE1.xlsx" --uygula
```

Ürün kartları ve fiyat geçmişi ise yeni fişler onaylandıkça kendiliğinden
yeniden dolar (satır kalemleri fişten okunuyor).

### Postgres'e geçiş: neye güvenilebilir, neye güvenilemez

Şimdiye kadarki **her test SQLite'ta koştu**, prod ise Postgres. Bu asimetri
gerçek bir hataya yol açmıştı: `health.duplicate_groups` `group_concat` ve
`date()` kullanıyordu (ikisi de SQLite'a özgü) — veri sağlığı kartı lokalde
kusursuz, Postgres'te patlayacaktı.

`tests/test_dialect_portability.py` o boşluğu görünür tutuyor:

| Kontrol | Ne yakalar |
|---|---|
| `func.group_concat/strftime/date` taraması (AST) | lehçeye bağlı sorgu |
| migration'larda ham SQLite SQL | `PRAGMA`, `AUTOINCREMENT`, `INSERT OR …` |
| `add_column` + enum → `Enum.create(checkfirst=True)` | Postgres'te "type does not exist" |
| 14 tablonun Postgres DDL'ine derlenmesi | tip eşleme hatası |
| tarih kolonlarının `TIMESTAMP WITH TIME ZONE` çıkması | dönem sınırlarının kayması |

**Güvenilemeyecek şey:** bunlar dilbilgisi/derleme kontrolleri. Alembic zinciri
gerçek bir Postgres'te **baştan koşturulmadı** (Docker Desktop açılmadı). İlk
`docker compose up -d --build` sonrası `docker compose logs app_haz` ile
migration çıktısına bakılmalı. Gerçek güvence, Postgres konteynerinde de koşan
bir entegrasyon testi — CI kurulduğunda eklenecek.

### Modül bayrağı neden yok

İkinci işletmede reçete/ürün kullanılmasa bile `MODULES` gibi bir bayrağa gerek
kalmadı: boş modül **kendini gizliyor**. Aksiyon merkezinde sıfır olan kova
listelenmiyor, veri sağlığı kartında sıfır olan ölçüm çıkmıyor, Reçeteler
sekmesi "henüz reçete yok" diyor. Yani kapatılacak bir şey yok — yalnızca
kullanılmayan bir sekme duruyor. Bayrak, o sekmenin görünmesi rahatsız ederse
sonradan eklenir; şimdi eklemek kod borcu olurdu.

## Kurulum (lokal, polling modu)

```bash
cp .env.example .env
# .env içine TELEGRAM_BOT_TOKEN, ANTHROPIC_API_KEY, BOOTSTRAP_ADMIN_IDS gir

# Sadece Postgres'i Docker'da ayağa kaldır
docker compose up -d db

python -m venv .venv && source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# DATABASE_URL'yi localhost'a çevir (compose dışı):
#   postgresql+asyncpg://haz:haz@localhost:5432/haz_expense
uvicorn app.main:app --reload
```

`TELEGRAM_WEBHOOK_URL` boş olduğu için bot **polling** ile çalışır — lokal geliştirme
için public URL gerekmez.

## Kurulum (Docker, webhook modu)

> İki işletmeyi birlikte kaldırmak için yukarıdaki **"İki işletme"** bölümüne
> bakın; `docker-compose.yml` artık iki app servisi + Caddy içeriyor.

```bash
cp .env.example .env
# .env: TELEGRAM_WEBHOOK_URL=https://alan-adiniz  (public HTTPS)
docker compose up --build
```

## Sunucu boyutu ve bağımlılıklar

Ölçülen yük: iki uvicorn + Postgres + Caddy, günde birkaç fiş. **1 vCPU / 2 GB
yeter** (Hetzner CPX12) — asıl maliyet Anthropic API'sinde, sunucuda değil
(~$25/ay / 1000 fiş).

Küçük sunucu için yapılan üç şey:

1. **Bağımlılıklar ikiye ayrıldı.** `requirements.txt` yalnızca çalışma
   bağımlılıkları; `pytest`/`playwright` `requirements-dev.txt`e taşındı.
   `playwright` tek başına ~50 MB, tarayıcısıyla ~500 MB — hiç kullanılmayacak
   bir yükü her deploy'da ödemenin anlamı yok.
2. **Tek imaj, iki servis.** İki app servisi `image: haz-expense-agent:latest`
   etiketini paylaşıyor; ikinci build katman önbelleğinden saniyeler sürüyor.
   `build:` ikisinde de duruyor — yalnızca `image:` bırakmak compose'u imajı
   registry'den çekmeye zorluyor ve yerel imaj bulunamıyor.
3. **Postgres kısıldı** (`max_connections=40`, `shared_buffers=96MB`): iki
   uygulama toplam ~10 bağlantı açıyor, varsayılan 100 bağlantı için ayrılan
   bellek bu makinede israf.

Dikkat edilecek tek nokta **muhasebe paketi**: `archive`/`bookkeeping` ZIP ve
PDF'i bellekte kuruyor. 100 belgelik bir ay ~300 MB tepe yapabiliyor; bu yüzden
`setup-vps.sh` 2 GB swap açıyor. Aylık paket bunun için yeterli; bir yıllık
paket denenirse `PACKAGE_PAGE_DPI` düşürülmeli.

Geliştirme kurulumu:

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m playwright install chromium   # yalnızca arayüz kontrolü için
```

## Test

```bash
pytest -q
```

## İlk kullanıcıyı tanımlama

`BOOTSTRAP_ADMIN_IDS` ile en az bir admin Telegram user_id gir; uygulama açılışında
`seed()` bu kullanıcı(lar)ı admin olarak ekler. Diğer personeli DB'ye ekle
(`personnel` tablosu) — tanımsız kullanıcı bota belge gönderirse
"Bu botu kullanma yetkiniz bulunmuyor." yanıtını alır.

## Bilinçli MVP sınırları (yol haritası)

- Alan bazlı düzeltme akışı (`edit`/`medit`) → v1.1
- Web panelinde **yazma** (reçete girişi, tedarikçi birleştirme) → reçete
  modülüyle birlikte
- Kategori öğrenme (PRD §20)
- ~~Hatırlatma (PRD §19)~~ — **gelir tarafı için yapıldı** (akşam gün sonu
  hatırlatması); onay bekleyen fiş için timeout hâlâ yok.

**Sırada:** ciro üzerinden food cost (tabak başına olanla iki taraflı kontrol),
semantik mükerrer kontrolü, panelde gider arama/filtre, `MODULES` bayrağı +
VPS kurulumu, cari defteri.

### Sıradaki modüller

Panel sekmeli kabuk olarak kuruldu; her modül `web/api.py`'ye endpoint + bir
sekme ekler, sayfa yeniden yazılmaz.

| Modül | Durum |
|---|---|
| Tedarikçi kimliği | **bitti** — aşağıya bkz. |
| Satır kalemleri + ürün kartı | **bitti** — aşağıya bkz. |
| Reçete + tabak/alkol maliyeti | **bitti** — aşağıya bkz. |
| Muhasebe paketi (`/muhasebe`) | **bitti** — aşağıya bkz. |
| Gelirler + gün sonu (Z raporu) | **bitti** — aşağıya bkz. |
| Cari defteri | sonra |

Cari en sona kaldı çünkü diğerlerinden farklı olarak **kullanıcı disiplini**
istiyor: ödemeler düzenli girilmezse bakiye yanlış olur ve yanlış cari,
olmayan cariden kötüdür.

### Bilinen açıklar

- **Semantik mükerrer yok.** `find_duplicate` yalnızca SHA-256 + pHash bakıyor;
  aynı fiş yeniden fotoğraflanırsa ikisi de değişir ve kayıt iki kez girer.
  Tedarikçi + tarih + tutar (+ belge no) üçlüsüne bakan bir kontrol gerekiyor.
  *Kanıt:* mevcut veride aynı META faturası üç kez (#10, #11, #12), aynı Migros
  fişi iki kez (#8, #9), aynı Pietra faturası üç kez (#4, #5, #7), aynı Gürmar
  faturası iki kez (#2, #3) kayıtlı.

  **Ölçülen hasar** (`scripts/price_pool_audit.py`, 2026-08-28): 6 fazlalık
  fiş, kayıtlı 57.207,60 TL giderin **20.000,78 TL'si (%35)** fazlalıktan.
  Fiyat havuzundaki 40 satırın 23'ü fazlalık kopyalardan geliyor.

  İki şey burada önemli, ikisi de sezgiye aykırı:

  1. **Miktar ağırlıklı ortalamayı bozmuyor.** Birebir kopya pay ve paydayı
     aynı oranda büyütüyor; ölçümde 20 ürünün **hiçbirinin** birim fiyatı
     değişmedi. Mükerrerin bozduğu şey ortalama değil, **harcama toplamı**,
     alış sayısı ve "en çok harcanan ürün" sıralaması.
  2. **"En küçük id kalsın" temizliği veri kaybettirir.** Dört ürünün
     (Gürsüt Süzme Yoğurt, Magnum Cone Badem, Manav Pepita, Parliament)
     satırları *yalnızca* fazlalık sayılan kopyalarda okunmuş. Hangi kopyanın
     korunacağı, satır kalemi en zengin okunan kopya olmalı.

- **Reçete değişikliği denetlenmiyor.** `audit_log.receipt_id` yalnızca fişe
  bağlanabiliyor; genel bir varlık referansı yok. Reçete/menü fiyatı
  değişikliği (Telegram `/receteekle` ve gelecek panel formu) geçmişe
  yazılmıyor, yani "kim menü maliyetini değiştirdi" sorusu cevapsız. Bilinçli
  ertelendi: çözümü şema değişikliği gerektiriyor (`audit_log`'a
  `entity_type` + `entity_id`).
- ~~Tedarikçi hafızası dolmuyor~~ — **çözüldü (2026-08-06).** Bkz. "Tedarikçi
  kimliği" bölümü. 12 kayıt 8 farklı yazımdan 6 tedarikçiye indi.
- **Ambalaj büyüklüğü bilinmiyor.** "4 Koli" 4 adet sayılıyor, yani birim fiyat
  *koli başına* çıkıyor. Reçetede ambalajın içindeki miktar kullanılacaksa ürün
  kartına ambalaj büyüklüğü eklenmeli. Fişte kaç adet içerdiği yazmadığı için
  uydurulmuyor (`services/units.py` başındaki uyarı).
- ~~Ay kırılımı alfabetik sıralanıyordu~~ — **düzeltildi (2026-08-28).**
  `Report._grouped` gruplama anahtarını dışarı vermiyordu, `by_month` da
  etikete göre sıralıyordu: "Ağustos 2026" alfabetik olarak "Temmuz 2026"dan
  önce gelip eğilim grafiğini ters çeviriyordu. Tek aylı veride görünmeyen bir
  hata; Özet'teki "Son 6 ay" kartı iki ay gösterince ortaya çıktı. Excel'deki
  "Aya Göre" sayfası da etkileniyordu. Regresyon testi:
  `test_dashboard.py::test_by_month_is_chronological_not_alphabetical`.
- ~~Çift unique kısıt (kozmetik)~~ — **düzeltildi (2026-08-31), ve kozmetik
  değilmiş.** `expense_records.receipt_id` üzerinde iki UNIQUE görünüyordu.
  Gerçek Postgres'te ilk kez koşturulduğunda anlaşıldı ki baseline'ın *adsız*
  kısıtı, Alembic `target_metadata`nın isimlendirme kuralını uyguladığı için
  `uq_expense_records_receipt_id` adını alıyor — sonraki migration'ın eklemeye
  çalıştığı adın aynısı. Postgres bunu `DuplicateTableError` ile reddediyor ve
  **tüm zincir geri alınıyor**, yani uygulama hiç açılamıyor. SQLite
  `batch_alter_table` ile tabloyu yeniden kurduğu için hata vermiyor, sessizce
  ikinci bir kısıt bırakıyordu — "kozmetik" görünmesinin sebebi buydu.
  `4b573be8d2fe` artık kısıt zaten varsa eklemiyor (`sa.inspect` ile kontrol),
  iki lehçede de sıfırdan ve mevcut veritabanında çalışıyor.
- ~~Kayıtlı bozuk KDV~~ — **düzeltildi (2026-08-06).** Fiş #11'in KDV'si
  96.620.289,00 → 1.255,20 TL çekildi, `audit_log`'a `repair_vat` olarak
  yazıldı. Denetim artık temiz: `python scripts/check_vat.py`.
- ~~Onay yetkisi denetlenmiyor~~ — **çözüldü (2026-08-06).** `approve`/`reject`
  artık yönetici/admin rolü arıyor; personel kendi fişini onaylayamıyor.
- ~~Kategori hiçbir yerde atanmıyor~~ — **çözüldü.** Panelde fiş detayından
  atanıyor (bkz. "Fiş detayı, onay ve düzeltme"). Geçmiş kayıtlar hâlâ
  "(atanmadı)"; tek tek açılıp atanmaları gerekiyor, toplu atama yok.
- **Muhasebe paketi panelde yok.** Yalnızca Telegram'dan (`/muhasebe`)
  üretiliyor; panelde indirme düğmesi yok.
- **Telegram `/temizle` arşivlemiyor.** Panel akışı önce arşiv üretiyor,
  Telegram'daki eski komut ise doğrudan siliyor (iki adımlı onayla, ama yedek
  bırakmadan) ve kapsamı da tarih değil "her şey". İkisi aynı güvenceyi
  vermiyor; `/temizle`'nin de arşivden geçmesi gerekiyor.
- **Gelir kaydı panelden düzeltilemiyor.** Gider fişinin yan paneli var, gün
  sonu raporunun yok: yanlış okunan ciro ancak reddedilip yeniden gönderilerek
  düzeltiliyor.
- **Gelir Google Sheets'e yazılmıyor.** Tablonun sütun düzeni gider satırı için
  kurulu; gelir satırını oraya karıştırmak tablodaki toplamı anlamsız yapardı.
- **Ciro üzerinden food cost hâlâ yok.** Ciro artık var, yani hesap *mümkün*
  ama bağlanmadı: reçete modülü food cost'u tabak başına hesaplıyor. Ciro
  bazlı ikinci görünüm (satılan tabak sayısı gerektirmeyen kaba kontrol)
  yol haritasında.
- **Z raporunun KDV oran kırılımı okunmuyor.** Yazarkasa %1/%10/%20 ayrı
  basıyor; toplamı alıyoruz. Oran kırılımı okunsaydı ciro yiyecek/alkol diye
  ayrışabilirdi — reçete tarafıyla eşleşecek doğal bir kırılım.
- **Panelde arama/filtre yok.** Yalnızca dönem seçici var; tedarikçi, kategori,
  tutar aralığı ya da serbest metinle arama yapılamıyor. 500 satırdan sonra
  kayıt tablosu kesiliyor ve gerisi yalnızca Excel'de.

### Kapatılan açık: çok tutarlı para stringi

Birden fazla KDV oranı olan faturada model `vat_total_raw` alanını
`"966,20 TL + 289,00 TL"` biçiminde döndürüyordu. `parse_money` rakam dışındaki
her şeyi attığı için iki tutar yapışıp **96.620.289,00 TL** üretiyordu — uyarısız
ve makul görünen bir sayı.

Artık `parse_money` metni önce tutar token'larına ayırıyor:

- yalnızca `+` ile bağlıysa **toplar** (belgede yazan aritmetik, tahmin değil),
- başka türlü bağlıysa **None** döner ve `reconcile_totals` KDV'yi
  `genel toplam − ara toplam` ile kesin olarak türetir.

Regresyon testleri: `tests/test_normalize.py::test_parse_money_multiple_amounts`
ve `::test_multi_vat_invoice_reconciles_exactly`.
```
