"""Panel oturum imzası, Telegram giriş doğrulaması ve API şekli testleri.

Buradaki üç şey sessizce bozulabilecek türden:
- Çerez imzası: bozulan imzanın kabul edilmesi panele açık kapı bırakır.
- PAYMENT_SLOTS ↔ PAYMENT_TR eşleşmesi: etiket değişirse grafikte renkler
  varlığa sabit kalmayı bırakır, kimse fark etmez.
- Rol kapısı: personel rolüyle üretilmiş bir çerez okunmamalı.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from decimal import Decimal

import pytest

from app.core.enums import Role
from app.services import report as rpt
from app.web import api, auth

NOW = 1_785_000_000.0  # sabit an; testler saate bağlı olmasın


def _user(role: Role = Role.manager) -> auth.PanelUser:
    return auth.PanelUser(id=7, telegram_user_id=123456789, name="İsmet", role=role)


# --------------------------------------------------------------------------- #
# Oturum çerezi
# --------------------------------------------------------------------------- #
def test_session_roundtrip_preserves_identity():
    token = auth.sign_session(_user(), now=NOW)
    read = auth.read_session(token, now=NOW + 60)
    assert read is not None
    assert (read.id, read.telegram_user_id, read.name, read.role) == (
        7,
        123456789,
        "İsmet",
        Role.manager,
    )


def test_session_rejects_tampered_payload():
    token = auth.sign_session(_user(), now=NOW)
    body, sig = token.split(".")
    forged = auth.sign_session(
        auth.PanelUser(id=1, telegram_user_id=1, name="Sahte", role=Role.admin), now=NOW
    ).split(".")[0]
    # Gövde değişti, imza eski kaldı: reddedilmeli.
    assert auth.read_session(f"{forged}.{sig}", now=NOW + 60) is None
    assert auth.read_session(f"{body}.{sig[:-2]}xx", now=NOW + 60) is None


def test_session_expires():
    token = auth.sign_session(_user(), now=NOW)
    beyond = NOW + auth.settings.panel_session_hours * 3600 + 10
    assert auth.read_session(token, now=beyond) is None


def test_session_rejects_staff_role():
    """Rol çerez yazıldıktan sonra düşürülmüş olabilir; kapı her okumada kontrol edilir."""
    token = auth.sign_session(_user(Role.staff), now=NOW)
    assert auth.read_session(token, now=NOW + 60) is None


@pytest.mark.parametrize("token", ["", None, "abc", "a.b.c", "...", "x."])
def test_session_rejects_malformed(token):
    assert auth.read_session(token, now=NOW) is None


# --------------------------------------------------------------------------- #
# Telegram Login Widget
# --------------------------------------------------------------------------- #
def _signed_login(fields: dict[str, str], token: str) -> dict[str, str]:
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hashlib.sha256(token.encode()).digest()
    signature = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return {**fields, "hash": signature}


def test_telegram_login_accepts_valid_signature(monkeypatch):
    monkeypatch.setattr(auth.settings, "telegram_bot_token", "111:AAA", raising=False)
    params = _signed_login(
        {"id": "42", "first_name": "İsmet", "auth_date": str(int(NOW))}, "111:AAA"
    )
    assert auth.verify_telegram_login(params, now=NOW + 5) == 42


def test_telegram_login_rejects_wrong_signature(monkeypatch):
    monkeypatch.setattr(auth.settings, "telegram_bot_token", "111:AAA", raising=False)
    params = _signed_login({"id": "42", "auth_date": str(int(NOW))}, "999:BBB")
    with pytest.raises(auth.LoginError):
        auth.verify_telegram_login(params, now=NOW + 5)


def test_telegram_login_rejects_stale_data(monkeypatch):
    monkeypatch.setattr(auth.settings, "telegram_bot_token", "111:AAA", raising=False)
    params = _signed_login({"id": "42", "auth_date": str(int(NOW))}, "111:AAA")
    stale = NOW + auth.LOGIN_MAX_AGE_SECONDS + 1
    with pytest.raises(auth.LoginError):
        auth.verify_telegram_login(params, now=stale)


def test_telegram_login_rejects_field_injection(monkeypatch):
    """İmzalanmamış bir alan eklenirse imza tutmaz."""
    monkeypatch.setattr(auth.settings, "telegram_bot_token", "111:AAA", raising=False)
    params = _signed_login({"id": "42", "auth_date": str(int(NOW))}, "111:AAA")
    params["username"] = "sahte"
    with pytest.raises(auth.LoginError):
        auth.verify_telegram_login(params, now=NOW + 5)


# --------------------------------------------------------------------------- #
# API şekli
# --------------------------------------------------------------------------- #
def test_payment_slots_cover_every_label():
    """Renk varlığa sabit: her ödeme etiketinin bir yuvası olmalı."""
    labels = set(rpt.PAYMENT_TR.values()) | {"Belirsiz"}
    assert labels == set(api.PAYMENT_SLOTS), (
        "PAYMENT_TR ile PAYMENT_SLOTS ayrıştı — grafikte renkler kayar."
    )


def test_payment_slots_are_unique_and_in_range():
    slots = list(api.PAYMENT_SLOTS.values())
    assert sorted(slots) == sorted(set(slots)), "İki ödeme yöntemi aynı rengi alıyor."
    assert all(1 <= slot <= 8 for slot in slots), "Kategorik palet 8 yuva; üretilen renk yok."


def test_fold_tail_keeps_total():
    rows = [(f"T{i}", 1, Decimal("10.00")) for i in range(12)]
    folded, dropped = api._fold_tail(rows, 8)
    assert dropped == 4
    assert len(folded) == 9
    assert folded[-1][1] == 4
    assert sum((amount for _, _, amount in folded), Decimal("0.00")) == Decimal("120.00")


def test_fold_tail_noop_under_limit():
    rows = [(f"T{i}", 1, Decimal("10.00")) for i in range(5)]
    folded, dropped = api._fold_tail(rows, 8)
    assert dropped == 0
    assert folded == rows


def test_money_pair_has_number_and_tr_text():
    pair = api._money(Decimal("1234.50"))
    assert pair["value"] == 1234.5
    assert pair["text"] == "1.234,50 TL"


def test_money_pair_dashes_unknown():
    assert api._money(None, dash=True) == {"value": None, "text": "—"}
    # dash=False: bilinmeyen tutar toplamlarda sıfır sayılır
    assert api._money(None)["value"] == 0.0


def test_groups_shares_sum_to_hundred():
    rows = [("A", 1, Decimal("30.00")), ("B", 1, Decimal("70.00"))]
    items = api._groups(rows)
    assert pytest.approx(sum(item["share"] for item in items)) == 100.0


def test_groups_tolerate_empty():
    assert api._groups([]) == []
