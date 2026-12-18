# İşletiyo platform yönetimi

Platform ayrı bir FastAPI sürecidir: `app.platform.app:app`. İşletmelerin mevcut
`app.main:app` süreçleri, finansal veritabanları, dosyaları ve Telegram botları
ayrı kalır. Platform finansal rapor, gider veya cari hareket sorgulamaz.

## Yerel çalıştırma

1. `deploy/platform.env.example` dosyasını `deploy/platform.env` olarak kopyalayın.
2. `python -m app.platform.cli operator --email size-ait@adres.com --name "Adınız"`
   ile hesabınızı oluşturun. Şifre terminalde gizli sorulur; en az 12 karakterdir.
3. `python -m uvicorn app.platform.app:app --host 127.0.0.1 --port 8010`
4. `http://127.0.0.1:8010/platform` adresinden giriş yapın.

Sadece yerel inceleme için `python -m app.platform.cli local-setup` ilk hesabı
rastgele şifreyle oluşturabilir. Bilgiler git/Docker dışında tutulan
`deploy/platform-access.env` dosyasına yazılır. Mevcut hesabı değiştirmez ve
uzak adres/PostgreSQL üzerinde çalışmaz. Sunucuda normal `operator` komutunu kullanın.

Platform işletme `admin`/`manager` hesaplarını kabul etmez. Oturumlar DB'de hash
olarak saklanır; çıkış ve şifre yenileme oturumları iptal eder. Durum değişiklikleri
CSRF ve kaynak denetimi gerektirir. Beş yanlış şifre sonrası hesap 15 dakika
kilitlenir. Platformda açık kayıt veya varsayılan şifre bulunmaz.

Şifre yenileme: `python -m app.platform.cli reset-password --email size-ait@adres.com`.
Bu komut o hesabın bütün oturumlarını iptal eder.

## İşletme oluşturma ve bağlama

1. **Yeni işletme** ile ad, değişmez işletme kodu, sahip iletişimi, paket,
   abonelik son günü ve işletmenin panel kök adresini girin.
2. Yeni bir kurulum için ayrı veritabanı, dosya volume'ları ve sırlar içeren paket:
   `python -m app.platform.cli tenant-bundle --slug urla-mutfak --output deploy/tenants/urla-mutfak --port 8020`.
   Bu komut dosyaları üretir, konteyner başlatmaz. Paketin README adımlarını uygulayın.
   Hazır imajın güncel koddan build edilmiş olması gerekir.
3. Mevcut HAZ/Pietra kurulumunu bağlamak için **Yönet → Bağlantı anahtarı üret**.
   Çıktıdaki `PLATFORM_CONTROL_URL`, `PLATFORM_TENANT_SLUG`, `PLATFORM_TENANT_KEY`
   değerlerini yalnızca ilgili işletmenin env dosyasına ekleyin. Mevcut DB/bot/storage
   değerlerini değiştirmeyin. `EXPECTED_DATABASE_NAME` gerçek ayrılmış DB adıyla
   eşleşmeli, `PANEL_BASE_URL` platformdaki adresle aynı olmalı.
4. İşletme süreçlerini güncel kodla başlatın. Bağlantı bildirimi 60 saniyede bir gelir.
   Platformda bağlantı doğrulanmadan **Kurulum bekliyor** gösterilir.
5. Yeni işletme için **Sahibini davet et**: 48 saatlik, tek kullanımlık bağlantıyı
   belirtilen kişiye güvenli şekilde iletin. Otomatik e-posta gönderimi yoktur.
   İletişim e-postası kimlik doğrulama yöntemi değildir; bağlantı bir yetki belgesidir.
   Sahip, işletmenin Telegram botu üzerinden doğrulanmış hesabıyla daveti kabul eder.
   Yerel Personnel kaydı ve işletme oturumu oluşturulur. Mevcut aktif sahip varsa
   davetle değiştirilmez; personel yönetimi kullanılır.

