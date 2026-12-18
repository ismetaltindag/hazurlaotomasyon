"""Panel HTTP yüzeyi — HTML kabuğu, giriş akışı ve JSON API.

Sayfa şablonları `templates/` altında düz HTML; şablon motoru eklemedik çünkü
tek yaptığı iş birkaç placeholder doldurmak (yeni bağımlılık, ek yüzey). Veri
tarayıcıya HTML'e gömülerek değil, `/panel/api/ozet` üzerinden gidiyor.
"""
from __future__ import annotations

import hmac
import logging
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.enums import (
    MergeStatus,
    PaymentMethod,
    ReceiptKind,
    ReceiptStatus,
    Role,
)
from app.db.models import (
    ExpenseRecord,
    Payment,
    Personnel,
    Receipt,
    SupplierMergeSuggestion,
)
from app.db.session import get_session
from app.services import archive
from app.services import bulk_import
from app.services import curation
from app.services import expense as svc
from app.services import income
from app.services import ledger, management_report
from app.services import menu_import
from app.services import report as rpt
from app.services import staff
from app.services import supplier_registry as registry
from app.services import sheets
from app.vision.schema_income import INCOME_PROFILE
from app.web import api, auth

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/panel", tags=["panel"])
from app.web.closing import router as closing_router
from app.web.recipe_workflow import router as recipe_workflow_router
router.include_router(closing_router)
router.include_router(recipe_workflow_router)
from app.web.statements import router as statement_router
router.include_router(statement_router)
from app.web.finance_report import router as finance_router
router.include_router(finance_router)

@router.get('/api/management-summary')
async def management_summary(
    month: str | None = None,
    user: auth.PanelUser = Depends(auth.require_api_user),
    session: AsyncSession = Depends(get_session),
):
    await auth.require_admin_personnel(session, user)
    try:
        payload = await management_report.build_summary(session, month=month)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})


TEMPLATES = Path(__file__).parent / "templates"

# Giriş sayfasında gösterilecek hata metinleri. Sunucu tarafında koda
# eşlenir — kullanıcıdan gelen metni sayfaya basmıyoruz.
ONLY_ADMIN = "Bu işlem yalnızca işletme sahibi (admin) içindir."

# Kayıtları veritabanından silmek için elle yazılması gereken onay metni.
# Türkçe ve tam cümle: "SIL" gibi kısa bir kelime yanlışlıkla da yazılabilir.
CLEANUP_CONFIRM = "SILMEYI ONAYLIYORUM"

LOGIN_ERRORS: dict[str, str] = {
    "imza": "Telegram girişi doğrulanamadı. Lütfen tekrar deneyin.",
    "sure": "Giriş bağlantısının süresi doldu. Lütfen tekrar deneyin.",
    "eksik": "Telegram giriş verisi eksik geldi.",
    "kayit": "Bu Telegram hesabı personel listesinde bulunamadı ya da pasif.",
    "yetki": "Panele yalnızca yönetici ve işletme sahibi girebilir.",
    "sifre": "Şifre hatalı.",
    "kapali": "Panel girişi yapılandırılmamış.",
}

# Panel sayfası kendi kaynakları dışında hiçbir şey yüklemez.
CSP_PANEL = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# Giriş sayfası Telegram'ın widget script'ini ve oauth iframe'ini yükler.
CSP_LOGIN = (
    "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; "
    "img-src 'self' data: https://t.me; connect-src 'self'; "
    "frame-src https://oauth.telegram.org; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


def _render(name: str, replacements: dict[str, str], *, csp: str) -> HTMLResponse:
    html = (TEMPLATES / name).read_text(encoding="utf-8")
    for key, value in replacements.items():
        html = html.replace("{{" + key + "}}", value)
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": csp,
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            # Panelde para verisi var; ara katmanlar önbelleğe almasın.
            "Cache-Control": "no-store",
        },
    )


@lru_cache(maxsize=1)
def _vision_provider():
    """Paneldeki toplu içe aktarma için tek Claude istemcisi.

    **Tembel** kuruluyor: `ClaudeVisionProvider()` import anında yaratılsa
    testler `routes`u import ederken API anahtarı arardı. `lru_cache` ile de
    her istekte yeni bir HTTP istemcisi açılmıyor.
    """
    from app.vision.claude_provider import ClaudeVisionProvider

    return ClaudeVisionProvider()


def _parse_cutoff(value: str) -> date | None:
    """"2026-09-01" -> date. Boşsa içinde bulunulan ayın 1'i.

    Geçersiz bir tarihte **varsayılana düşmüyor**, None döner: "1 Eylül"
    yazmak isteyip yanlış yazan biri için sessizce başka bir tarihi silmek,
    hata vermekten çok daha kötü.
    """
    if not value.strip():
        return datetime.now(timezone.utc).astimezone(rpt.TZ).date().replace(day=1)
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _login_redirect(code: str) -> RedirectResponse:
    return RedirectResponse(f"/panel/giris?hata={code}", status_code=303)


