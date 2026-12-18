"""Personel yönetimi — panelden Telegram numarasıyla kişi ekleme.

Bugüne kadar sisteme kişi eklemenin tek yolu `.env`'deki `BOOTSTRAP_ADMIN_IDS`
idi: sunucuya girip dosya düzenlemek gerekiyordu. Ortak/çalışan eklemek
sıradan bir iş, sunucu erişimi istememeli.

Neden Telegram **numarası** (ID), kullanıcı adı değil: Bot API'si kullanıcı
adından kimliğe güvenilir bir çeviri vermiyor (bot yalnızca kendisiyle
konuşmuş kişileri tanır) ve kullanıcı adı değiştirilebilir, ID değişmez.
Kişi bota `/start` yazınca bot ona ID'sini söylüyor — akış bu.

İki koruma bu modülün asıl işi:

1. **Yalnızca admin yönetebilir.** Yönetici (manager) kişi ekleyip rol
   değiştirebilse kendini admin yapabilirdi; yetki yükseltmeyi yetkinin
   kendisiyle yapmak, yetki diye bir şey bırakmaz.
2. **Son admin kilitlenemez.** Kendini pasifleştiren ya da rolünü düşüren tek
   admin, sisteme girilemez hâle getirirdi — panele de bota da. Bu durum
   engelleniyor ve **sebebi söylenerek** reddediliyor.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import PANEL_ROLES, Role
from app.db.models import AuditLog, Personnel
from app.services import expense as expense_svc

logger = logging.getLogger(__name__)

ROLE_TR: dict[Role, str] = {
    Role.admin: "İşletme sahibi",
    Role.manager: "Yönetici",
    Role.staff: "Personel",
}

ROLE_HELP: dict[Role, str] = {
    Role.admin: "Her şeyi yapar: personel yönetir, arşivler, temizler.",
    Role.manager: "Panele girer, fiş onaylar, rapor alır. Personel yönetemez.",
    Role.staff: "Yalnızca Telegram: fiş gönderir, ödeme şekli seçer. Panele giremez.",
}


@dataclass
class StaffRow:
    id: int
    telegram_user_id: int
    name: str
    role: Role
    is_active: bool
    receipts: int
    is_self: bool

    @property
    def can_login(self) -> bool:
        return self.is_active and self.role in PANEL_ROLES


async def _active_admins(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            select(func.count(Personnel.id)).where(
                Personnel.role == Role.admin, Personnel.is_active.is_(True)
            )
        )
        or 0
    )


async def listing(session: AsyncSession, *, viewer_id: int) -> list[StaffRow]:
    """Tüm personel — yüklediği fiş sayısıyla.

    Fiş sayısı bilerek gösteriliyor: birini pasifleştirirken "bu kişi 40 fiş
    yüklemiş" bilgisi kararı değiştirir, ve kayıtların kime ait olduğu
    silinmediği için geçmiş korunuyor.
    """
    rows = (
        await session.execute(
            select(
                Personnel,
                select(func.count(AuditLog.id))
                .where(AuditLog.actor_id == Personnel.id, AuditLog.action == "upload")
                .scalar_subquery(),
            ).order_by(Personnel.is_active.desc(), Personnel.role, Personnel.name)
        )
    ).all()

    return [
        StaffRow(
            id=person.id,
            telegram_user_id=person.telegram_user_id,
            name=person.name,
            role=person.role,
            is_active=person.is_active,
            receipts=int(uploads or 0),
            is_self=person.id == viewer_id,
        )
        for person, uploads in rows
    ]


def parse_telegram_id(raw) -> int:
    """Formdan gelen Telegram numarasını doğrular.

    Tahmin yok: harf, boşluk ya da `@kullaniciadi` girildiğinde hata veriyor.
    Sessizce 0'a çevirmek, kimsenin giriş yapamayacağı bir kayıt üretirdi.
    """
    text = str(raw or "").strip().replace(" ", "")
    if text.startswith("@"):
        raise ValueError(
            "Kullanıcı adı değil **numara** gerekiyor. Kişi bota /start yazınca "
            "bot ona numarasını söylüyor."
        )
    if not text.isdigit():
        raise ValueError("Telegram numarası yalnızca rakamlardan oluşur.")
    value = int(text)
    if value <= 0:
        raise ValueError("Telegram numarası geçersiz.")
    return value


def parse_role(raw) -> Role:
    try:
        return Role(str(raw or "").strip())
    except ValueError:
        raise ValueError("Rol geçersiz.")


@dataclass
class StaffResult:
    message: str
    reactivated: bool = False


async def add(
    session: AsyncSession,
    *,
    telegram_id,
    name: str,
    role,
    actor: Personnel,
) -> StaffResult:
    """Yeni kişi ekler; aynı numara pasif duruyorsa yeniden etkinleştirir."""
    telegram_user_id = parse_telegram_id(telegram_id)
    new_role = parse_role(role)
    display = (name or "").strip()
    if not display:
        raise ValueError("İsim gerekli.")
    if len(display) > 128:
        display = display[:128]

    from app.platform.runtime import lock_staff, ensure_seat
    await lock_staff(session)
    existing = await session.scalar(
        select(Personnel).where(Personnel.telegram_user_id == telegram_user_id)
    )
    if existing is not None:
        if existing.is_active:
            raise ValueError(
                f"Bu numara zaten kayıtlı: {existing.name} "
                f"({ROLE_TR.get(existing.role, existing.role.value)})."
            )
        await ensure_seat(session)
        # Pasif kayıt yeniden açılıyor: yeni satır yaratmak, kişinin geçmişini
        # (yüklediği fişler, denetim kaydı) ikinci bir kimliğe bölerdi.
        existing.is_active = True
        existing.name = display
        existing.role = new_role
        await expense_svc.audit(
            session, actor_id=actor.id, action="staff_reactivate", receipt_id=None,
            old={"personnel_id": existing.id},
            new={"name": display, "role": new_role.value}, source="panel",
        )
        await session.commit()
        return StaffResult(
            message=f"{display} yeniden etkinleştirildi ({ROLE_TR[new_role]}).",
            reactivated=True,
        )

    await ensure_seat(session)
    person = Personnel(
        telegram_user_id=telegram_user_id,
        name=display,
        role=new_role,
        is_active=True,
    )
    session.add(person)
    await session.flush()
    await expense_svc.audit(
        session, actor_id=actor.id, action="staff_add", receipt_id=None,
        old=None,
        new={"telegram_user_id": telegram_user_id, "name": display, "role": new_role.value},
        source="panel",
    )
    await session.commit()
    logger.warning(
        "Personel eklendi (%s): %s / %s / %s",
        actor.name, display, new_role.value, telegram_user_id,
    )
    return StaffResult(message=f"{display} eklendi ({ROLE_TR[new_role]}).")


async def update(
    session: AsyncSession,
    personnel_id: int,
    *,
    actor: Personnel,
    role=None,
    is_active=None,
    name: str | None = None,
) -> StaffResult:
    """Rol / etkinlik / isim güncellemesi — son admini kilitlemeye izin vermez."""
    from app.platform.runtime import lock_staff, ensure_seat
    await lock_staff(session)
    person = await session.get(Personnel, personnel_id)
    if person is None:
        raise ValueError("Kişi bulunamadı.")

    changes: list[str] = []
    old = {"role": person.role.value, "is_active": person.is_active, "name": person.name}

    new_role = parse_role(role) if role is not None else person.role
    new_active = person.is_active if is_active is None else bool(is_active)
    if new_active and not person.is_active:
        await ensure_seat(session)

    # Son admin koruması: bu değişiklik sonrası aktif admin kalmıyorsa reddet.
    losing_admin = person.role is Role.admin and person.is_active and (
        new_role is not Role.admin or not new_active
    )
    if losing_admin and await _active_admins(session) <= 1:
        raise ValueError(
            "Bu son aktif işletme sahibi. Rolünü düşürmek ya da pasifleştirmek "
            "sistemi kimsenin yönetemeyeceği hâle getirir. Önce başka bir kişiyi "
            "işletme sahibi yapın."
        )

    if name is not None and name.strip() and name.strip() != person.name:
        person.name = name.strip()[:128]
        changes.append("isim")
    if new_role is not person.role:
        person.role = new_role
        changes.append("rol")
    if new_active != person.is_active:
        person.is_active = new_active
        changes.append("etkin" if new_active else "pasif")

    if not changes:
        return StaffResult(message="Değişiklik yok.")

    await expense_svc.audit(
        session, actor_id=actor.id, action="staff_update", receipt_id=None,
        old=old,
        new={"role": person.role.value, "is_active": person.is_active, "name": person.name},
        source="panel",
    )
    await session.commit()
    logger.warning(
        "Personel güncellendi (%s): %s -> %s", actor.name, person.name, ", ".join(changes)
    )

    detail = f"{person.name}: " + ", ".join(changes) + " güncellendi"
    if not person.is_active:
        detail += " — artık ne panele ne bota erişebilir"
    elif person.role not in PANEL_ROLES:
        detail += " — panele giremez, yalnızca Telegram"
    return StaffResult(message=detail + ".")
