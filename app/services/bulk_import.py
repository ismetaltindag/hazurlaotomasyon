"""ZIP içindeki e-fatura PDF'lerini toplu içe aktarma.

GİB portalından indirilen "GelenFatura_Pdf_*.zip" paketleri doğrudan panele
yükleniyor; her PDF **normal fiş akışından** geçiyor: mükerrer kontrolü →
Claude okuma (+ Opus fallback) → gider taslağı → yönetici onayı. Yani Excel'den
kayıt üretmenin aksine belge saklanıyor, satır kalemleri çıkıyor (ürün fiyatı
ve reçete maliyeti besleniyor) ve muhasebe paketine gerçek belge giriyor.

Üç tasarım kararı:

1. **Yeniden deneme güvenli.** İş yarıda kesilirse (konteyner yeniden başlar,
   ağ kopar) aynı ZIP tekrar yüklenir: daha önce işlenmiş PDF'ler dosya
   hash'inden mükerrer olarak atlanır. Bu yüzden ilerleme durumu kalıcı bir
   tabloda tutulmuyor — **kalıcı kayıt fişlerin kendisi**. Gerçek veride
   gerekliliği ölçüldü: aynı fatura (CNK2026000004014) hem 2 Haziran hem
   3 Haziran paketinde vardı.

2. **Sırayla işleniyor, paralel değil.** 1 vCPU / 2 GB sunucuda 40 PDF'i
   eşzamanlı okumak hem belleği hem API hız sınırını zorlar. Sıralı akış
   yavaş ama öngörülebilir.

3. **Ödeme şekli baştan sorulabiliyor.** e-Faturada ödeme şekli yazmadığı için
   model onu okuyamıyor ve kayıt "bilgi bekliyor"da kalıyor. 85 faturayı tek
   tek açıp ödeme şekli seçmek bu ekranı kullanılamaz yapardı; içe aktarmada
   bir varsayılan verilirse hepsi doğrudan onay kuyruğuna düşüyor.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO

from sqlalchemy import select

from app.core.enums import PaymentMethod, ReceiptStatus
from app.db.models import ExpenseRecord, Personnel, Receipt
from app.db.session import SessionLocal
from app.config import settings
from app.services import duplicate
from app.services import expense as expense_svc
from app.services import quality
from app.services import report as rpt

logger = logging.getLogger(__name__)

# ZIP ve içerik sınırları. e-Fatura paketleri gerçek veride 3–6 MB / 20–42
# dosya; sınırlar bunun birkaç katı ve 2 GB'lık sunucuyu koruyor.
MAX_ZIP_BYTES = 40 * 1024 * 1024
MAX_ENTRIES = 300
MAX_ENTRY_BYTES = 10 * 1024 * 1024
# "Yine de ekle" için bellekte tutulan mükerrer dosyaların toplam sınırı.
# Aşılırsa dosya tutulmaz ve kullanıcıya ZIP'i tekrar yüklemesi söylenir.
MAX_PENDING_BYTES = 25 * 1024 * 1024
ALLOWED_SUFFIXES = (".pdf", ".jpg", ".jpeg", ".png")


@dataclass
class EntryResult:
    name: str
    status: str          # "eklendi" | "mukerrer" | "atlandi" | "hata"
    detail: str = ""
    receipt_id: int | None = None
    # Mükerrer diye atlanan dosya kullanıcı isterse **yine de** eklenebilir.
    # Karar sistemin değil kullanıcının: aynı tedarikçiden aynı gün aynı
    # tutarda iki gerçek fatura olabilir ve sistem bunu bilemez.
    can_force: bool = False


@dataclass
class Job:
    """Bir içe aktarma işinin ilerlemesi — bellekte, geçici."""

    id: str
    total: int
    started_by: str
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    done: int = 0
    added: int = 0
    duplicates: int = 0
    skipped: int = 0
    failed: int = 0
    finished: bool = False
    error: str | None = None
    current: str = ""
    results: list[EntryResult] = field(default_factory=list)
    # Mükerrer diye atlanan dosyaların içeriği: kullanıcı "yine de ekle"
    # derse yeniden yüklemeye gerek kalmasın. Bellekte tutuluyor ve
    # sınırlanıyor — konteyner yeniden başlarsa kaybolur, o durumda ZIP
    # tekrar yüklenir.
    pending: dict = field(default_factory=dict)
    pending_bytes: int = 0

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "total": self.total,
            "done": self.done,
            "added": self.added,
            "duplicates": self.duplicates,
            "skipped": self.skipped,
            "failed": self.failed,
            "finished": self.finished,
            "error": self.error,
            "current": self.current,
            "percent": round(self.done / self.total * 100) if self.total else 100,
            "started_at": rpt.as_local(self.started_at).strftime("%d.%m.%Y %H:%M"),
            "started_by": self.started_by,
            "can_force": [r.name for r in self.results if r.can_force],
            "results": [
                {
                    "name": r.name,
                    "status": r.status,
                    "detail": r.detail,
                    "receipt_id": r.receipt_id,
                }
                for r in self.results
            ],
        }


# İş kayıtları bellekte. Konteyner yeniden başlarsa kaybolur — kasıtlı: kalıcı
# olan fişler, ilerleme yalnızca arayüz için.
_jobs: dict[str, Job] = {}
# Aynı anda tek iş: 1 vCPU'da iki toplu okuma birbirini yavaşlatır ve API hız
# sınırına çarpar.
_lock = asyncio.Lock()


def active_job() -> Job | None:
    for job in _jobs.values():
        if not job.finished:
            return job
    return None


def get_job(job_id: str) -> Job | None:
    return _jobs.get(job_id)


def _entries(content: bytes) -> list[tuple[str, bytes]]:
    """ZIP'ten işlenecek dosyaları çıkarır.

    Dizin girdileri, gizli dosyalar (`__MACOSX`) ve desteklenmeyen uzantılar
    atlanıyor. Zip-slip riski yok: içeriği diske açmıyoruz, belleğe okuyoruz.
    """
    out: list[tuple[str, bytes]] = []
    with zipfile.ZipFile(BytesIO(content)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            base = name.rsplit("/", 1)[-1]
            if not base or base.startswith(".") or "__MACOSX" in name:
                continue
            if not base.lower().endswith(ALLOWED_SUFFIXES):
                continue
            if info.file_size > MAX_ENTRY_BYTES:
                continue
            out.append((base, zf.read(info)))
    return out


def _mime(name: str) -> str:
    lowered = name.lower()
    if lowered.endswith(".pdf"):
        return "application/pdf"
    if lowered.endswith(".png"):
        return "image/png"
    return "image/jpeg"


async def start(
    content: bytes,
    *,
    actor_id: int,
    actor_name: str,
    default_payment: PaymentMethod | None,
    provider,
) -> Job:
    """ZIP'i açar ve arka planda işlemeye başlar.

    Dosyaların tamamı **önce** çıkarılıyor: bozuk bir ZIP'i yarım işlemeye
    başlamak, kullanıcıya "23 faturadan 9'u eklendi, gerisi ne oldu" demek
    olurdu.
    """
    if len(content) > MAX_ZIP_BYTES:
        raise ValueError(
            f"ZIP çok büyük ({len(content) / 1024 / 1024:.1f} MB). "
            f"Sınır {MAX_ZIP_BYTES // 1024 // 1024} MB."
        )
    try:
        entries = _entries(content)
    except zipfile.BadZipFile:
        raise ValueError("Dosya geçerli bir ZIP değil.")

    if not entries:
        raise ValueError(
            "ZIP içinde işlenebilir belge yok (PDF/JPG/PNG bekleniyor)."
        )
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"{len(entries)} dosya çok fazla; sınır {MAX_ENTRIES}.")

    running = active_job()
    if running is not None:
        raise ValueError(
            f"Zaten bir içe aktarma sürüyor ({running.done}/{running.total}). "
            "Bitmesini bekleyin."
        )

    job = Job(id=uuid.uuid4().hex[:12], total=len(entries), started_by=actor_name)
    _jobs[job.id] = job
    asyncio.create_task(
        _run(job, entries, actor_id=actor_id, default_payment=default_payment, provider=provider)
    )
    return job


async def _run(
    job: Job,
    entries: list[tuple[str, bytes]],
    *,
    actor_id: int,
    default_payment: PaymentMethod | None,
    provider,
) -> None:
    async with _lock:
        try:
            for name, blob in entries:
                job.current = name
                try:
                    result = await _one(
                        name, blob, actor_id=actor_id,
                        default_payment=default_payment, provider=provider,
                    )
                except Exception as exc:  # noqa: BLE001 - tek dosya isi bitirmesin
                    logger.exception("Toplu içe aktarma: %s işlenemedi", name)
                    result = EntryResult(name=name, status="hata", detail=str(exc)[:160])

                # Mükerrer diye atlanan dosyayı sakla: kullanıcı "yine de
                # ekle" derse ZIP'i tekrar yüklemek gerekmesin.
                if result.can_force:
                    if job.pending_bytes + len(blob) <= MAX_PENDING_BYTES:
                        job.pending[name] = blob
                        job.pending_bytes += len(blob)
                    else:
                        result.can_force = False
                        result.detail += " · (dosya saklanamadı, ZIP'i tekrar yükleyin)"

                job.results.append(result)
                job.done += 1
                if result.status == "eklendi":
                    job.added += 1
                elif result.status == "mukerrer":
                    job.duplicates += 1
                elif result.status == "atlandi":
                    job.skipped += 1
                else:
                    job.failed += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("Toplu içe aktarma durdu")
            job.error = str(exc)[:200]
        finally:
            job.current = ""
            job.finished = True
            logger.warning(
                "Toplu içe aktarma bitti: %s eklendi, %s mükerrer, %s atlandı, %s hata",
                job.added, job.duplicates, job.skipped, job.failed,
            )


async def _one(
    name: str,
    blob: bytes,
    *,
    actor_id: int,
    default_payment: PaymentMethod | None,
    provider,
    force: bool = False,
) -> EntryResult:
    """Tek bir belgeyi işler — fiş akışının aynısı.

    `force=True` mükerrer kontrolünü **atlar**: kullanıcı "bu gerçekten ayrı
    bir fatura" dediğinde çağrılıyor. Yeni bir fiş açılır; veri sağlığı kartı
    bunu semantik mükerrer şüphesi olarak göstermeye devam eder, çünkü tutar
    ve tarih hâlâ aynı — kararın izi kaybolmuyor.
    """
    mime = _mime(name)

    # Görüntüde kalite kontrolü; PDF'te anlamsız (vektör olabilir).
    if mime.startswith("image/"):
        report = quality.check_image(blob)
        if not report.ok:
            return EntryResult(name=name, status="atlandi", detail=report.reason)

    async with SessionLocal() as session:
        # Mükerrer kontrolü ilk adım: aynı fatura birden çok pakette olabiliyor
        # ve Claude'a ikinci kez göndermek boşa para.
        found = None if force else await expense_svc.find_duplicate(
            session, duplicate.sha256(blob), duplicate.perceptual_hash(blob), include_failed=True
        )
        if found is not None:
            # **Başarısız fiş yeniden denenir.** Hash eşleşmesi tek başına
            # "atla" demek değil: okuma adımı patlamış (ya da belge
            # desteklenmemiş) bir fiş de hash'te kayıtlı, dolayısıyla ZIP'i
            # tekrar yüklemek onları sonsuza kadar "mükerrer" diye atlardı ve
            # kayıt hiç tamamlanmazdı. Ölçüldü: geçersiz API anahtarıyla üç
            # belge `processing_failed` oldu ve tekrar denenemez hâle geldi.
            #
            # Kesinleşmiş bir kayıt (onaylı/onay bekleyen/reddedilmiş) varsa
            # atlanıyor — orası gerçek mükerrer.
            RETRYABLE = {
                ReceiptStatus.processing_failed,
                ReceiptStatus.quality_check_failed,
                ReceiptStatus.received,
                ReceiptStatus.processing,
            }
            if found.status not in RETRYABLE:
                # Atlanıyor ama **karar kullanıcıya bırakılıyor**: eşleşen
                # fişin ne olduğu yazılıyor ve "yine de ekle" açık kalıyor.
                other = await session.scalar(
                    select(ExpenseRecord).where(ExpenseRecord.receipt_id == found.id)
                )
                match_label = "aynı dosya" if found.file_sha256 == duplicate.sha256(blob) else "görsel benzerlik"
                detail = f"{settings.business_name} · fiş #{found.id}: {match_label}"
                if other is not None:
                    when = rpt.as_local(other.document_date)
                    detail += (
                        f" ({(other.supplier_name or '?')[:26]}"
                        + (f" · {when:%d.%m.%Y}" if when else "")
                        + f" · {rpt.money(other.grand_total)})"
                    )
                return EntryResult(
                    name=name, status="mukerrer", detail=detail,
                    receipt_id=found.id, can_force=True,
                )
            # Aynı fişi yeniden kullanıyoruz: ikinci bir kayıt açmak, aynı
            # belgeyi iki fiş numarasıyla göstermek olurdu.
            found = await session.scalar(select(Receipt).where(Receipt.id == found.id)
                .with_for_update().execution_options(populate_existing=True))
            if found is None or found.status in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
                return EntryResult(name=name, status="atlandi", detail="Belge yönetici tarafından iptal edilmiş.")
            found.status = ReceiptStatus.processing
            await session.commit()
            receipt_id = found.id
            retried = True
        else:
            retried = False

        if not retried:
            person = await session.get(Personnel, actor_id)
            receipt = await expense_svc.create_receipt(session, person, blob, mime)
            receipt_id = receipt.id

    try:
        result = await provider.extract(content=blob, mime_type=mime, note=None)
    except Exception as exc:
        async with SessionLocal() as session:
            failed = await session.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
            if failed is not None and failed.status not in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
                failed.status = ReceiptStatus.processing_failed
                await session.commit()
        return EntryResult(
            name=name, status="hata", detail=f"okunamadı: {exc}"[:160],
            receipt_id=receipt_id,
        )

    if result.data.get("document_type") == "z_report" or not result.data.get("is_supported_document", False):
        warns = "; ".join(result.data.get("warnings", [])) or "desteklenmeyen belge"
        if result.data.get("document_type") == "z_report":
            warns = "Gün sonu raporu: gider kaydedilmedi. Belge detayında gün sonu olarak okuyun."
        async with SessionLocal() as session:
            bad = await session.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
            if bad is not None and bad.status not in {ReceiptStatus.cancelled, ReceiptStatus.rejected}:
                bad.status = ReceiptStatus.needs_information if result.data.get("document_type") == "z_report" else ReceiptStatus.quality_check_failed
                bad.raw_extraction = result.data
                await session.commit()
        return EntryResult(
            name=name, status="atlandi", detail=warns[:160], receipt_id=receipt_id
        )

    async with SessionLocal() as session:
        receipt = await session.get(Receipt, receipt_id)
        # Yeniden denenen fişin yarım kalmış gider kaydı olabilir; ikinci bir
        # satır açmak `receipt_id` üzerindeki unique kısıtı ihlal ederdi.
        stale = await session.scalar(
            select(ExpenseRecord).where(ExpenseRecord.receipt_id == receipt_id)
        )
        if stale is not None:
            await session.delete(stale)
            await session.flush()
        expense = await expense_svc.apply_extraction(session, receipt, result)

        # e-Faturada ödeme şekli yazmıyor; varsayılan verildiyse uygulanıyor ki
        # kayıt "bilgi bekliyor"da kilitlenmesin.
        if expense.payment_method is None and default_payment is not None:
            await expense_svc.set_payment_method(session, receipt, default_payment)

        detail = rpt.money(
            None if expense.grand_total is None else expense.grand_total
        )
        if expense.supplier_name:
            detail = f"{expense.supplier_name[:34]} · {detail}"
        # Dosyası farklı ama okunan belge kimliği aynı: eklendi, fakat
        # onaylanmadan önce görülsün diye satırda işaretleniyor.
        doc_dup = (receipt.raw_extraction or {}).get("duplicate_of")
        if doc_dup:
            detail += f" · ⚠️ #{doc_dup['receipt_id']} ile mükerrer olabilir"

    return EntryResult(
        name=name,
        status="eklendi",
        detail=("yeniden denendi · " if retried else "") + detail,
        receipt_id=receipt_id,
    )


async def force_add(
    job_id: str, name: str, *, actor_id: int, default_payment: PaymentMethod | None, provider
) -> EntryResult:
    """Mükerrer diye atlanmış tek bir dosyayı kullanıcının isteğiyle ekler.

    Karar kullanıcının: aynı tedarikçiden aynı gün aynı tutarda iki gerçek
    fatura olabilir (gerçek veride META faturası üç kez, Pietra faturası dört
    kez kayıtlıydı — bazıları gerçekten ayrıydı). Sistem bunu bilemez, o yüzden
    atlamayı varsayılan yapıyor ama kapıyı kapatmıyor.
    """
    job = _jobs.get(job_id)
    if job is None:
        raise ValueError("İçe aktarma kaydı bulunamadı; ZIP'i tekrar yükleyin.")
    blob = job.pending.get(name)
    if blob is None:
        raise ValueError("Dosya artık bellekte yok; ZIP'i tekrar yükleyin.")

    result = await _one(
        name, blob, actor_id=actor_id, default_payment=default_payment,
        provider=provider, force=True,
    )

    # Listedeki eski "mükerrer" satırını sonucuyla değiştiriyoruz: iki satır
    # bırakmak "eklendi mi atlandı mı" sorusunu belirsiz yapardı.
    for index, old in enumerate(job.results):
        if old.name == name and old.status == "mukerrer":
            job.results[index] = result
            job.duplicates = max(0, job.duplicates - 1)
            if result.status == "eklendi":
                job.added += 1
            elif result.status == "atlandi":
                job.skipped += 1
            elif result.status == "hata":
                job.failed += 1
            break

    job.pending_bytes -= len(blob)
    job.pending.pop(name, None)
    return result
