#!/usr/bin/env bash
#
# Gecelik yedek — iki Postgres veritabanı + belge dosyaları.
#
#   bash /opt/haz/deploy/backup.sh
#
# Neden var: Docker volume'ü yedek değildir. Volume, veritabanının **canlı**
# kopyası; bozulan bir tablo, yanlışlıkla silinen kayıt ya da ölen bir disk
# volume ile birlikte gider. Yedek, geriye dönülebilen ayrı bir kopyadır.
#
# Üç ilke:
#
#   1. Yedek alındıktan sonra DOĞRULANIR. `pg_dump` sessizce kırpılmış bir
#      dosya bırakabilir (disk dolarsa). Her döküm `pg_restore --list` ile
#      okunur; okunamıyorsa o yedek başarısız sayılır ve eski yedek silinmez.
#   2. Eski yedek, yeni yedek doğrulanmadan SİLİNMEZ. Sıra hiç değişmez.
#   3. Şifre asla loglanmaz. Postgres'e konteyner içinden unix socket ile
#      bağlanıyoruz (resmi imajda `local all all trust`), yani parola hiçbir
#      komut satırına yazılmıyor.
#
# Saklama: 7 günlük, 4 haftalık (pazar), 3 aylık (ayın 1'i). Haftalık ve aylık
# kopyalar o günün günlük yedeğine sabit bağ (hard link) ile bağlanır: disk
# maliyeti yok, ama günlük kopya silindiğinde haftalık kopya yaşamaya devam
# eder.
#
# VPS dışı ikinci kopya: bu script, varsa `deploy/offsite.sh`'i çalıştırır
# (bkz. deploy/offsite.sh.example). Yoksa uyarı yazar ve devam eder —
# "VPS dışı kopya yok" bilgisi loglarda görünür olmalı.
set -euo pipefail

ROOT="/opt/haz"
BACKUP_ROOT="${ROOT}/backups"
LOG="${BACKUP_ROOT}/backup.log"
# Üçüncü bir işletme eklenirse tek yerden genişler. Doğrulama amaçlı
# geçici bir veritabanıyla çalıştırmak da bu sayede mümkün.
# shellcheck disable=SC2206
DATABASES=(${YEDEK_VERITABANLARI:-haz_expense pietra_expense})

KEEP_DAILY=7
KEEP_WEEKLY=4
KEEP_MONTHLY=3

TODAY="$(date +%F)"                  # 2026-09-01
WEEK="$(date +%G-W%V)"               # ISO hafta: 2026-W35
MONTH="$(date +%Y-%m)"
DOW="$(date +%u)"                    # 1=pazartesi .. 7=pazar
DOM="$(date +%d)"

DAILY_DIR="${BACKUP_ROOT}/daily/${TODAY}"

mkdir -p "${BACKUP_ROOT}"/{daily,weekly,monthly}
# Yedekler ham finansal veri ve (config/ altında) sır içeriyor: yalnızca root.
chmod 700 "${BACKUP_ROOT}"

log() { printf '%s  %s\n' "$(date '+%F %T')" "$*" | tee -a "${LOG}"; }
report_platform_backup() {
  local status="$1" business db selected
  local extra=()
  [ "${PLATFORM_OFFSITE_OK:-false}" = "true" ] && extra=(--offsite)
  for business in haz pietra; do
    selected=false
    for db in "${DATABASES[@]}"; do
      [ "${db}" = "${business}_expense" ] && selected=true
    done
    if [ "${selected}" = "true" ]; then
      docker compose -f "${ROOT}/docker-compose.yml" exec -T "app_${business}" \
        python -m app.platform.backup_report --status "${status}" --label "${TODAY}" "${extra[@]}" \
        >>"${LOG}" 2>&1 || log "Platform yedek bildirimi iletilemedi: ${business}"
    fi
  done
}
die() { log "HATA: $*"; report_platform_backup failed; exit 1; }

cd "${ROOT}" || die "${ROOT} bulunamadı"

log "=== Yedek başlıyor: ${TODAY} ==="