BotFather `/setdomain` işletme adresine ayarlanmalıdır. İşletmenin
`TELEGRAM_BOT_USERNAME` değeri gerekir. Yeni kurulumda `BOOTSTRAP_ADMIN_IDS`
boş bırakılır; sahibi davet oluşturur. Var olan işletmelere bu adım uygulanmaz.
Yerel kayıt başarısız olduktan sonra kullanılmış bir davet tekrar kabul edilmez;
hatayı giderip merkezden yeni davet oluşturun.

## Erişim ve izolasyon

- Platform bağlantısı tanımlanmamış mevcut kurulumların davranışı değişmez.
- Kısmi bağlantı ayarıyla işletme başlamaz; yanlış DB adı da açılışı durdurur.
- Bağlı bir DB başka bir işletme kaydına tekrar bağlanamaz. İstemciler DB
  parolasını merkeze göndermez. Merkez yalnızca bağlantı kimliğinin hash'ini tutar.
- İstemci DB host adları tutarlı tutulmalıdır; alias'lar DB kimliğinin yerine geçmez.
  Üretilen kurulumlar ayrıca ayrı DB kullanıcıları/ağları/volume'ları kullanır.
- Askıya alma, abonelik süresinin bitmesi ve anahtarın iptali panelin **bütün**
  veri yollarında, doğrudan belge indirmelerinde ve Telegram update işlenmesinde
  uygulanır. Kontrol sonucu en fazla 30 saniye saklanır. Başlamış işlemler geri alınmaz.
- Merkeze ulaşılamazsa son onayın 30 saniyelik süresi bitince yeni erişim reddedilir.
  Platform servisi bu nedenle erişim için bir bağımlılıktır.
- Abonelik son günü UTC'ye göre dahildir. Süre uzatımı ve yeniden etkinleştirme
  en geç sonraki erişim kontrolünde uygulanır.
- Veriler silinmez. Platform yöneticisinin müşteri adına oturum açma veya finansal
  veriyi görüntüleme özelliği yoktur.

## İlk sürümün kapsamı

İşletme kayıt/düzenleme, ayrı platform hesabı, ticari paket/fiyat tanımları,
abonelik tarihleri/askıya alma, bağlantı durumu, tek kullanımlık sahip daveti ve
kalıcı işlem geçmişi çalışır. Liste fiyatları tahsilat değildir. Otomatik ödeme,
e-posta gönderimi, modül bazlı kısıtlar ve kullanıcı kotaları bu sürümde yoktur;
paketler tüm mevcut modüllere aynı erişimi verir. Arayüz bunu açıkça belirtir.

## Sunucu kurulumu

`ISLETIYO_BASE_URL` değerini platform için ayrılmış HTTPS alan adına ayarlayın.
`docker compose -f deploy/platform.compose.yml up -d --build` ayrı platform
volume'unda tek süreç başlatır. Yerel portu HTTPS reverse proxy arkasına alın.
Hesap oluşturmak için aynı compose ile `exec platform python -m app.platform.cli
operator --email ... --name ...` kullanın. İşletmeler merkezin HTTPS adresine erişir;
aynı Docker ağı kullanılıyorsa `http://platform:8010` özel bağlantısı desteklenir.

Platform volume'unu işletme yedeklerinden bağımsız yedekleyin. SQLite canlı
yedeği dosya kopyasıyla değil SQLite backup API ile alınmalı. Çok süreçli veya
daha büyük kurulum için `ISLETIYO_DATABASE_URL` ayrı PostgreSQL DB'sine yöneltilebilir
(compose içindeki SQLite environment override'ını kaldırın).

Platform başlangıcı müşteri tabloları içeren DB'yi reddeder. İlk şema
`platform_schema=1` ile oluşturulur; gelecekteki kolon değişiklikleri için sürümlü
migrasyon eklenmelidir. Müşteri Alembic zinciri bu işte değiştirilmez.
