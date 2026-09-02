"""Telegram ağ çağrılarında yeniden deneme ve hata bildirimi.

Var olma sebebi bir veri kaybı: 2 Eylül 2026, 16:45 ve 16:46'da Pietra'ya
gönderilen iki fiş kayboldu. `msg.photo[-1].get_file()` 5 saniyelik varsayılan
zaman aşımına takıldı; belge indirilmeden önce patladığı için ne kayıt ne
dosya oluştu, kayıtlı hata işleyicisi olmadığı için kullanıcıya **hiç cevap
gitmedi**. Makine o anda boştu — geçici bir ağ sorunuydu.

Test edilenler:

1. **Geçici hata yeniden denenir**, kalıcı hata denenmez. Fark önemli:
   olmayan bir dosyayı üç kez istemek yalnızca gecikme üretir.
2. **Denemeler tükendiğinde sessiz kalınmaz** — `TransferFailed` yükselir ve
   çağıran kullanıcıya haber verir.
3. **Hata işleyicisi kullanıcıya yazar.** Sessizliğin asıl sebebi buydu.
4. **Coroutine değil fabrika** çağrılıyor: bir coroutine nesnesi ikinci kez
   beklenemez, yeniden deneme `RuntimeError` ile ölürdü.
"""
from __future__ import annotations

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

from app.bot import net


@pytest.fixture(autouse=True)
def _hizli_bekleme(monkeypatch):
    """Testler gerçek saniyeleri beklemesin; beklenen süreler ayrıca ölçülüyor."""
    beklemeler: list[float] = []

    async def fake_sleep(seconds):
        beklemeler.append(seconds)

    monkeypatch.setattr(net.asyncio, "sleep", fake_sleep)
    return beklemeler


class Sayac:
    """Belirtilen sayıda hata verip sonra başarılı olan çağrı taklidi."""

    def __init__(self, hatalar: int, exc: Exception, sonuc="tamam"):
        self.kalan = hatalar
        self.exc = exc
        self.sonuc = sonuc
        self.cagri = 0

    async def __call__(self):
        self.cagri += 1
        if self.kalan > 0:
            self.kalan -= 1
            raise self.exc
        return self.sonuc


# --------------------------------------------------------------------------- #
# Yeniden deneme
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_ilk_denemede_basarili_ise_beklemez(_hizli_bekleme):
    sayac = Sayac(0, TimedOut())
    assert await net.with_retry(sayac, what="test") == "tamam"
    assert sayac.cagri == 1
    assert _hizli_bekleme == []


@pytest.mark.asyncio
async def test_gecici_zaman_asimi_yeniden_denenir(_hizli_bekleme):
    """Kaybedilen iki fişin senaryosu: tek bir TimedOut."""
    sayac = Sayac(1, TimedOut())
    assert await net.with_retry(sayac, what="test") == "tamam"
    assert sayac.cagri == 2
    assert _hizli_bekleme == [net.BACKOFF[0]]


@pytest.mark.asyncio
async def test_iki_hatadan_sonra_da_basarili_olur(_hizli_bekleme):
    sayac = Sayac(2, NetworkError("bağlantı koptu"))
    assert await net.with_retry(sayac, what="test") == "tamam"
    assert sayac.cagri == 3
    assert _hizli_bekleme == list(net.BACKOFF)


@pytest.mark.asyncio
async def test_denemeler_tukenirse_TransferFailed(_hizli_bekleme):
    """Sessiz kalmak yok: çağıran kullanıcıya haber verebilmeli."""
    sayac = Sayac(99, TimedOut())
    with pytest.raises(net.TransferFailed):
        await net.with_retry(sayac, what="Belge indirilemedi")
    assert sayac.cagri == net.ATTEMPTS


@pytest.mark.asyncio
async def test_TransferFailed_ne_yapilamadigini_soyluyor(_hizli_bekleme):
    with pytest.raises(net.TransferFailed) as exc:
        await net.with_retry(Sayac(99, TimedOut()), what="Belge indirilemedi")
    assert "Belge indirilemedi" in str(exc.value)
    # Asıl istisna zincirde korunuyor: log'da kök neden görünmeli.
    assert isinstance(exc.value.__cause__, TimedOut)


@pytest.mark.asyncio
async def test_kalici_hata_yeniden_DENENMEZ(_hizli_bekleme):
    """`BadRequest` tekrar denemekle düzelmez; üç kez sormak sadece geciktirir."""
    sayac = Sayac(99, BadRequest("file is too big"))
    with pytest.raises(BadRequest):
        await net.with_retry(sayac, what="test")
    assert sayac.cagri == 1
    assert _hizli_bekleme == []