# Aynı anda ikinci bir yedek çalışmasın: iki pg_dump aynı dizine yazarsa
# ikisi de yarım kalabilir.
exec 9>"${BACKUP_ROOT}/.kilit"
if ! flock -n 9; then
  log "Başka bir yedek işlemi sürüyor; bu çalıştırma atlandı."
  exit 1
fi

# Yeni yedek geçici dizine yazılır, doğrulanınca yerine taşınır. Yarım kalmış
# bir dizinin "bugünün yedeği" gibi görünmesini engelliyor.
STAGE="${BACKUP_ROOT}/.gecici-${TODAY}-$$"
rm -rf "${STAGE}"
mkdir -p "${STAGE}"
trap 'rm -rf "${STAGE}"' EXIT

# --------------------------------------------------------------------------- #
# 1) Veritabanları
# --------------------------------------------------------------------------- #
for db in "${DATABASES[@]}"; do
  target="${STAGE}/${db}.dump"
  log "pg_dump: ${db}"
  # -Fc: custom format. Sıkıştırılmış ve pg_restore ile seçmeli geri
  # yüklenebilir (tek tablo geri almak mümkün). Düz SQL bunu vermiyor.
  if ! docker compose exec -T db pg_dump -U haz -Fc "${db}" > "${target}" </dev/null; then
    die "pg_dump başarısız: ${db}. Eski yedekler korundu, hiçbir şey silinmedi."
  fi

  size="$(stat -c %s "${target}")"
  [ "${size}" -gt 1024 ] || die "${db} dökümü çok küçük (${size} bayt) — bozuk."

  # Gerçek doğrulama: **diske yazılmış dosya** okunabiliyor mu, içinde tablo
  # var mı? Boyut kontrolü diskin dolduğu anı yakalamaz, bu yakalar.
  # Dosya konteynere geri veriliyor çünkü pg_restore host'ta kurulu değil ve
  # doğrulanması gereken şey tam olarak saklayacağımız baytlar.
  tables="$(
    docker compose exec -T db sh -c \
      'cat > /tmp/dogrula.dump && pg_restore --list /tmp/dogrula.dump; rm -f /tmp/dogrula.dump' \
      < "${target}" 2>/dev/null | grep -c 'TABLE DATA' || true
  )"
  [ "${tables}" -gt 0 ] || die "${db} dökümü okunamadı (pg_restore --list boş) — bozuk."
  log "  ${db}: $((size / 1024)) KB, ${tables} tablo — doğrulandı"
done

# --------------------------------------------------------------------------- #
# 2) Belge dosyaları
# --------------------------------------------------------------------------- #
# Veritabanı satırı belgeye yol gösteriyor; dosya yoksa muhasebe paketi
# "belge eksik" der. Yani pg_dump tek başına yedek değil.
for business in haz pietra; do
  src="${ROOT}/data/${business}/storage"
  target="${STAGE}/storage_${business}.tar.gz"
  if [ -d "${src}" ]; then
    tar czf "${target}" -C "${ROOT}/data/${business}" storage
    log "  storage/${business}: $(stat -c %s "${target}" | awk '{printf "%d KB", $1/1024}')"
  else
    log "  UYARI: ${src} yok, atlandı"
  fi
done

# --------------------------------------------------------------------------- #
# 3) Yapılandırma
# --------------------------------------------------------------------------- #
# VPS sıfırdan kurulursa gereken şey: repo + bu env dosyaları + döküm.
# Bunlar sır içeriyor, bu yüzden 600 ve ayrı dizinde; `offsite.sh`
# varsayılan olarak bu dizini DIŞARIDA bırakıyor (bkz. offsite.sh.example).
mkdir -p "${STAGE}/config"
chmod 700 "${STAGE}/config"
for f in .env deploy/haz.env deploy/pietra.env deploy/Caddyfile docker-compose.yml; do
  [ -f "${ROOT}/${f}" ] && cp "${ROOT}/${f}" "${STAGE}/config/$(echo "${f}" | tr '/' '_')"
