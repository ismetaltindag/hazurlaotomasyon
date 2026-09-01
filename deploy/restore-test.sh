#!/usr/bin/env bash
#
# Geri yükleme provası — yedeğin gerçekten geri yüklenebildiğini kanıtlar.
#
#   bash /opt/haz/deploy/restore-test.sh                  # en yeni günlük yedek
#   bash /opt/haz/deploy/restore-test.sh 2026-08-28       # belirli bir gün
#
# Test edilmemiş yedek yedek değil, umuttur. `pg_dump` başarıyla çalışıp
# geri yüklenemeyen bir dosya bırakabilir; bunu ancak geri yükleyerek
# öğrenirsiniz ve o günü veri kaybettiğiniz gün olarak öğrenmek istemezsiniz.
#
# Prova CANLI VERİTABANINA DOKUNMAZ. Geçici bir veritabanı açar, dökümü oraya
# yükler, sayıları canlıyla karşılaştırır ve geçici veritabanını düşürür.
# Canlı veritabanının adı hiçbir yerde hedef olarak kullanılmıyor.
#
# Karşılaştırılan şey satır sayısı ile bitmiyor: onaylı gider **toplamı** da
# karşılaştırılıyor. Satır sayısı tutup tutarların bozulduğu bir geri yükleme
# sessizce "başarılı" görünürdü.
set -euo pipefail

ROOT="/opt/haz"
BACKUP_ROOT="${ROOT}/backups"
# Üçüncü bir işletme eklenirse tek yerden genişler. Doğrulama amaçlı
# geçici bir veritabanıyla çalıştırmak da bu sayede mümkün.
# shellcheck disable=SC2206
DATABASES=(${YEDEK_VERITABANLARI:-haz_expense pietra_expense})
STAMP="$(date +%s)"

cd "${ROOT}" || { echo "HATA: ${ROOT} bulunamadı"; exit 1; }

WHEN="${1:-}"
if [ -n "${WHEN}" ]; then
  SRC="${BACKUP_ROOT}/daily/${WHEN}"
else
  SRC="$(find "${BACKUP_ROOT}/daily" -mindepth 1 -maxdepth 1 -type d | sort | tail -1)"
fi
[ -n "${SRC}" ] && [ -d "${SRC}" ] || { echo "HATA: yedek dizini yok: ${SRC:-<bulunamadı>}"; exit 1; }

echo ""
echo "Geri yükleme provası"
echo "  Yedek: ${SRC}"
echo ""

# --------------------------------------------------------------------------- #
# 0) Sağlama toplamı
# --------------------------------------------------------------------------- #
# Dosyalar yazıldıktan sonra bozulmuş olabilir (disk hatası, yarım kopyalama).
# Geri yüklemeden önce bunu bilmek gerekiyor.
if [ -f "${SRC}/SHA256SUMS" ]; then
  if ( cd "${SRC}" && sha256sum --quiet --check SHA256SUMS ); then
    echo "  [OK]   Sağlama toplamları tutuyor"
  else
    echo "  [HATA] Sağlama toplamı UYUŞMUYOR — bu yedek bozuk."
    exit 1
  fi
else
  echo "  [UYARI] SHA256SUMS yok, bütünlük doğrulanamadı"
fi

psql_live() { docker compose exec -T db psql -U haz -d "$1" -tAc "$2" </dev/null | tr -d '[:space:]'; }

FAILED=0