@pytest.mark.asyncio
async def test_retry_after_kisa_ise_beklenir(_hizli_bekleme):
    sayac = Sayac(1, RetryAfter(3))
    assert await net.with_retry(sayac, what="test") == "tamam"
    assert sayac.cagri == 2
    assert _hizli_bekleme == [3.0]


@pytest.mark.asyncio
async def test_retry_after_cok_uzunsa_beklenmez(_hizli_bekleme):
    """Flood kontrolü dakikalar isteyebilir; webhook isteğini kilitlemeyiz."""
    sayac = Sayac(99, RetryAfter(int(net.MAX_RETRY_AFTER) + 30))
    with pytest.raises(net.TransferFailed):
        await net.with_retry(sayac, what="test")
    assert sayac.cagri == 1
    assert _hizli_bekleme == []


@pytest.mark.asyncio
async def test_fabrika_cagrilir_coroutine_yeniden_kullanilmaz(_hizli_bekleme):
    """Coroutine nesnesi ikinci kez beklenemez — fabrika şart.

    `with_retry(media.get_file())` yazılsaydı ikinci deneme
    `RuntimeError: cannot reuse already awaited coroutine` ile ölürdü ve
    yeniden deneme hiç çalışmamış olurdu.
    """
    sayac = Sayac(2, TimedOut())
    await net.with_retry(sayac, what="test")
    assert sayac.cagri == 3  # aynı fabrikadan üç ayrı coroutine üretildi


# --------------------------------------------------------------------------- #
# download(): iki ağ çağrısının ikisi de korunuyor
# --------------------------------------------------------------------------- #


class SahteDosya:
    def __init__(self, hatalar=0):
        self._sayac = Sayac(hatalar, TimedOut(), sonuc=bytearray(b"JPEGBYTES"))

    async def download_as_bytearray(self):
        return await self._sayac()


class SahteFoto:
    def __init__(self, get_file_hatalari=0, indirme_hatalari=0):
        self.dosya = SahteDosya(indirme_hatalari)
        self._sayac = Sayac(get_file_hatalari, TimedOut(), sonuc=self.dosya)

    async def get_file(self):
        return await self._sayac()


class SahteMesaj:
    def __init__(self, foto=None, belge=None):
        self.photo = [foto] if foto else None
        self.document = belge


@pytest.mark.asyncio
async def test_download_en_buyuk_fotoyu_alir(_hizli_bekleme):
    """Telegram aynı fotoğrafı birkaç çözünürlükte tutuyor.

    Küçüğünü indirmek fişteki yazıyı okunamaz hâle getirir; `photo[-1]`
    en büyüğü.
    """
    kucuk, buyuk = SahteFoto(), SahteFoto()
    msg = SahteMesaj()
    msg.photo = [kucuk, buyuk]
    content, mime = await net.download(msg)
    assert content == b"JPEGBYTES"
    assert mime == "image/jpeg"
    assert buyuk._sayac.cagri == 1
    assert kucuk._sayac.cagri == 0


@pytest.mark.asyncio
async def test_download_get_file_zaman_asiminda_yeniden_dener(_hizli_bekleme):
    """Kaybedilen fişlerin düştüğü tam nokta."""
    msg = SahteMesaj(foto=SahteFoto(get_file_hatalari=1))
    content, _ = await net.download(msg)
    assert content == b"JPEGBYTES"


@pytest.mark.asyncio
async def test_download_bayt_indirmede_de_yeniden_dener(_hizli_bekleme):
    msg = SahteMesaj(foto=SahteFoto(indirme_hatalari=2))
    content, _ = await net.download(msg)
    assert content == b"JPEGBYTES"


@pytest.mark.asyncio
async def test_download_umitsiz_durumda_TransferFailed(_hizli_bekleme):
    msg = SahteMesaj(foto=SahteFoto(get_file_hatalari=99))
    with pytest.raises(net.TransferFailed):
        await net.download(msg)


@pytest.mark.asyncio
async def test_download_belgenin_mime_turunu_korur(_hizli_bekleme):
    class SahteBelge(SahteFoto):
        mime_type = "application/pdf"

    msg = SahteMesaj(belge=SahteBelge())
    _content, mime = await net.download(msg)
    assert mime == "application/pdf"


@pytest.mark.asyncio
async def test_download_mime_turu_yoksa_varsayilana_duser(_hizli_bekleme):
    class SahteBelge(SahteFoto):
        mime_type = None

    msg = SahteMesaj(belge=SahteBelge())
    _content, mime = await net.download(msg)
    assert mime == "application/octet-stream"


# --------------------------------------------------------------------------- #
# Hata işleyicisi — sessizliğin asıl sebebi
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_hata_isleyicisi_kayitli():
    """"No error handlers are registered" satırı bir daha görünmemeli."""
    from app.bot import handlers

    kayitli = []

    class SahteApp:
        def add_error_handler(self, fn):
            kayitli.append(fn)

        def add_handler(self, *_a, **_k):
            pass

    handlers.register(SahteApp())
    assert kayitli, "hata işleyicisi kaydedilmemiş"
    assert kayitli[0] is handlers.on_error