done
chmod 600 "${STAGE}"/config/* 2>/dev/null || true

# Sırların **hangileri** var, değerleri değil. Bu dosya güvenle paylaşılabilir
# ve "geri yüklerken neyi doldurmam gerekiyor" sorusunu cevaplıyor.
{
  echo "# Yedek anındaki yapılandırma anahtarları (DEĞERLER YOK)"
  echo "# Tarih: $(date '+%F %T')"
  for f in deploy/haz.env deploy/pietra.env; do
    echo ""
    echo "## ${f}"
    grep -oE '^[A-Z_]+=' "${ROOT}/${f}" 2>/dev/null | tr -d '=' | sort || true
  done
} > "${STAGE}/ANAHTAR-LISTESI.txt"

# --------------------------------------------------------------------------- #
# 4) Sağlama toplamı + yerine taşı
# --------------------------------------------------------------------------- #
( cd "${STAGE}" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS )

rm -rf "${DAILY_DIR}"
mkdir -p "$(dirname "${DAILY_DIR}")"
mv "${STAGE}" "${DAILY_DIR}"
trap - EXIT
log "Günlük yedek hazır: ${DAILY_DIR}"

# --------------------------------------------------------------------------- #
# 5) Haftalık / aylık kopya (sabit bağ)
# --------------------------------------------------------------------------- #
promote() {
  local kind="$1" label="$2"
  local dest="${BACKUP_ROOT}/${kind}/${label}"
  [ -d "${dest}" ] && return 0
  mkdir -p "${dest}"
  # Sabit bağ: aynı veriye ikinci bir isim. Günlük kopya silindiğinde veri
  # burada yaşamaya devam eder. Dosya sistemi desteklemezse kopyalanır.
  cp -al "${DAILY_DIR}/." "${dest}/" 2>/dev/null || cp -a "${DAILY_DIR}/." "${dest}/"
  log "${kind} kopya: ${dest}"
}

[ "${DOW}" = "7" ] && promote weekly "${WEEK}"
[ "${DOM}" = "01" ] && promote monthly "${MONTH}"

# --------------------------------------------------------------------------- #
# 6) Saklama politikası
# --------------------------------------------------------------------------- #
# Silme **en sonda**: yeni yedek doğrulanıp yerine taşındıktan sonra. Sıra
# ters olsa, başarısız bir yedek gecesinde elimizde hiçbir şey kalmayabilirdi.
prune() {
  local kind="$1" keep="$2"
  local dir="${BACKUP_ROOT}/${kind}"
  [ -d "${dir}" ] || return 0
  local total
  total="$(find "${dir}" -mindepth 1 -maxdepth 1 -type d | wc -l)"
  [ "${total}" -le "${keep}" ] && return 0
  find "${dir}" -mindepth 1 -maxdepth 1 -type d | sort | head -n "$((total - keep))" |
    while read -r old; do
      rm -rf "${old}"
      log "silindi (${kind}, saklama ${keep}): $(basename "${old}")"
    done
}

prune daily "${KEEP_DAILY}"
prune weekly "${KEEP_WEEKLY}"
prune monthly "${KEEP_MONTHLY}"

# --------------------------------------------------------------------------- #
# 7) VPS dışı kopya
# --------------------------------------------------------------------------- #
# Buraya kadar her şey aynı makinede. Makine ölürse yedek de ölür; bu yüzden
# ikinci kopya ayrı bir yerde olmak zorunda. Hedef ve kimlik bilgisi kullanıcıya
# ait, bu yüzden script'i biz yazmıyoruz — varsa çağırıyoruz.
if [ -x "${ROOT}/deploy/offsite.sh" ]; then
  log "VPS dışı kopya başlıyor"
  if "${ROOT}/deploy/offsite.sh" "${DAILY_DIR}" >>"${LOG}" 2>&1; then
    log "VPS dışı kopya tamam"
    PLATFORM_OFFSITE_OK=true
  else
    # Başarısızlık yedeği geçersiz kılmaz: yerel kopya duruyor. Ama görünür olmalı.
    log "UYARI: VPS dışı kopya BAŞARISIZ. Yerel yedek sağlam."
  fi
else
  log "UYARI: deploy/offsite.sh yok — VPS dışı kopya ALINMIYOR. Yedeklerin"
  log "        tek kopyası bu makinede; makine ölürse yedek de ölür."
fi

report_platform_backup success
log "=== Yedek bitti: $(du -sh "${BACKUP_ROOT}" | cut -f1) toplam ==="