# --------------------------------------------------------------------------- #
# Sayfalar
# --------------------------------------------------------------------------- #
@router.get("", response_class=HTMLResponse)
async def panel_page(request: Request, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    user = await auth.current_user(request, session)
    if user is None:
        return RedirectResponse("/panel/giris", status_code=303)
    return _render(
        "panel.html",
        {
            "USER_NAME": _escape(user.name),
            "USER_ROLE": _escape(user.role_label),
            # İki işletme ayrı kurulum olarak çalışıyor (ortak DB yok); iki
            # sekme açıkken hangisine bakıldığını söyleyen tek şey bu.
            "BUSINESS": _escape(settings.business_name),
            "PLATFORM_ENABLED": "true" if settings.platform_control_url else "false",
        },
        csp=CSP_PANEL,
    )


@router.get("/giris", response_class=HTMLResponse)
async def login_page(request: Request, hata: str = "", session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    if await auth.current_user(request, session) is not None:
        return RedirectResponse("/panel", status_code=303)

    widget_ready = bool(settings.telegram_bot_username and settings.panel_auth_url)
    return _render(
        "login.html",
        {
            "BUSINESS": _escape(settings.business_name),
            "ERROR": _escape(LOGIN_ERRORS.get(hata, "")),
            "BOT_USERNAME": _escape(settings.telegram_bot_username),
            "AUTH_URL": _escape(settings.panel_auth_url),
            "WIDGET_HIDDEN": "" if widget_ready else "hidden",
            "WIDGET_MISSING_HIDDEN": "hidden" if widget_ready else "",
            "DEV_HIDDEN": "" if settings.panel_dev_password else "hidden",
        },
        csp=CSP_LOGIN,
    )


@router.get("/cikis")
async def logout() -> RedirectResponse:
    response = RedirectResponse("/panel/giris", status_code=303)
    auth.clear_session(response)
    return response


# --------------------------------------------------------------------------- #
# Giriş akışı
# --------------------------------------------------------------------------- #
@router.get("/auth/telegram")
async def telegram_callback(
    request: Request, session: AsyncSession = Depends(get_session)
) -> RedirectResponse:
    try:
        telegram_user_id = auth.verify_telegram_login(dict(request.query_params))
    except auth.LoginError as exc:
        code = {
            "Giriş bağlantısının süresi doldu, tekrar deneyin.": "sure",
            "Telegram giriş verisi eksik.": "eksik",
        }.get(str(exc), "imza")
        logger.warning("Panel girişi reddedildi: %s", exc)
        return _login_redirect(code)

    person = await svc.get_active_personnel(session, telegram_user_id)
    if person is None:
        logger.warning("Panel girişi: tanımsız/pasif Telegram id %s", telegram_user_id)
        return _login_redirect("kayit")
    if person.role not in auth.PANEL_ROLES:
        logger.warning("Panel girişi: yetersiz rol (%s) id %s", person.role, telegram_user_id)
        return _login_redirect("yetki")

    user = auth.PanelUser(
        id=person.id,
        telegram_user_id=person.telegram_user_id,
        name=person.name,
        role=person.role,
    )
    response = RedirectResponse("/panel", status_code=303)
    await svc.audit(session, actor_id=person.id, action="panel_login", new={"method":"telegram"}, source="panel")
    await session.commit()
    auth.attach_session(response, user)
    logger.info("Panel girişi: %s (%s)", person.name, person.role.value)
    return response


@router.post("/auth/dev")
async def dev_login(
    request: Request, session: AsyncSession = Depends(get_session)
) -> JSONResponse:
    """Lokal geliştirme girişi — Telegram domaini gerektirmez.

    `PANEL_DEV_PASSWORD` boşsa endpoint yoktur (404). Doluysa oturum, sistemdeki
    ilk aktif admin adına açılır.
    """
    if not settings.panel_dev_password:
        raise HTTPException(status_code=404, detail="Kapalı.")

    body = await request.json()
    given = str(body.get("password", ""))
    if not hmac.compare_digest(given, settings.panel_dev_password):
        return JSONResponse({"error": LOGIN_ERRORS["sifre"]}, status_code=401)

    person = await svc.get_first_panel_user(session)
    if person is None:
        return JSONResponse(
            {"error": "Sistemde yönetici/admin tanımlı değil (BOOTSTRAP_ADMIN_IDS)."},
            status_code=409,
        )

    user = auth.PanelUser(
        id=person.id,
        telegram_user_id=person.telegram_user_id,
        name=person.name,
        role=person.role,
    )
    response = JSONResponse({"ok": True})
    await svc.audit(session, actor_id=person.id, action="panel_login", new={"method":"development"}, source="panel")
    await session.commit()
    auth.attach_session(response, user)
    logger.warning("Panel'e GELİŞTİRME ŞİFRESİYLE giriş yapıldı: %s", person.name)
    return response


# --------------------------------------------------------------------------- #
# JSON API
# --------------------------------------------------------------------------- #
def _check_period(period: str) -> None:
    if period not in rpt.PERIOD_LABELS:
        raise HTTPException(status_code=400, detail="Bilinmeyen dönem.")


@router.get("/api/gosterge")
async def dashboard(
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Yönetici dashboard'u. Dönem parametresi **yok**: KPI'lar mutlak
    (bugün / bu ay / geçen ayın aynı aralığı), aksiyon listesi ise dönemden
    bağımsız. Dönem seçicisine bağlamak, bekleyen işi filtrenin arkasında
    saklamak olurdu."""
    return JSONResponse(
        await api.build_dashboard(session), headers={"Cache-Control": "no-store"}
    )


@router.get("/api/ozet")
async def summary(
    period: str = "this_month",
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    _check_period(period)
    payload = await api.build_summary(session, period)
    payload["user"] = {"name": user.name, "role": user.role_label}
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/api/tedarikciler")
async def suppliers(
    period: str = "this_month",
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    _check_period(period)
    return JSONResponse(
        await api.build_suppliers(session, period), headers={"Cache-Control": "no-store"}
    )


@router.get("/api/receteler")
async def recipes(
    period: str = "this_month",
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    _check_period(period)
    return JSONResponse(
        await api.build_recipes(session, period), headers={"Cache-Control": "no-store"}
    )


@router.get("/api/urunler")
async def products(
    period: str = "this_month",
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    _check_period(period)
    return JSONResponse(
        await api.build_products(session, period), headers={"Cache-Control": "no-store"}
    )


# --------------------------------------------------------------------------- #
# Personel yönetimi (yalnızca admin)
# --------------------------------------------------------------------------- #
_require_admin = auth.require_admin_personnel


@router.get("/api/personel")
async def staff_list(
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    person = await _require_admin(session, user)
    rows = await staff.listing(session, viewer_id=person.id)
    return JSONResponse(
        {
            "roles": [
                {
                    "value": role.value,
                    "label": staff.ROLE_TR[role],
                    "help": staff.ROLE_HELP[role],
                    "can_login": role in auth.PANEL_ROLES,
                }
                for role in (Role.admin, Role.manager, Role.staff)
            ],
            "people": [
                {
                    "id": r.id,
                    "telegram_user_id": str(r.telegram_user_id),
                    "name": r.name,
                    "role": r.role.value,
                    "role_label": staff.ROLE_TR[r.role],
                    "is_active": r.is_active,
                    "can_login": r.can_login,
                    "receipts": r.receipts,
                    "is_self": r.is_self,
                }
                for r in rows
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/personel")
async def staff_add(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    person = await _require_admin(session, user)
    body = await request.json()
    try:
        result = await staff.add(
            session,
            telegram_id=body.get("telegram_user_id"),
            name=str(body.get("name", "")),
            role=body.get("role"),
            actor=person,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "message": result.message})


@router.patch("/api/personel/{personnel_id}")
async def staff_update(
    personnel_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    person = await _require_admin(session, user)
    body = await request.json()
    try:
        result = await staff.update(
            session,
            personnel_id,
            actor=person,
            role=body.get("role"),
            is_active=body.get("is_active"),
            name=body.get("name"),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    return JSONResponse({"ok": True, "message": result.message})


@router.get("/api/duzeltme")
async def curation_queue(
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Düzeltme kuyruğu — kategorisiz kayıtlar ve eşleşmeyen malzemeler."""
    return JSONResponse(
        await api.build_curation(session), headers={"Cache-Control": "no-store"}
    )


@router.post("/api/kategori-ata")
async def assign_category(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Bir tedarikçinin kategorisiz kayıtlarına toplu kategori atar."""
    person = await _acting_personnel(session, user)
    body = await request.json()
    try:
        result = await curation.assign_category(
            session,
            receipt_ids=[int(i) for i in body.get("receipt_ids", [])],
            category_id=int(body.get("category_id")),
            actor=person,
            set_supplier_default=bool(body.get("set_default")),
        )
    except (TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    message = f"{result.updated} kayda \"{result.category_label}\" atandı"
    if result.supplier_default_set:
        message += " · tedarikçinin varsayılanı da yazıldı, sonraki fişler otomatik"
    return JSONResponse({"ok": True, "message": message, "updated": result.updated})


@router.post("/api/malzeme-esle")
async def link_ingredient(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Reçete malzemesini ürün kartına bağlar — aynı adı taşıyan her satırı."""
    person = await _acting_personnel(session, user)
    body = await request.json()
    try:
        result = await curation.link_ingredient(
            session,
            raw_name=str(body.get("raw_name", "")),
            product_id=int(body.get("product_id")),
            actor=person,
        )
    except (TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    message = (
        f"\"{result.raw_name}\" → {result.product_name} "
        f"({result.rows_linked} satır bağlandı)"
    )
    if result.alias_created:
        message += " · takma ad yazıldı, bu yazım bir daha sorulmayacak"
    return JSONResponse({"ok": True, "message": message})


@router.post("/api/urun/{product_id}/elle-fiyat")
async def set_manual_price(
    product_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Ürün kartına elle referans fiyat. Boş fiyat = temizle.

    Bu fiyat belgeden gelenin **yerine geçmez**; yalnızca hiç belge fiyatı
    yokken kullanılır ve "elle" olarak etiketlenir.
    """
    person = await _acting_personnel(session, user)
    body = await request.json()
    try:
        result = await curation.set_manual_price(
            session,
            product_id,
            actor=person,
            price=body.get("price"),
            unit=body.get("unit"),
            vat_included=bool(body.get("vat_included", True)),
            vat_percent=body.get("vat_percent"),
            note=body.get("note"),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if result.cleared:
        return JSONResponse(
            {"ok": True, "message": f"{result.product_name}: elle fiyat kaldırıldı."}
        )
    basis = "KDV dahil" if result.vat_included else "KDV hariç"
    return JSONResponse(
        {
            "ok": True,
            "message": (
                f"{result.product_name}: {rpt.money(result.unit_price)}"
                + (f" / {result.unit}" if result.unit else "")
                + f" · {basis} · KDV %{result.vat_percent:g}"
            ),
        }
    )


@router.post("/api/tedarikci-birlestir")
async def decide_merge(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """"Aynı firma mı?" kararı — Telegram butonlarıyla aynı sonucu doğurur."""
    person = await _acting_personnel(session, user)
    body = await request.json()
    suggestion_id = body.get("suggestion_id")
    accept = bool(body.get("accept"))
    if suggestion_id is None:
        raise HTTPException(status_code=400, detail="Öneri seçilmedi.")

    suggestion = await session.get(SupplierMergeSuggestion, int(suggestion_id))
    if suggestion is None:
        raise HTTPException(status_code=404, detail="Tedarikçi önerisi bulunamadı.")
    if suggestion.status is not MergeStatus.pending:
        # İki yönetici aynı anda basmış olabilir; ikincisi sessizce ezmesin.
        # Telegram akışındaki aynı koruma.
        return JSONResponse(
            {"error": "Bu tedarikçi sorusu daha önce karara bağlanmış."},
            status_code=409,
        )

    if accept:
        try:
            target, source_name = await registry.accept_merge(session, suggestion, person)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        message = f"Birleştirildi: “{source_name}” → “{target.name}”"
    else:
        await registry.reject_merge(session, suggestion, person)
        message = "Ayrı firma olarak tutuldu. Bu çift bir daha sorulmayacak."
    return JSONResponse({"ok": True, "message": message})


# Yüklenen dosya için üst sınır. Menü Excel'i gerçek veride ~26 KB; 5 MB
# fazlasıyla bol ve 2 GB'lık sunucuda belleği koruyor (openpyxl dosyayı
# tamamen bellekte açıyor).
MAX_IMPORT_BYTES = 5 * 1024 * 1024


@router.post("/api/fatura-ice-aktar")
async def import_invoices(
    dosya: UploadFile = File(...),
    odeme: str = Form(""),
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """ZIP içindeki e-fatura PDF'lerini toplu içe aktarır (arka planda).

    Her belge normal fiş akışından geçiyor: mükerrer kontrolü → Claude okuma →
    gider taslağı → onay kuyruğu. Excel'den kayıt üretmenin aksine belge
    saklanıyor ve satır kalemleri çıkıyor.

    İş arka planda sürüyor; ilerleme `GET` ile sorgulanıyor. Yarıda kesilirse
    aynı ZIP tekrar yüklenebilir — işlenmiş dosyalar hash'ten atlanır.
    """
    person = await _acting_personnel(session, user)
    if person.role not in auth.PANEL_ROLES:
        raise HTTPException(status_code=403, detail=ONLY_MANAGERS)

    name = (dosya.filename or "").lower()
    if not name.endswith(".zip"):
        return JSONResponse(
            {"error": "Yalnızca .zip dosyası kabul ediliyor."}, status_code=400
        )

    payment = None
    if odeme.strip():
        try:
            payment = PaymentMethod(odeme.strip())
        except ValueError:
            return JSONResponse({"error": "Ödeme şekli geçersiz."}, status_code=400)

    content = await dosya.read()
    try:
        job = await bulk_import.start(
            content,
            actor_id=person.id,
            actor_name=person.name,
            default_payment=payment,
            provider=_vision_provider(),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    logger.warning(
        "Toplu fatura içe aktarma başladı (%s): %s dosya", person.name, job.total
    )
    return JSONResponse({"ok": True, "job": job.as_dict()})


@router.post("/api/fatura-ice-aktar/yine-ekle")
async def force_add_invoice(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Mükerrer diye atlanmış bir faturayı kullanıcının isteğiyle ekler.

    Karar kullanıcının: aynı tedarikçiden aynı gün aynı tutarda iki gerçek
    fatura olabilir. Sistem atlamayı varsayılan yapıyor ama kapıyı kapatmıyor.
    """
    person = await _acting_personnel(session, user)
    if person.role not in auth.PANEL_ROLES:
        raise HTTPException(status_code=403, detail=ONLY_MANAGERS)

    body = await request.json()
    payment = None
    if str(body.get("odeme", "")).strip():
        try:
            payment = PaymentMethod(str(body["odeme"]).strip())
        except ValueError:
            return JSONResponse({"error": "Ödeme şekli geçersiz."}, status_code=400)

    try:
        result = await bulk_import.force_add(
            str(body.get("is_id", "")),
            str(body.get("dosya", "")),
            actor_id=person.id,
            default_payment=payment,
            provider=_vision_provider(),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)

    logger.warning(
        "Mükerrer fatura kullanıcı kararıyla eklendi (%s): %s -> %s",
        person.name, result.name, result.status,
    )
    job = bulk_import.get_job(str(body.get("is_id", "")))
    return JSONResponse(
        {
            "ok": True,
            "result": {"name": result.name, "status": result.status,
                       "detail": result.detail, "receipt_id": result.receipt_id},
            "job": job.as_dict() if job else None,
        }
    )


@router.get("/api/fatura-ice-aktar")
async def import_invoices_status(
    is_id: str = "",
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Süren ya da belirtilen içe aktarma işinin durumu."""
    job = bulk_import.get_job(is_id) if is_id else bulk_import.active_job()
    if job is None:
        return JSONResponse({"job": None}, headers={"Cache-Control": "no-store"})
    return JSONResponse({"job": job.as_dict()}, headers={"Cache-Control": "no-store"})


@router.post("/api/recete-ice-aktar")
async def import_recipes(
    dosya: UploadFile = File(...),
    uygula: bool = Form(False),
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Menü Excel'inden reçete içe aktarma.

    `uygula=false` **hiçbir şey yazmaz** ama raporu aynen üretir: panelin
    "önizle" adımı bu. Kuru çalıştırma ile gerçek çalıştırma arasında mantık
    farkı yok (`menu_import.apply(commit=...)`), olsaydı önizleme yanıltıcı
    olurdu.

    Dosya diske yazılmıyor, bellekten okunuyor — sunucuda kalıcı bir kopya
    bırakmanın faydası yok, arşivlenecek bir belge değil.
    """
    person = await _acting_personnel(session, user)
    if person.role not in auth.PANEL_ROLES:
        raise HTTPException(status_code=403, detail=ONLY_MANAGERS)

    name = (dosya.filename or "").lower()
    if not name.endswith((".xlsx", ".xlsm")):
        return JSONResponse(
            {"error": "Yalnızca .xlsx dosyası kabul ediliyor."}, status_code=400
        )

    content = await dosya.read()
    if not content:
        return JSONResponse({"error": "Dosya boş."}, status_code=400)
    if len(content) > MAX_IMPORT_BYTES:
        return JSONResponse(
            {
                "error": (
                    f"Dosya çok büyük ({len(content) / 1024 / 1024:.1f} MB). "
                    f"Sınır {MAX_IMPORT_BYTES // 1024 // 1024} MB."
                )
            },
            status_code=413,
        )

    try:
        data = menu_import.read_bytes(content)
    except Exception:
        logger.exception("Menü Excel'i okunamadı: %s", dosya.filename)
        return JSONResponse(
            {"error": "Dosya okunamadı. Menü şablonuna uygun bir .xlsx olmalı."},
            status_code=400,
        )

    if not data.recipes:
        return JSONResponse(
            {
                "error": (
                    "Dosyada reçete bulunamadı. “REÇETE” adlı bir sayfa ve "
                    "malzeme listeleri bekleniyor."
                ),
                "file_warnings": data.warnings,
            },
            status_code=400,
        )

    try:
        report = await menu_import.apply(session, data, commit=bool(uygula))
    except Exception:
        logger.exception("Reçete içe aktarma başarısız")
        await session.rollback()
        return JSONResponse(
            {"error": "İçe aktarma sırasında hata oluştu; hiçbir şey yazılmadı."},
            status_code=500,
        )

    if report.applied:
        logger.exception(
            "Reçete içe aktarıldı (%s): %s", person.name, report.summary()
        )

    return JSONResponse(
        {
            "ok": True,
            "applied": report.applied,
            "summary": report.summary(),
            "read": {"recipes": len(data.recipes), "products": len(data.products)},
            "products_created": report.products_created,
            "recipes_created": report.recipes_created,
            "recipes_updated": report.recipes_updated,
            "items_linked": report.items_linked,
            "file_warnings": report.file_warnings,
            "quantity_problems": report.quantity_problems[:20],
            "quantity_problem_count": len(report.quantity_problems),
            # Eşleşmeyenler en çok kullanılandan başlayarak: "DOMATES 6
            # reçetede" satırı, tek reçetede geçen bir addan önce gelmeli.
            "unmatched": [
                {"name": name, "uses": uses, "suggestions": suggestions}
                for name, (uses, suggestions) in sorted(
                    report.unmatched.items(), key=lambda kv: -kv[1][0]
                )
            ],
        }
    )


@router.patch("/api/recete/{recipe_id}")
async def edit_recipe(
    recipe_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Menü fiyatı ve satış KDV oranı — food cost'un ikinci yarısı."""
    person = await _acting_personnel(session, user)
    body = await request.json()
    try:
        result = await curation.update_recipe(
            session,
            recipe_id,
            actor=person,
            menu_price=body.get("menu_price"),
            menu_vat_percent=body.get("menu_vat_percent"),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    if not result.changed:
        return JSONResponse({"ok": True, "message": "Değişiklik yok."})
    return JSONResponse(
        {
            "ok": True,
            "message": f"{result.recipe_name} güncellendi.",
            "menu_price": rpt.money(result.menu_price) if result.menu_price else "—",
        }
    )


@router.get("/api/temizlik")
async def cleanup_preview(
    before: str = "",
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Silinecek kayıtların önizlemesi. Yalnızca **admin** görebilir."""
    auth.require_admin_role(user)
    return JSONResponse(
        await api.build_cleanup(session, _parse_cutoff(before)),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/temizlik")
async def cleanup_run(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Arşiv üretir. **Varsayılan davranış silmez.**

    Geçmiş veri yıllık fiyat değişimi, tedarikçi karşılaştırması ve reçete
    maliyet geçmişi için gerekli; her ay silmek bu analizleri geri dönüşsüz
    olarak imkânsız kılıyor. Bu yüzden silme ayrı bir istek:
    `{"purge": true, "confirm": "SILMEYI ONAYLIYORUM"}`.

    Onay metni bir formalite değil: gövdeye `purge: true` yazması yeten bir
    uç nokta, yanlış tıklanan bir düğmeyle bir yılı götürebilirdi. Silme
    yolunda güvence yine **sıradadır**: arşiv üretilip diske yazılıp
    doğrulanmadan silme adımına hiç geçilmiyor.
    """
    auth.require_admin_role(user)

    person = await _acting_personnel(session, user)
    body = await request.json()
    cutoff = _parse_cutoff(str(body.get("before", "")))
    if cutoff is None:
        raise HTTPException(status_code=400, detail="Kesme tarihi geçersiz.")

    purge = bool(body.get("purge"))
    if purge and str(body.get("confirm", "")).strip() != CLEANUP_CONFIRM:
        return JSONResponse(
            {
                "error": (
                    "Silme onaylanmadı. Kayıtları veritabanından silmek için "
                    f"onay alanına tam olarak '{CLEANUP_CONFIRM}' yazılmalı. "
                    "Hiçbir şey yapılmadı."
                )
            },
            status_code=400,
        )

    try:
        if purge:
            result = await archive.archive_and_purge(session, cutoff, person)
        else:
            result = await archive.archive_only(session, cutoff, person)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except OSError:
        logger.exception("Arşiv yazılamadı; hiçbir kayıt silinmedi")
        return JSONResponse(
            {"error": "Arşiv diske yazılamadı. Hiçbir kayıt silinmedi."},
            status_code=500,
        )

    if result.purged:
        logger.warning(
            "Arşivle ve SİL: %s kayıt silindi (%s), arşiv %s",
            result.receipts, person.name, result.archive_name,
        )
    else:
        logger.info(
            "Arşiv alındı: %s kayıt (%s), arşiv %s — hiçbir kayıt silinmedi",
            result.receipts, person.name, result.archive_name,
        )
    return JSONResponse(
        {
            "ok": True,
            "purged": result.purged,
            "archive_name": result.archive_name,
            "download": f"/panel/arsiv/{result.archive_name}",
            "summary": result.summary(),
            "receipts": result.receipts,
            "files_archived": result.files_archived,
            "files_failed": result.files_failed,
            "sheets_error": result.sheets_error,
        }
    )


@router.get("/arsiv/{name}")
async def download_archive(
    name: str, request: Request,
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> FileResponse:
    """Arşiv indirme — oturum + dizin kökü doğrulanır.

    Ad kullanıcıdan geliyor; `resolve_archive` arşiv klasörünün dışına çıkışı
    engelliyor. Fiş görüntüsü servis eden uçtaki aynı kural.
    """
    auth.require_admin_role(user)

    try:
        path = archive.resolve_archive(name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Arşiv bulunamadı.")

    return FileResponse(
        path,
        media_type="application/zip",
        filename=path.name,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/gelirler")
async def incomes(
    period: str = "this_month",
    month: str | None = None,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    _check_period(period)
    try:
        payload = await api.build_incomes(session, period, month=month)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- #
# Fiş kuyruğu, detay, görsel ve eylemler
# --------------------------------------------------------------------------- #
_acting_personnel = auth.require_personnel


async def _notify(telegram_user_id: int, text: str) -> None:
    """Panelden alınan kararı Telegram'dan bildirir — sessiz başarısız olur.

    Bildirim gitmezse karar geçersiz olmaz; kayıt zaten DB'de kesinleşti.
    """
    try:
        from app.main import application  # döngüsel import olmasın diye burada

        await application.bot.send_message(chat_id=telegram_user_id, text=text)
    except Exception:  # noqa: BLE001
        logger.warning("Panel kararı Telegram'dan bildirilemedi: %s", telegram_user_id)


async def _sync_sheets(session: AsyncSession, receipt_id: int) -> str:
    """Onay/ret sonrası Google Sheets'i eşitler; kullanıcıya gösterilecek not."""
    if not sheets.is_enabled():
        return ""
    try:
        result = await sheets.sync_receipt(session, receipt_id)
    except sheets.SheetsError:
        return "Google Sheets'e yazılamadı; kayıt güvende, /senkronize ile tabloyu yenileyin."
    return {"yazıldı": "Google Sheets'e işlendi.", "silindi": "Google Sheets'ten kaldırıldı."}.get(
        result, ""
    )


@router.get("/api/kuyruk")
async def inbox(
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    return JSONResponse(await api.build_inbox(session), headers={"Cache-Control": "no-store"})


@router.get("/api/fis/{receipt_id}")
async def receipt_detail(
    receipt_id: int,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    detail = await api.build_detail(session, receipt_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Fiş bulunamadı.")
    return JSONResponse(detail, headers={"Cache-Control": "no-store"})


@router.get("/fis/{receipt_id}/gorsel")
async def receipt_image(
    receipt_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> FileResponse:
    """Fişin özgün görüntüsü — yalnızca oturum açmış yönetici görebilir.

    Dosyalar `storage/` altında ve statik olarak **serve edilmiyor**; tek yol
    burası. Yol DB'den geliyor ama yine de storage kökünün altında olduğu
    doğrulanıyor: bir gün oraya dışarıdan değer yazılırsa dosya sistemi
    gezilemesin.
    """
    await auth.require_api_user(request, session)

    receipt = await session.get(Receipt, receipt_id)
    if receipt is None or not receipt.file_path:
        raise HTTPException(status_code=404, detail="Görsel yok.")

    root = Path(settings.storage_dir).resolve()
    path = Path(receipt.file_path).resolve()
    if not path.is_file() or root not in path.parents:
        logger.warning("Fiş %s için görsel bulunamadı: %s", receipt_id, receipt.file_path)
        raise HTTPException(status_code=404, detail="Görsel dosyası bulunamadı.")

    return FileResponse(
        path,
        media_type=receipt.mime_type or "application/octet-stream",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.patch("/api/fis/{receipt_id}")
async def edit_receipt(
    receipt_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    person = await _acting_personnel(session, user)
    receipt = await session.get(Receipt, receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="Fiş bulunamadı.")

    try:
        changes = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Geçersiz istek gövdesi.") from None
    if not isinstance(changes, dict):
        raise HTTPException(status_code=400, detail="Geçersiz istek gövdesi.")

    try:
        if receipt.kind is ReceiptKind.income:
            changed, warnings = await income.apply_identity_edits(session, receipt, person, changes)
        else:
            changed, warnings = await svc.apply_edits(session, receipt, person, changes)
    except (svc.EditError, income.ReclassifyError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    note = ""
    if changed and receipt.kind is ReceiptKind.expense and (
        receipt.status == ReceiptStatus.approved or "status" in changed
    ):
        # Onaylı kayıt düzeltildiyse tablodaki satır artık yanlış — hemen tazele.
        note = await _sync_sheets(session, receipt_id)

    logger.info("Panel düzeltmesi: fiş %s, alanlar %s", receipt_id, list(changed))
    return JSONResponse(
        {
            "ok": True,
            "changed": list(changed),
            "warnings": warnings,
            "note": note,
            "detail": await api.build_detail(session, receipt_id),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/fis/{receipt_id}/iptal")
async def cancel_receipt(
    receipt_id: int, request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    from app.services import document_control

    person = await _acting_personnel(session, user)
    if await session.get(Receipt, receipt_id) is None:
        raise HTTPException(status_code=404, detail="Belge bulunamadı.")
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="Geçersiz istek gövdesi.") from None
    try:
        await document_control.cancel(session, receipt_id, person, reason=body.get("reason"))
    except svc.EditError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    note = await _sync_sheets(session, receipt_id)
    return JSONResponse({"ok": True, "note": note,
        "detail": await api.build_detail(session, receipt_id)},
        headers={"Cache-Control": "no-store"})


@router.post("/api/fis/{receipt_id}/gun-sonu")
async def reclassify_as_income(
    receipt_id: int,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Fiş olarak okunmuş belgeyi gün sonu (Z) raporuna çevirir.

    Telegram'daki "📊 Bu bir gün sonu raporu" düğmesiyle **aynı servisi**
    çağırıyor (`income.reclassify_as_income`); ikinci bir dönüştürme mantığı
    yok ki iki yerden farklı sonuç çıkmasın.

    Panele yalnızca yönetici/işletme sahibi girebiliyor (`PANEL_ROLES`), o
    yüzden onay/ret ile aynı yetki kapısı yeterli.
    """
    person = await _acting_personnel(session, user)
    receipt = await session.get(Receipt, receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="Fiş bulunamadı.")
    if receipt.kind is ReceiptKind.income:
        return JSONResponse(
            {"error": "Bu belge zaten gün sonu raporu olarak kayıtlı."},
            status_code=409,
        )

    result = income.cached_z_result(receipt)
    stored = svc.stored_file(receipt) if result is None else True
    if stored is None:
        return JSONResponse(
            {
                "error": "Belgenin dosyası diskte bulunamadı; gün sonu olarak "
                "okunamıyor."
            },
            status_code=409,
        )

    if result is None:
        content, mime_type = stored
    await session.commit()  # Do not hold a read transaction during the AI request.
    # Okuma önce, silme sonra: okuma patlarsa gider kaydı yerinde kalır.
    try:
        if result is None:
            result = await _vision_provider().extract(
                content=content, mime_type=mime_type, profile=INCOME_PROFILE
            )
    except Exception:  # noqa: BLE001 — sağlayıcı/ağ hatalarının hepsi
        logger.exception("Panelden gün sonu dönüştürmesi: okuma başarısız (fiş %s)", receipt_id)
        return JSONResponse(
            {"error": "Belge okunamadı; hiçbir kayıt değişmedi. Yeniden deneyin."},
            status_code=502,
        )

    try:
        person = await _acting_personnel(session, user)
        receipt = await session.get(Receipt, receipt_id, populate_existing=True)
        draft = await income.reclassify_as_income(session, receipt, person, result)
    except income.ReclassifyError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)

    # Gider kaydı silindi; tabloda kalan satır olmayan bir gideri gösterirdi.
    note = await _sync_sheets(session, receipt_id)
    logger.info("Panelden gün sonuna çevrildi: fiş %s (%s)", receipt_id, person.name)
    return JSONResponse(
        {
            "ok": True,
            "status": receipt.status.value,
            "warnings": draft.warnings,
            "document_label": draft.document_label,
            "message": income.draft_text(draft),
            "note": note,
            "detail": await api.build_detail(session, receipt_id),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/fis/{receipt_id}/karar")
async def decide_receipt(
    receipt_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Onay/ret — Telegram'daki butonlarla birebir aynı sonucu doğurur."""
    person = await _acting_personnel(session, user)
    receipt = await session.get(Receipt, receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail="Fiş bulunamadı.")

    body = await request.json()
    action = body.get("action")
    if action not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="Bilinmeyen karar.")

    if receipt.status != ReceiptStatus.pending_approval:
        return JSONResponse(
            {"error": f"Bu fiş onay bekleyen durumda değil ({receipt.status.value})."},
            status_code=409,
        )

    # Gün sonu raporu ayrı tabloya yazılıyor: gider onayı çalıştırılırsa fiş
    # "approved" olur ama `daily_incomes.approved_by` boş kalır — ciro onaylı
    # sayılmadığı için brüt kâr ve gelir ekranı sessizce eksik çalışırdı.
    if receipt.kind is ReceiptKind.income:
        if action == "approve":
            try:
                record = await income.approve(session, receipt, person)
            except income.ReclassifyError as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
            message = "Gün sonu raporunuz onaylandı. ✅"
            logger.info(
                "Panel kararı: gün sonu #%s onaylandı (%s), ciro %s",
                receipt_id,
                person.name,
                record.gross_total if record else None,
            )
        else:
            await svc.reject(session, receipt, person)
            message = "Gün sonu raporunuz reddedildi. ❌"
        uploader = await session.get(Personnel, receipt.uploader_id)
        if uploader:
            await _notify(uploader.telegram_user_id, message)
        return JSONResponse(
            {"ok": True, "status": receipt.status.value, "note": "",
             "detail": await api.build_detail(session, receipt_id)},
            headers={"Cache-Control": "no-store"},
        )

    expense = await session.scalar(
        select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt.id)
    )
    if action == "approve" and (expense is None or expense.payment_method is None):
        return JSONResponse(
            {"error": "Ödeme şekli seçilmeden onaylanamaz."}, status_code=409
        )

    if action == "approve":
        try:
            await svc.approve(session, receipt, person)
        except svc.EditError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        message = "Fişiniz onaylandı. ✅"
    else:
        await svc.reject(session, receipt, person)
        message = "Fişiniz reddedildi. ❌"

    note = await _sync_sheets(session, receipt_id)
    uploader = await session.get(Personnel, receipt.uploader_id)
    if uploader:
        await _notify(uploader.telegram_user_id, message)

    logger.info("Panel kararı: fiş %s -> %s (%s)", receipt_id, action, person.name)
    return JSONResponse(
        {"ok": True, "status": receipt.status.value, "note": note},
        headers={"Cache-Control": "no-store"},
    )


# --------------------------------------------------------------------------- #
# Cari hesap (yönetici + işletme sahibi)
# --------------------------------------------------------------------------- #
# Ödeme girişi personelde DEĞİL: bakiyeyi değiştiren bir işlem ve yanlış
# tedarikçiye girilen ödeme iki bakiyeyi birden bozar. Okuma da aynı kapıdan
# geçiyor — borç bilgisi ticari olarak hassas.


@router.get("/api/cari")
async def ledger_list(
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Tüm tedarikçilerin cari durumu."""
    await _acting_personnel(session, user)
    return JSONResponse(
        await api.build_ledger(session), headers={"Cache-Control": "no-store"}
    )


@router.get("/api/cari/{supplier_id}")
async def ledger_detail(
    supplier_id: int,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Tek tedarikçinin ekstresi — bakiyenin nasıl oluştuğu."""
    await _acting_personnel(session, user)
    try:
        payload = await api.build_ledger_detail(session, supplier_id)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post("/api/cari/odeme")
async def ledger_add_payment(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Ödeme kaydeder. Bakiye saklanmıyor, hareketlerden türetiliyor."""
    person = await _acting_personnel(session, user)
    body = await request.json()

    try:
        supplier_id = int(body.get("supplier_id") or 0)
    except (TypeError, ValueError):
        supplier_id = 0
    if supplier_id <= 0:
        return JSONResponse({"error": "Tedarikçi seçilmedi."}, status_code=400)

    method = None
    raw_method = str(body.get("method") or "").strip()
    if raw_method:
        try:
            method = PaymentMethod(raw_method)
        except ValueError:
            return JSONResponse({"error": "Ödeme şekli geçersiz."}, status_code=400)

    try:
        await ledger.add_payment(
            session,
            supplier_id=supplier_id,
            amount=body.get("amount"),
            actor=person,
            paid_on=body.get("paid_on"),
            method=method,
            note=body.get("note"),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    payload = await api.build_ledger_detail(session, supplier_id)
    payload["ok"] = True
    payload["message"] = "Ödeme kaydedildi."
    return JSONResponse(payload)


@router.post("/api/cari/borc")
async def ledger_add_debt(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    person = await _acting_personnel(session, user)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "Geçersiz kayıt."}, status_code=400)
    try:
        supplier_id = int(body.get("supplier_id") or 0)
        if supplier_id <= 0:
            raise ValueError("Tedarikçi seçilmedi.")
        if body.get("note") is not None and not isinstance(body["note"], str):
            raise ValueError("Açıklama metin olmalı.")
        await ledger.add_debt(
            session, supplier_id=supplier_id, amount=body.get("amount"),
            actor=person, incurred_on=body.get("paid_on"), note=body.get("note"),
        )
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    payload = await api.build_ledger_detail(session, supplier_id)
    payload.update(ok=True, message="Borç kaydedildi.")
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post("/api/cari/borc/{debt_id}/sil")
async def ledger_delete_debt(
    debt_id: int,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    person = await _require_admin(session, user)
    try:
        supplier_id = await ledger.delete_debt(session, debt_id, actor=person)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    payload = await api.build_ledger_detail(session, supplier_id)
    payload.update(ok=True, message="Borç kaydı silindi.")
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post("/api/cari/odeme/{payment_id}/sil")
async def ledger_delete_payment(
    payment_id: int,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Yanlış girilen ödemeyi siler.

    Satır gerçekten siliniyor; kaybolan bilgi yok çünkü denetim kaydı silinen
    ödemenin tamamını `old_value` içinde tutuyor (bkz. services/ledger.py).
    """
    person = await _require_admin(session, user)
    payment = await session.get(Payment, payment_id)
    supplier_id = payment.supplier_id if payment else None
    try:
        message = await ledger.delete_payment(session, payment_id, actor=person)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)

    payload = await api.build_ledger_detail(session, supplier_id)
    payload["ok"] = True
    payload["message"] = message
    return JSONResponse(payload)


@router.post("/api/cari/{supplier_id}/acilis")
async def ledger_opening_balance(
    supplier_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: auth.PanelUser = Depends(auth.require_api_user),
) -> JSONResponse:
    """Açılış bakiyesi yazar: "şu tarihte şu kadar borcum vardı".

    Tarih zorunlu ve hesabın merkezinde: o tarihten önceki fatura ve ödemeler
    bakiyenin içinde sayılıp tekrar toplanmıyor.
    """
    person = await _require_admin(session, user)
    body = await request.json()
    try:
        await ledger.set_opening_balance(
            session,
            supplier_id,
            amount=body.get("amount"),
            actor=person,
            as_of=body.get("as_of"),
            note=body.get("note"),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    payload = await api.build_ledger_detail(session, supplier_id)
    payload["ok"] = True
    payload["message"] = "Açılış bakiyesi kaydedildi."
    return JSONResponse(payload)


def _escape(text: str) -> str:
    """Şablona gömülen değerler için asgari HTML kaçışı."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# Product introduction uses the same panel authentication and audit services.
from pydantic import BaseModel, ConfigDict, Field
from fastapi import Query
from app.services import product as product_service


class ProductAliasInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_item_id: int = Field(gt=0)
    product_id: int = Field(gt=0)
    include_history: bool = False


class LineProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: int = Field(gt=0)
    remember_alias: bool = False
    include_history: bool = False
    quantity_raw: str | None = Field(default=None, min_length=1, max_length=64)


class NewProductInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_item_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=256)
    base_unit: str = Field(min_length=1, max_length=8)
    category_id: int | None = Field(default=None, gt=0)
    note: str | None = Field(default=None, max_length=255)
    include_history: bool = False
    quantity_raw: str | None = Field(default=None, min_length=1, max_length=64)


async def _product_manager(session, user):
    person = await auth.require_personnel(session, user)
    if person.role not in {Role.admin, Role.manager}:
        raise HTTPException(status_code=403, detail="Bu işlem için yönetici yetkisi gerekiyor.")
    return person


@router.get("/api/management/today")
async def management_today(session: AsyncSession = Depends(get_session),
                           user: auth.PanelUser = Depends(auth.require_api_user)):
    await _product_manager(session, user)
    return JSONResponse(await api.build_control_dashboard(session), headers={"Cache-Control": "no-store"})


@router.get("/api/urunler/tanitilmamis")
async def unmapped_products(offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                           session: AsyncSession = Depends(get_session),
                           user: auth.PanelUser = Depends(auth.require_api_user)):
    await _product_manager(session, user)
    return JSONResponse(await product_service.unmapped(session, offset=offset, limit=limit),
                        headers={"Cache-Control": "no-store"})


@router.get("/api/urunler/secenekler")
async def product_choices(q: str = Query("", max_length=120),
                          session: AsyncSession = Depends(get_session),
                          user: auth.PanelUser = Depends(auth.require_api_user)):
    await _product_manager(session, user)
    from app.services.units import BASE_UNITS
    return JSONResponse({"products": await product_service.choices(session, query=q),
        "categories": await api._category_options(session), "units": list(BASE_UNITS)},
        headers={"Cache-Control": "no-store"})


async def _map_product_response(session, person, **values):
    try:
        result = await product_service.map_line_item(session, actor=person, **values)
    except product_service.ProductMappingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse({"ok": True, **result}, headers={"Cache-Control": "no-store"})


@router.post("/api/urunler/alias")
async def assign_product_alias(body: ProductAliasInput,
                               session: AsyncSession = Depends(get_session),
                               user: auth.PanelUser = Depends(auth.require_api_user)):
    person = await _product_manager(session, user)
    return await _map_product_response(session, person, **body.model_dump(), remember_alias=True)


@router.post("/api/urunler/satirdan")
async def create_product_from_line(body: NewProductInput,
                                   session: AsyncSession = Depends(get_session),
                                   user: auth.PanelUser = Depends(auth.require_api_user)):
    person = await _product_manager(session, user)
    return await _map_product_response(session, person, line_item_id=body.line_item_id,
        include_history=body.include_history, remember_alias=True, quantity_raw=body.quantity_raw,
        create=body.model_dump(exclude={"line_item_id", "include_history", "quantity_raw"}))


@router.patch("/api/satirlar/{line_item_id}/urun")
async def change_line_product(line_item_id: int, body: LineProductInput,
                              session: AsyncSession = Depends(get_session),
                              user: auth.PanelUser = Depends(auth.require_api_user)):
    person = await _product_manager(session, user)
    return await _map_product_response(session, person, line_item_id=line_item_id, **body.model_dump())


class SupplierEditInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=256)
    tax_number: str | None = Field(default=None, max_length=32)


@router.patch("/api/tedarikciler/{supplier_id}")
async def edit_supplier(supplier_id: int, body: SupplierEditInput,
                        session: AsyncSession = Depends(get_session),
                        user: auth.PanelUser = Depends(auth.require_api_user)):
    person = await _product_manager(session, user)
    try:
        supplier = await registry.edit_supplier(session, supplier_id=supplier_id, actor=person,
                                                **body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse({"ok": True, "supplier_id": supplier.id, "name": supplier.name})
