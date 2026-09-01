"""Panel kimlik doğrulama — Telegram Login Widget + imzalı oturum çerezi.

Neden Telegram Login: yetki modeli zaten `personnel.telegram_user_id` + `Role`
üzerinden kurulu. Ayrı bir kullanıcı/şifre deposu açmak aynı yetkiyi iki yerde
tutmak olurdu; biri güncellenmeyip diğeri kalır ve Telegram'da yetkisi alınmış
biri panele girmeye devam ederdi. Tek kaynak `personnel` tablosu.

Ek bağımlılık yok: çerez imzası stdlib `hmac`/`hashlib` ile üretilir.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response

from app.config import settings
from app.core.enums import PANEL_ROLES as _PANEL_ROLES, Role

COOKIE_NAME = "haz_panel"
COOKIE_PATH = "/panel"

# Telegram'ın imzaladığı giriş verisi bu süreden eskiyse kabul edilmez —
# yakalanmış bir giriş bağlantısının sınırsız kullanılmasını engeller.
LOGIN_MAX_AGE_SECONDS = 86_400

# Panele yalnızca yönetici ve işletme sahibi girer; personel giremez.
# Tanım `core.enums`ta — services/staff da aynı kümeyi kullanıyor.
PANEL_ROLES = _PANEL_ROLES


class LoginError(Exception):
    """Girişin neden reddedildiğini kullanıcıya gösterilebilir biçimde taşır."""


@dataclass(frozen=True)
class PanelUser:
    id: int
    telegram_user_id: int
    name: str
    role: Role

    @property
    def is_admin(self) -> bool:
        return self.role is Role.admin

    @property
    def role_label(self) -> str:
        return "İşletme sahibi" if self.is_admin else "Yönetici"


# --------------------------------------------------------------------------- #
# İmzalama
# --------------------------------------------------------------------------- #
def _secret() -> bytes:
    raw = settings.panel_session_secret
    if not raw or raw == "change-me":
        # Depoda duran sabit varsayılanla çerez imzalamak, .env.example'ı görmüş
        # herkese oturum üretme yetkisi verirdi. Bot token'ı zaten zorunlu ve
        # kuruluma özel bir gizli değer — imzayı ondan türetiyoruz.
        raw = "haz-panel-session:" + settings.telegram_bot_token
    return hashlib.sha256(raw.encode()).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(body: str) -> str:
    return _b64e(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())


def sign_session(user: PanelUser, *, now: float | None = None) -> str:
    """Kullanıcıyı süreli, imzalı bir çerez değerine çevirir."""
    exp = int((now if now is not None else time.time()) + settings.panel_session_hours * 3600)
    payload = {
        "uid": user.id,
        "tg": user.telegram_user_id,
        "name": user.name,
        "role": user.role.value,
        "exp": exp,
    }
    body = _b64e(
        json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
    )
    return f"{body}.{_mac(body)}"


def read_session(token: str | None, *, now: float | None = None) -> PanelUser | None:
    """Çerezi doğrular. Bozuk/süresi geçmiş/yetkisiz her durumda None döner."""
    if not token or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    if not hmac.compare_digest(sig, _mac(body)):
        return None
    try:
        payload = json.loads(_b64d(body))
        role = Role(payload["role"])
        exp = int(payload["exp"])
        uid = int(payload["uid"])
        tg = int(payload["tg"])
        name = str(payload["name"])
    except (ValueError, KeyError, TypeError):
        return None
    if exp < (now if now is not None else time.time()):
        return None
    # Rol çerez yazıldıktan sonra kısıtlanmış olabilir; her okumada kapıyı kontrol et.
    if role not in PANEL_ROLES:
        return None
    return PanelUser(id=uid, telegram_user_id=tg, name=name, role=role)


# --------------------------------------------------------------------------- #
# Telegram Login Widget doğrulaması
# --------------------------------------------------------------------------- #
def verify_telegram_login(params: dict[str, str], *, now: float | None = None) -> int:
    """Widget'ın gönderdiği veriyi doğrular ve Telegram user_id döndürür.

    Telegram'ın şeması: secret = SHA256(bot_token), imza =
    HMAC-SHA256(secret, alfabetik sıralı "anahtar=değer" satırları).
    """
    if not settings.telegram_bot_token:
        raise LoginError("Bot token tanımsız — panel girişi kapalı.")

    given = params.get("hash", "")
    fields = {k: v for k, v in params.items() if k != "hash"}
    if not given or "id" not in fields or "auth_date" not in fields:
        raise LoginError("Telegram giriş verisi eksik.")

    check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hashlib.sha256(settings.telegram_bot_token.encode()).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(given, expected):
        raise LoginError("Telegram imzası doğrulanamadı.")

    try:
        auth_date = int(fields["auth_date"])
        telegram_user_id = int(fields["id"])
    except ValueError:
        raise LoginError("Telegram giriş verisi bozuk.") from None

    if (now if now is not None else time.time()) - auth_date > LOGIN_MAX_AGE_SECONDS:
        raise LoginError("Giriş bağlantısının süresi doldu, tekrar deneyin.")

    return telegram_user_id


# --------------------------------------------------------------------------- #
# Çerez / istek yardımcıları
# --------------------------------------------------------------------------- #
def attach_session(response: Response, user: PanelUser) -> None:
    response.set_cookie(
        COOKIE_NAME,
        sign_session(user),
        max_age=settings.panel_session_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=settings.panel_cookie_secure,
        path=COOKIE_PATH,
    )


def clear_session(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)


def current_user(request: Request) -> PanelUser | None:
    return read_session(request.cookies.get(COOKIE_NAME))


async def require_api_user(request: Request) -> PanelUser:
    """API endpoint'leri için bağımlılık — oturum yoksa 401 (yönlendirme yok)."""
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Oturum bulunamadı veya süresi doldu.")
    return user
