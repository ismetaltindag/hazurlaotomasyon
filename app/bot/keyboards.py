"""Inline klavyeler — PRD §18.3."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def duplicate_cancel_button(receipt_id: int) -> InlineKeyboardButton:
    """Mükerrer şüphesinde ilk satıra konan iptal — mevcut `cancel` akışı."""
    return InlineKeyboardButton(
        "🗑 Aynı fiş, kaydetme", callback_data=f"cancel:{receipt_id}"
    )


def payment_method_kb(receipt_id: int, *, duplicate: bool = False) -> InlineKeyboardMarkup:
    r = receipt_id
    rows = [
        [
            InlineKeyboardButton("Nakit", callback_data=f"pay:{r}:cash"),
            InlineKeyboardButton("Kart", callback_data=f"pay:{r}:business_card"),
        ],
        [
            InlineKeyboardButton("Banka", callback_data=f"pay:{r}:bank_transfer"),
            InlineKeyboardButton("Veresiye", callback_data=f"pay:{r}:credit"),
        ],
    ]
    if duplicate:
        rows.insert(0, [duplicate_cancel_button(r)])
    return InlineKeyboardMarkup(rows)


def as_income_button(receipt_id: int) -> InlineKeyboardButton:
    """"Bu belge gün sonu raporu" düğmesi — callback: toinc:<fiş id>.

    Her gider taslağının altında duruyor çünkü aynı fotoğrafı `/gunsonu` ile
    tekrar göndermek işe yaramıyor (SHA-256 mükerrer kontrolüne takılıyor).
    Yanlış tipte okunmuş bir belgeyi düzeltmenin tek yolu bu düğme.
    """
    return InlineKeyboardButton(
        "📊 Bu bir gün sonu (Z) raporu", callback_data=f"toinc:{receipt_id}"
    )


def z_report_offer_kb(receipt_id: int) -> InlineKeyboardMarkup:
    """Okuma "bu bir gün sonu raporu" dediğinde gösterilen tek düğme."""
    return InlineKeyboardMarkup([[as_income_button(receipt_id)]])


def staff_confirm_kb(receipt_id: int, *, duplicate: bool = False) -> InlineKeyboardMarkup:
    r = receipt_id
    if duplicate:
        return InlineKeyboardMarkup(
            [
                [duplicate_cancel_button(r)],
                [InlineKeyboardButton("➡️ Farklı fiş, yine de gönder", callback_data=f"submit:{r}")],
                [as_income_button(r)],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Gönder", callback_data=f"submit:{r}"),
                InlineKeyboardButton("✏️ Düzelt", callback_data=f"edit:{r}"),
            ],
            [InlineKeyboardButton("🗑 İptal", callback_data=f"cancel:{r}")],
            [as_income_button(r)],
        ]
    )


def report_period_kb() -> InlineKeyboardMarkup:
    """Rapor dönemi seçimi — callback: rep:<period_key> (PRD §21)."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Bugün", callback_data="rep:today"),
                InlineKeyboardButton("Son 7 gün", callback_data="rep:week"),
            ],
            [
                InlineKeyboardButton("Bu ay", callback_data="rep:this_month"),
                InlineKeyboardButton("Geçen ay", callback_data="rep:last_month"),
            ],
            [InlineKeyboardButton("Tüm zamanlar", callback_data="rep:all")],
        ]
    )


def income_confirm_kb(receipt_id: int) -> InlineKeyboardMarkup:
    """Gün sonu taslağı — personelin kendi onayı (callback: incsub / inccan)."""
    r = receipt_id
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Onaya gönder", callback_data=f"incsub:{r}"),
                InlineKeyboardButton("🗑 İptal", callback_data=f"inccan:{r}"),
            ]
        ]
    )


