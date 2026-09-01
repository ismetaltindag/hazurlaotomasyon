#!/usr/bin/env bash
#
# Gecelik yedek ve haftalık geri yükleme provasını cron'a kurar.
#
#   bash /opt/haz/deploy/install-backup-cron.sh
#
# Çalıştırılması güvenli: aynı dosyayı yeniden yazar, iki kez kurulmaz.
#
# Saatler bilerek gece: pg_dump veritabanını kilitlemiyor ama disk ve CPU
# kullanıyor; 1914 MB RAM'li bir makinede bunu akşam servisi sırasında
# yapmanın anlamı yok.
#
# Geri yükleme provası HAFTALIK: her gün çalıştırmak gereksiz yük, hiç
# çalıştırmamak ise yedeğin geri yüklenebildiğini hiç bilmemek demek.
set -euo pipefail

ROOT="/opt/haz"
CRON_FILE="/etc/cron.d/haz-yedek"

[ -f "${ROOT}/deploy/backup.sh" ] || { echo "HATA: ${ROOT}/deploy/backup.sh yok"; exit 1; }

chmod +x "${ROOT}/deploy/backup.sh" "${ROOT}/deploy/restore-test.sh"

cat > "${CRON_FILE}" <<'CRON'
# HAZ / Pietra yedekleme. Bu dosya deploy/install-backup-cron.sh tarafından
# üretiliyor; elle düzenlemek yerine script'i güncelleyip yeniden çalıştırın.
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin

# Her gece 03:30 — gecelik yedek (iki veritabanı + belgeler)
30 3 * * *   root  bash /opt/haz/deploy/backup.sh >> /opt/haz/backups/cron.log 2>&1

# Her pazartesi 04:30 — geri yükleme provası. Canlı veritabanına dokunmaz.
30 4 * * 1   root  bash /opt/haz/deploy/restore-test.sh >> /opt/haz/backups/prova.log 2>&1
CRON

chmod 644 "${CRON_FILE}"

# cron.d dosyaları için son satırın yeni satırla bitmesi ve dosyanın
# root'a ait olması şart; aksi hâlde cron dosyayı sessizce yok sayar.
chown root:root "${CRON_FILE}"

echo "Kuruldu: ${CRON_FILE}"
echo ""
cat "${CRON_FILE}"
echo ""
echo "Doğrulama:"
echo "  bash /opt/haz/deploy/backup.sh          # elle bir yedek al"
echo "  bash /opt/haz/deploy/restore-test.sh    # geri yükleme provası"
echo "  tail -f /opt/haz/backups/backup.log     # günlük"