@pytest.mark.asyncio
async def test_hata_isleyicisi_kullaniciya_yazar():
    from app.bot import handlers

    yazilan: list[str] = []

    class SahteMesajYanit:
        async def reply_text(self, text, **_kw):
            yazilan.append(text)

    class SahteUpdate:
        effective_message = SahteMesajYanit()

    class SahteContext:
        error = TimedOut()

    await handlers.on_error(SahteUpdate(), SahteContext())
    assert yazilan, "kullanıcıya hiçbir şey yazılmadı"
    # Kullanıcının bilmesi gereken iki şey: kayıt oluşmamış olabilir ve
    # ne yapması gerektiği.
    assert "Kayıt oluşmadıysa" in yazilan[0]


@pytest.mark.asyncio
async def test_hata_isleyicisi_mesaj_yoksa_patlamaz():
    """Bildirim gönderilecek sohbet olmayan olaylar da var."""
    from app.bot import handlers

    class SahteUpdate:
        effective_message = None

    class SahteContext:
        error = RuntimeError("bir şey")

    await handlers.on_error(SahteUpdate(), SahteContext())  # istisna yükseltmemeli


@pytest.mark.asyncio
async def test_hata_isleyicisi_bildirim_de_patlarsa_sessiz_kalir():
    """Ağ hâlâ bozuksa bildirim de gidemez; hata işleyicisi patlamamalı."""
    from app.bot import handlers

    class SahteMesajYanit:
        async def reply_text(self, *_a, **_kw):
            raise NetworkError("hâlâ bozuk")

    class SahteUpdate:
        effective_message = SahteMesajYanit()

    class SahteContext:
        error = TimedOut()

    await handlers.on_error(SahteUpdate(), SahteContext())


# --------------------------------------------------------------------------- #
# Zaman aşımı ayarı
# --------------------------------------------------------------------------- #


def test_zaman_asimlari_varsayilandan_uzun():
    """PTB varsayılanı 5 sn; kaybın sebebi buydu."""
    from app.bot import setup

    assert setup.READ_TIMEOUT >= 20
    assert setup.CONNECT_TIMEOUT >= 10
    # Muhasebe paketi 50 MB'a kadar yüklenebiliyor; yazma en uzun olan.
    assert setup.WRITE_TIMEOUT >= setup.READ_TIMEOUT


def test_builder_yalnizca_kararli_metodlari_kullaniyor():
    """Üretimde PTB 21.9, geliştirmede 22.8 kurulu.

    Yeni sürümde eklenmiş bir builder metodu testleri geçer ama üretimde
    `AttributeError` verir — `anthropic` pininde tam olarak bu oldu.
    """
    from telegram.ext import ApplicationBuilder

    for method in ("connect_timeout", "read_timeout", "write_timeout", "pool_timeout"):
        assert hasattr(ApplicationBuilder, method), method


def test_badrequest_networkerror_alt_sinifi_uyarisi():
    """PTB'nin sezgiye aykırı hiyerarşisini kilitler.

    `BadRequest` gerçekten `NetworkError`'un alt sınıfı. Bu yüzden
    `except NetworkError` yazmak kalıcı hataları da yeniden dener — kodu ilk
    yazdığımda tam olarak bu hatayı yaptım, testler yakaladı. PTB bir gün bu
    hiyerarşiyi düzeltirse `PERMANENT` listesi gereksizleşir; o zaman bu test
    kırılır ve haberimiz olur.
    """
    from telegram.error import BadRequest, NetworkError, TimedOut

    assert issubclass(BadRequest, NetworkError), (
        "PTB hiyerarşisi değişmiş; net.PERMANENT listesi gözden geçirilmeli."
    )
    assert issubclass(TimedOut, NetworkError)
    assert BadRequest in net.PERMANENT


@pytest.mark.asyncio
async def test_retry_after_timedelta_olarak_gelirse_de_calisir(_hizli_bekleme):
    """PTB `retry_after`'ı ileride `timedelta` yapacak (deprecation uyarısı var).

    Üretimde 21.9 (sayı), geliştirmede 22.8 kurulu; sürüm farkı bu projede
    daha önce üretimi kırdı, bu yüzden iki tip de kaldırılıyor.
    """
    from datetime import timedelta

    class TimedeltaRetryAfter(RetryAfter):
        def __init__(self):
            Exception.__init__(self, "flood")
            self._td = timedelta(seconds=4)

        @property
        def retry_after(self):
            return self._td

    sayac = Sayac(1, TimedeltaRetryAfter())
    assert await net.with_retry(sayac, what="test") == "tamam"
    assert _hizli_bekleme == [4.0]