def income_decision_kb(receipt_id: int) -> InlineKeyboardMarkup:
    """Yöneticinin gün sonu kararı (callback: incok / incno)."""
    r = receipt_id
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Onayla", callback_data=f"incok:{r}"),
                InlineKeyboardButton("❌ Reddet", callback_data=f"incno:{r}"),
            ]
        ]
    )


def bookkeeping_month_kb(options) -> InlineKeyboardMarkup:
    """Muhasebe paketi için ay seçimi — callback: acc:<yyyy>-<mm>.

    Yalnızca **kaydı olan** aylar listeleniyor; boş bir ay seçtirip "kayıt yok"
    demek, o ayı hiç göstermemekten kötü.
    """
    rows, buffer = [], []
    for option in options:
        buffer.append(
            InlineKeyboardButton(option.label, callback_data=f"acc:{option.key}")
        )
        if len(buffer) == 2:
            rows.append(buffer)
            buffer = []
    if buffer:
        rows.append(buffer)
    return InlineKeyboardMarkup(rows)


def bookkeeping_duplicate_kb(key: str) -> InlineKeyboardMarkup:
    """Mükerrer şüphesi varken paketin içeriği kararı — callback: accgo:<key>:<0|1>.

    Karar bilerek kullanıcıya bırakılıyor: hangi kopyanın doğru olduğunu sistem
    bilmiyor ve aynı faturayı muhasebeye iki kez göndermek de, doğru olanı
    çıkarmak da pahalı.
    """
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Fazlalıkları çıkar", callback_data=f"accgo:{key}:1")],
            [InlineKeyboardButton("Hepsini gönder", callback_data=f"accgo:{key}:0")],
        ]
    )


def purge_confirm_kb(expected: int) -> InlineKeyboardMarkup:
    """Tümünü silme onayı.

    `expected` (o an görülen fiş sayısı) callback'e gömülür: buton beklerken
    yeni fiş gelirse sayı tutmaz ve silme iptal edilir. Böylece kullanıcının
    onayladığından fazlası silinmez.
    """
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🗑 Evet, hepsini sil", callback_data=f"purge:{expected}")],
            [InlineKeyboardButton("Vazgeç", callback_data="purgeno:0")],
        ]
    )


def merge_only_kb(merge_suggestion_id: int) -> InlineKeyboardMarkup:
    """Tek başına birleştirme sorusu — /tedarikci listesindeki kartlar için."""
    s = merge_suggestion_id
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔗 Aynı firma", callback_data=f"mrg:{s}:1"),
                InlineKeyboardButton("🔀 Ayrı firma", callback_data=f"mrg:{s}:0"),
            ]
        ]
    )


def manager_review_kb(
    receipt_id: int, merge_suggestion_id: int | None = None
) -> InlineKeyboardMarkup:
    """Onay klavyesi; şüpheli tedarikçi varsa ikinci satırda birleştirme sorusu.

    Ayrı mesaj yerine aynı klavyeye eklendi: yönetici zaten bu fişe bakıyor,
    tedarikçi kararını da burada verebilmeli. `mrg` callback'inde parts[1]
    **öneri id'si**, fiş id'si değil.
    """
    r = receipt_id
    rows = [
        [
            InlineKeyboardButton("✅ Onayla", callback_data=f"approve:{r}"),
            InlineKeyboardButton("✏️ Düzelt", callback_data=f"medit:{r}"),
            InlineKeyboardButton("❌ Reddet", callback_data=f"reject:{r}"),
        ]
    ]
    if merge_suggestion_id is not None:
        s = merge_suggestion_id
        rows.append(
            [
                InlineKeyboardButton("🔗 Aynı firma", callback_data=f"mrg:{s}:1"),
                InlineKeyboardButton("🔀 Ayrı firma", callback_data=f"mrg:{s}:0"),
            ]
        )
    # Tip düzeltmesi yöneticinin de elinde olmalı: onay ekranı, kendi cirosunun
    # gider yazılmasını durdurmak için son duraktır.
    rows.append([as_income_button(r)])
    return InlineKeyboardMarkup(rows)
