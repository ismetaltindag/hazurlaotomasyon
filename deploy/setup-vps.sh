#!/usr/bin/env bash
# Taze bir Ubuntu/Debian VPS'i uygulamayı çalıştırmaya hazırlar.
#
#   ssh root@SUNUCU_IP 'bash -s' < deploy/setup-vps.sh
#
# Yeniden çalıştırılabilir (idempotent): kurulu olanı tekrar kurmaz, hiçbir
# şeyi silmez. Uygulamayı BAŞLATMAZ — yalnızca zemini hazırlar; kodu yükleyip
# `docker compose up` demek ayrı adım.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/haz}
TZ_NAME=${TZ_NAME:-Europe/Istanbul}
SWAP_MB=${SWAP_MB:-2048}

say() { printf '\n\033[1m== %s\033[0m\n' "$1"; }
ok()  { printf '   ✓ %s\n' "$1"; }

if [[ $EUID -ne 0 ]]; then
  echo "Bu script root olarak çalışmalı (Hetzner varsayılanı root'tur)." >&2
  exit 1
fi

say "1/8 Sistem paketleri"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg ufw fail2ban unattended-upgrades
ok "temel paketler kurulu"

say "2/8 Saat dilimi"
timedatectl set-timezone "$TZ_NAME"
ok "$(timedatectl show -p Timezone --value)"

say "3/8 Takas alanı (swap)"
# CX22'de 4 GB RAM var. Postgres + iki uvicorn + Caddy rahat sığıyor, ama
# `docker compose build` sırasında pip/Pillow derlemesi tepe yapıyor; swap
# olmadan OOM killer build'i yarıda kesebiliyor.
if swapon --show | grep -q '/swapfile'; then
  ok "swap zaten var ($(swapon --show=SIZE --noheadings | head -1 | tr -d ' '))"
else
  fallocate -l "${SWAP_MB}M" /swapfile
  chmod 600 /swapfile
  mkswap -q /swapfile
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  ok "${SWAP_MB} MB swap açıldı"
fi

say "4/8 Docker"
if command -v docker >/dev/null 2>&1; then
  ok "docker zaten kurulu ($(docker --version))"
else
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
    | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  chmod a+r /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -qq
  apt-get install -y -qq docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin
  ok "docker kuruldu ($(docker --version))"
fi
systemctl enable --now docker >/dev/null 2>&1 || true

say "5/8 Güvenlik duvarı"
# SSH'i kapatmadan önce izin ver — sırayı ters yapmak oturumu kilitler.
ufw allow 22/tcp    >/dev/null
ufw allow 80/tcp    >/dev/null
ufw allow 443/tcp   >/dev/null
ufw default deny incoming  >/dev/null
ufw default allow outgoing >/dev/null
ufw --force enable >/dev/null
ok "yalnızca 22/80/443 açık"
# NOT: Postgres portu (5432) compose'da dışarıya açılmıyor; ufw'de de yok.
# İkisi birden gerekiyor — Docker kendi iptables kurallarını ufw'nin önüne
# koyduğu için `ports:` ile açılan bir port ufw'ye rağmen erişilebilir olur.

say "6/8 SSH kaba kuvvet koruması"
systemctl enable --now fail2ban >/dev/null 2>&1 || true
ok "fail2ban çalışıyor"

say "7/8 Otomatik güvenlik güncellemeleri"
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
ok "unattended-upgrades açık"

say "8/8 Uygulama dizinleri"
mkdir -p "$APP_DIR"/data/haz/storage "$APP_DIR"/data/pietra/storage
# Konteynerdeki uvicorn root çalışıyor; yine de dizinler dışarıdan okunmasın.
chmod 750 "$APP_DIR"
ok "$APP_DIR hazır"

cat <<EOF

Sunucu hazır. Sıradaki adımlar (yerel makineden):

  1) Kodu yükle:
       tar --exclude-vcs -czf - --exclude='*.db*' --exclude=storage \\
           --exclude=__pycache__ --exclude='*.log' --exclude=data \\
           --exclude=scripts/_shots -C . . \\
         | ssh root@SUNUCU_IP "tar -xzf - -C $APP_DIR"

  2) Sunucuda env dosyalarını doldur:
       ssh root@SUNUCU_IP
       cd $APP_DIR
       cp deploy/haz.env.example    deploy/haz.env
       cp deploy/pietra.env.example deploy/pietra.env
       nano deploy/haz.env          # bot token, admin id, alan adı, Postgres şifresi
       nano deploy/pietra.env
       nano deploy/Caddyfile        # alan adları + e-posta
       echo "POSTGRES_PASSWORD=\$(openssl rand -hex 24)" > .env
       #   ^ bu şifreyi iki env dosyasındaki DATABASE_URL'e de yaz

  3) Başlat:
       docker compose up -d --build
       docker compose logs -f app_haz     # migration çıktısını burada gör

  4) BotFather'da her bot için /setdomain (haz.… ve pietra.…)

EOF
