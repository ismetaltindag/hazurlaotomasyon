#!/usr/bin/env bash
# Kodu sunucuya yükler ve yeniden başlatır.
#
#   bash scripts/deploy.sh [SUNUCU_IP]
#
# Bu script'in var olma sebebi bir hata: elle `tar` çekilirken `deploy/*.env`
# hariç tutulmayı unutuldu ve sunucudaki gerçek env dosyaları ile Caddyfile
# lokaldeki boş şablonlarla EZİLDİ — bot token'ları, oturum sırları ve alan
# adları kayboldu, iki uygulama da açılamadı. Aynı hatayı iki kez yapmamanın
# yolu komutu ezberlemek değil, komutu bir yere yazmak.
set -euo pipefail

HOST=${1:-2.29.0.2}
KEY=${SSH_KEY:-$HOME/.ssh/haz_vps}
REMOTE_DIR=${REMOTE_DIR:-/opt/haz}

cd "$(dirname "$0")/.."

# Kabuk script'lerinde CRLF varsa YÜKLEME. Bir kez yaşandı: Windows'ta Python
# ile düzenlenen deploy/restore-test.sh sunucuya satır sonlarında CR ile gitti
# ve şu hatayla açılmadı:
#     set: pipefail: invalid option name
# çünkü kabuk "pipefail<CR>" diye bir seçenek tanımıyor. Sessizce bozuk bir
# script göndermek, hiç göndermemekten kötü: sunucuda yedek almadığını
# ancak geri dönmek istediğinde öğrenirsin.
CR=$(printf '\015')
if grep -rlU "$CR" deploy/*.sh scripts/*.sh 2>/dev/null | grep -q .; then
  echo "HATA: şu kabuk script'lerinde CRLF var, sunucuda çalışmaz:" >&2
  grep -rlU "$CR" deploy/*.sh scripts/*.sh 2>/dev/null | sed 's/^/  /' >&2
  echo "Düzeltmek için: dos2unix <dosya>  (ya da .gitattributes'a bakın)" >&2
  exit 1
fi

echo "== Kod yükleniyor -> $HOST:$REMOTE_DIR"
# Sırlar ve veri ASLA gönderilmiyor. `deploy/*.env` özellikle hariç: sunucudaki
# gerçek yapılandırma orada yaşıyor.
tar -czf - \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.env' \
  --exclude='deploy/*.env' \
  --exclude='*.db' \
  --exclude='*.db.bak' \
  --exclude='storage' \
  --exclude='data' \
  --exclude='*.log' \
  --exclude='scripts/_shots' \
  --exclude='run_package' \
  --exclude='_menu_tmp.xlsx' \
  --exclude='google-credentials.json' \
  --exclude='backups' \
  --exclude='snapshots' \
  --exclude='deploy/offsite.sh' \
  app deploy migrations scripts tests \
  Dockerfile docker-compose.yml alembic.ini \
  requirements.txt requirements-dev.txt README.md \
  | ssh -i "$KEY" -o BatchMode=yes "root@$HOST" "tar -xzf - -C $REMOTE_DIR"

echo "== Env dosyaları yerinde mi (yüklemeden sonra kontrol)"
ssh -i "$KEY" -o BatchMode=yes "root@$HOST" "bash -s" <<'CHECK'
set -e
cd /opt/haz
eksik=0
for f in haz pietra; do
  for k in TELEGRAM_BOT_TOKEN PANEL_SESSION_SECRET DATABASE_URL PANEL_BASE_URL; do
    v=$(sed -n "s/^${k}=//p" deploy/$f.env 2>/dev/null || true)
    if [ -z "$v" ]; then echo "  BOS: deploy/$f.env -> $k"; eksik=1; fi
  done
done
grep -q 'ALAN-ADINIZ' deploy/Caddyfile && { echo "  Caddyfile yer tutucu iceriyor!"; eksik=1; }
if [ "$eksik" = "1" ]; then
  echo "DUR: yapılandırma eksik, yeniden başlatılmıyor."
  exit 1
fi
echo "  yapılandırma tam"
CHECK

echo "== İmaj kuruluyor ve servisler yenileniyor"
ssh -i "$KEY" -o BatchMode=yes "root@$HOST" \
  "cd $REMOTE_DIR && docker compose build </dev/null 2>&1 | tail -2 && docker compose up -d </dev/null 2>&1 | tail -3"

echo "== Caddy yenileniyor (uygulama IP'si değişti)"
# Caddy upstream adresini önbelleğe alıyor; app konteyneri yeniden yaratılınca
# yeni IP'yi görmeyip 502 döndürüyor.
ssh -i "$KEY" -o BatchMode=yes "root@$HOST" \
  "cd $REMOTE_DIR && docker compose restart caddy </dev/null >/dev/null 2>&1; sleep 8"

echo "== Doğrulama"
ssh -i "$KEY" -o BatchMode=yes "root@$HOST" "bash -s" <<'VERIFY'
cd /opt/haz
docker compose ps --format '  {{.Service}}  {{.State}}' </dev/null
for d in haz pietra; do
  echo "  https://$d.hazmeyhane.com.tr/health -> $(curl -s -o /dev/null -w '%{http_code}' --max-time 15 https://$d.hazmeyhane.com.tr/health)"
done
VERIFY
echo "== Bitti"
