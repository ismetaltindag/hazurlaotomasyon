"""Telegram'a yapılan ağ çağrılarında yeniden deneme.

Var olma sebebi gerçek bir kayıp: 2 Eylül 2026, 16:45 ve 16:46'da Pietra'ya
gönderilen iki fiş **kayboldu**. Log:

    File "/app/app/bot/handlers.py", line 297, in on_document_or_photo
      tg_file = await msg.photo[-1].get_file()
    ...
    telegram.error.TimedOut: Timed out

O anda makine boştaydı (yük 0, bellek rahat, HAZ hiçbir şey yapmıyordu) ve
tanı anında Telegram'a erişim 40 ms idi — yani iki dakikalık geçici bir ağ
sorunuydu. Sorun geçiciydi, sonucu kalıcı old:

1. Belge indirilmeden önce patladığı için **ne kayıt ne dosya** oluştu.
2. Webhook uç noktası yine 200 döndü (istisna handler'ın içinde kaldı), yani
   Telegram güncellemeyi teslim edilmiş sayıp bir daha göndermedi.
3. Kayıtlı hata işleyicisi olmadığı için kullanıcıya **hiçbir cevap gitmedi**.
   İsmet fişini gönderdi ve karşılığında sessizlik aldı.

Üçünün birleşimi en kötü arıza türü: veri kaybı + sessizlik. Bu yüzden geçici
ağ hataları artık yeniden deneniyor; deneme de tükenirse kullanıcıya ne
yapması gerektiği **söyleniyor**.

Yeniden deneme yalnızca geçici hatalarda: `NetworkError` (ve alt sınıfı
`TimedOut`) ile `RetryAfter`. `BadRequest`/`Forbidden` gibi hatalar tekrar
denemekle düzelmez — dosya gerçekten yoksa on kez sormak da yoktur der.
"""
from __future__ import annotations

import asyncio
import logging

from telegram.error import BadRequest, NetworkError, RetryAfter

logger = logging.getLogger(__name__)

# DİKKAT — python-telegram-bot'ta `BadRequest`, `NetworkError`'UN ALT SINIFI.
# Sezgiye aykırı ve sessiz bir tuzak: `except NetworkError` yazmak "dosya çok
# büyük" ya da "file_id geçersiz" gibi tekrar denemekle asla düzelmeyecek
# hataları da yeniden dener. Bu, kullanıcıyı boşuna bekletir ve gerçek sebebi
# gecikmenin arkasına saklar. Kalıcı olanlar burada açıkça dışlanıyor.
PERMANENT = (BadRequest,)

# Üç deneme: geçici bir tıkanma genelde saniyeler içinde geçiyor, iki dakika
# sürerse zaten kullanıcıya söylemek gerekiyor. Bekleme aralarının toplamı
# ~6 sn; Telegram webhook'unu bekletmeyecek kadar kısa.
ATTEMPTS = 3
BACKOFF = (1.0, 5.0)

# `RetryAfter` çok uzun bir bekleme isteyebilir (flood kontrolü). Bunu
# beklemek webhook isteğini kilitler; sınırın üstündeyse denemeyi bırakıyoruz.
MAX_RETRY_AFTER = 10.0


class TransferFailed(Exception):
    """Yeniden denemeler tükendi. Çağıran kullanıcıya haber vermek zorunda."""


def _retry_after_seconds(exc: RetryAfter) -> float:
    """`RetryAfter`'ın beklemesini saniye olarak verir.

    Tip sürüme göre değişiyor: PTB 21/22'de sayı, ileride `timedelta` olacak
    (`PTBDeprecationWarning`). İkisini de kaldırıyoruz — üretimde 21.9,
    geliştirmede 22.8 kurulu ve bu fark daha önce üretimi kırdı.
    """
    value = getattr(exc, "retry_after", 0) or 0
    seconds = getattr(value, "total_seconds", None)
    return float(seconds()) if callable(seconds) else float(value)


async def with_retry(factory, *, what: str):
    """`factory()` ile üretilen çağrıyı geçici hatalarda yeniden dener.

    `factory` bir **fonksiyon**, coroutine değil: bir coroutine nesnesi
    yalnızca bir kez beklenebilir, ikinci denemede `RuntimeError` verirdi.
    """
    last: Exception | None = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return await factory()
        except RetryAfter as exc:
            wait = _retry_after_seconds(exc)
            if wait > MAX_RETRY_AFTER or attempt == ATTEMPTS:
                raise TransferFailed(f"{what}: Telegram {wait:.0f} sn bekleme istedi") from exc
            logger.warning("%s: Telegram %.0f sn bekleme istedi, bekleniyor", what, wait)
            await asyncio.sleep(wait)
            last = exc
        except PERMANENT:
            # Yeniden denemek düzeltmez; olduğu gibi yukarı çıksın ki çağıran
            # gerçek sebebi görsün ("dosya çok büyük" gibi bir mesaj
            # "bağlantı sorunu"ndan çok daha yararlı).
            raise
        except NetworkError as exc:
            last = exc
            if attempt == ATTEMPTS:
                break
            wait = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
            logger.warning(
                "%s: %s (deneme %s/%s), %.0f sn sonra tekrar",
                what, exc.__class__.__name__, attempt, ATTEMPTS, wait,
            )
            await asyncio.sleep(wait)

    logger.error("%s: %s deneme sonunda başarısız", what, ATTEMPTS)
    raise TransferFailed(what) from last


async def download(msg) -> tuple[bytes, str]:
    """Mesajdaki fotoğraf/belgeyi indirir — iki adımı da yeniden denemeli.

    İki ayrı ağ çağrısı var ve ikisi de zaman aşımına uğrayabiliyor:
    `get_file` (üstveri) ve `download_as_bytearray` (baytlar). Kaybedilen iki
    fiş birincisinde düştü.
    """
    if msg.photo:
        # En büyük boy: Telegram aynı fotoğrafı birkaç çözünürlükte tutuyor,
        # küçüğünü okumak fişteki yazıyı okunamaz hâle getirir.
        media = msg.photo[-1]
        mime_type = "image/jpeg"
    else:
        media = msg.document
        mime_type = msg.document.mime_type or "application/octet-stream"

    tg_file = await with_retry(media.get_file, what="Belge bilgisi alınamadı")
    content = await with_retry(
        tg_file.download_as_bytearray, what="Belge indirilemedi"
    )
    return bytes(content), mime_type