for db in "${DATABASES[@]}"; do
  dump="${SRC}/${db}.dump"
  scratch="restoretest_${STAMP}"

  echo ""
  echo "--- ${db}"
  if [ ! -f "${dump}" ]; then
    echo "  [HATA] döküm yok: ${dump}"
    FAILED=1
    continue
  fi

  # Geçici veritabanı. Adı canlıdan farklı olmak zorunda; aynı adı kullanmak
  # provayı veri kaybına çevirirdi.
  docker compose exec -T db psql -U haz -d postgres -c "DROP DATABASE IF EXISTS ${scratch};" </dev/null >/dev/null
  docker compose exec -T db psql -U haz -d postgres -c "CREATE DATABASE ${scratch};" </dev/null >/dev/null

  # pg_restore hata döndürebilir (ör. sahiplik/uzantı uyarıları) ama veri
  # yüklenmiş olabilir; bu yüzden dönüş kodu tek başına ölçüt değil,
  # karşılaştırma ölçüt.
  if ! docker compose exec -T db sh -c \
        "cat > /tmp/geri.dump && pg_restore -U haz -d ${scratch} --no-owner --no-privileges /tmp/geri.dump; rm -f /tmp/geri.dump" \
        < "${dump}" >/dev/null 2>&1; then
    echo "  [UYARI] pg_restore uyarı/hata verdi; sayılar yine karşılaştırılıyor"
  fi

  ok=1
  for table in receipts expense_records line_items products recipes personnel daily_incomes audit_log; do
    live="$(psql_live "${db}" "SELECT count(*) FROM ${table};" || echo "?")"
    back="$(psql_live "${scratch}" "SELECT count(*) FROM ${table};" || echo "?")"
    if [ "${live}" = "?" ] || [ "${back}" = "?" ] || [ -z "${live}" ] || [ -z "${back}" ]; then
      printf '  [HATA] %-16s okunamadı (canlı=%s geri=%s)\n' "${table}" "${live:-<bos>}" "${back:-<bos>}"
      ok=0
    elif [ "${live}" = "${back}" ]; then
      printf '  [OK]   %-16s %s satır\n' "${table}" "${live}"
    else
      printf '  [HATA] %-16s canlı=%s  geri yüklenen=%s\n' "${table}" "${live}" "${back}"
      ok=0
    fi
  done

  # Asıl ölçüt: para. Satır sayısı tutup tutarın bozulduğu bir geri yükleme
  # sessizce başarılı görünürdü.
  q="SELECT COALESCE(SUM(er.grand_total),0)::text FROM expense_records er JOIN receipts r ON r.id = er.receipt_id WHERE r.status = 'approved';"
  live_total="$(psql_live "${db}" "${q}" || echo "?")"
  back_total="$(psql_live "${scratch}" "${q}" || echo "?")"
  # Okunamayan bir değer BAŞARISIZ sayılmak zorunda. "?" = "?" karşılaştırması
  # eşit görünür ve kontrolü sessizce geçirir; bu script ilk çalıştırmasında
  # tam olarak bunu yaptı (kolon adı yanlıştı, iki taraf da "?" döndü ve
  # ekrana [OK] yazıldı). Karşılaştırılamayan şey doğrulanmış değildir.
  if [ "${live_total}" = "?" ] || [ "${back_total}" = "?" ] ||
     [ -z "${live_total}" ] || [ -z "${back_total}" ]; then
    printf '  [HATA] %-16s okunamadı (canlı=%s geri=%s) — doğrulanmadı\n' \
      "onaylı gider" "${live_total:-<bos>}" "${back_total:-<bos>}"
    ok=0
  elif [ "${live_total}" = "${back_total}" ]; then
    printf '  [OK]   %-16s %s\n' "onaylı gider" "${live_total}"
  else
    printf '  [HATA] %-16s canlı=%s  geri yüklenen=%s\n' "onaylı gider" "${live_total}" "${back_total}"
    ok=0
  fi

  # Şema revizyonu: döküm eski bir şemadan geliyorsa geri yükleme çalışır ama
  # uygulama o veritabanıyla açılmaz. Bunu şimdi bilmek gerekiyor.
  live_rev="$(psql_live "${db}" "SELECT version_num FROM alembic_version;" || echo "?")"
  back_rev="$(psql_live "${scratch}" "SELECT version_num FROM alembic_version;" || echo "?")"
  if [ "${live_rev}" = "${back_rev}" ]; then
    printf '  [OK]   %-16s %s\n' "şema revizyonu" "${live_rev}"
  else
    printf '  [UYARI] şema revizyonu canlı=%s yedek=%s (alembic upgrade gerekir)\n' "${live_rev}" "${back_rev}"
  fi

  docker compose exec -T db psql -U haz -d postgres -c "DROP DATABASE ${scratch};" </dev/null >/dev/null
  echo "  Geçici veritabanı düşürüldü: ${scratch}"

  [ "${ok}" = "1" ] || FAILED=1
done

# Belge arşivi de okunabilir mi? Tarball bozuksa fişlerin görüntüleri gitmiş olur.
echo ""
for business in haz pietra; do
  tarball="${SRC}/storage_${business}.tar.gz"
  if [ -f "${tarball}" ]; then
    if tar tzf "${tarball}" >/dev/null 2>&1; then
      count="$(tar tzf "${tarball}" | grep -c . || true)"
      printf '  [OK]   storage_%-8s %s öğe, arşiv okunabilir\n' "${business}" "${count}"
    else
      printf '  [HATA] storage_%-8s arşiv BOZUK\n' "${business}"
      FAILED=1
    fi
  fi
done

echo ""
if [ "${FAILED}" = "0" ]; then
  echo "SONUÇ: GEÇTİ — bu yedekten geri dönülebilir."
  exit 0
fi
echo "SONUÇ: BAŞARISIZ — yukarıdaki satırlar düzeltilmeden bu yedeğe güvenilmez."
exit 1
