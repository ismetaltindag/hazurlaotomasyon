#!/usr/bin/env bash
set -Eeuo pipefail

# Usage: bash deploy/ci-deploy.sh <release_dir> [live_dir] [git_sha]
# Deploys one tested release to the two live app containers while preserving
# .env files, PostgreSQL data and receipt storage. Database dumps and the
# previous Docker image are kept for manual rollback if a schema rollback is
# ever needed.

RELEASE_DIR="${1:?release_dir gerekli}"
LIVE_DIR="${2:-/opt/haz}"
GIT_SHA="${3:-unknown}"
BACKUP_ROOT="/opt/haz-release-backups"
STAMP="$(date +%Y%m%d-%H%M%S)-${GIT_SHA:0:12}"
BACKUP_DIR="$BACKUP_ROOT/$STAMP"
ROLLBACK_IMAGE="haz-expense-agent:rollback-$STAMP"
CANDIDATE_IMAGE="haz-expense-agent:candidate-${GIT_SHA:0:12}"

umask 077

if [[ ! -f "$RELEASE_DIR/docker-compose.yml" || ! -f "$RELEASE_DIR/Dockerfile" ]]; then
  echo "Release paketi eksik: docker-compose.yml/Dockerfile bulunamadı" >&2
  exit 2
fi

if [[ ! -d "$LIVE_DIR" || ! -f "$LIVE_DIR/docker-compose.yml" ]]; then
  echo "Canlı dizin bulunamadı: $LIVE_DIR" >&2
  exit 2
fi

install -d -m 700 "$BACKUP_DIR"

cd "$LIVE_DIR"
echo "[deploy] Veritabanı yedekleri alınıyor: $BACKUP_DIR"
docker compose exec -T db pg_dump -U haz -Fc haz_expense > "$BACKUP_DIR/haz_expense.dump"
docker compose exec -T db pg_dump -U haz -Fc pietra_expense > "$BACKUP_DIR/pietra_expense.dump"

echo "[deploy] Mevcut kod yedekleniyor"
tar \
  --exclude='./data' \
  --exclude='./backups' \
  --exclude='./.env' \
  --exclude='./deploy/haz.env' \
  --exclude='./deploy/pietra.env' \
  -czf "$BACKUP_DIR/live-code-before-deploy.tar.gz" .

if docker image inspect haz-expense-agent:latest >/dev/null 2>&1; then
  docker image tag haz-expense-agent:latest "$ROLLBACK_IMAGE"
fi

echo "[deploy] Aday image build ediliyor: $CANDIDATE_IMAGE"
docker build -t "$CANDIDATE_IMAGE" "$RELEASE_DIR"

echo "[deploy] Yeni release canlı dizine aktarılıyor"
cp -a "$RELEASE_DIR"/. "$LIVE_DIR"/
printf '%s\n' "$GIT_SHA" > "$LIVE_DIR/.deployed-sha"

# Compose both services point to this shared image name.
docker image tag "$CANDIDATE_IMAGE" haz-expense-agent:latest

cd "$LIVE_DIR"
echo "[deploy] HAZ ve Pietra yeniden oluşturuluyor"
docker compose up -d --no-deps --force-recreate app_haz app_pietra

ready() {
  local service="$1"
  docker compose exec -T "$service" python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=5).read()" \
    >/dev/null 2>&1
}

for _ in $(seq 1 30); do
  if ready app_haz && ready app_pietra; then
    echo "[deploy] OK: HAZ ve Pietra ready"
    docker compose ps
    exit 0
  fi
  sleep 2
done

echo "[deploy] Readiness başarısız; son loglar:" >&2
docker compose logs --tail=120 app_haz app_pietra >&2 || true

# Application rollback only. Database dumps are intentionally NOT restored
# automatically because doing so could erase writes made after deployment.
if docker image inspect "$ROLLBACK_IMAGE" >/dev/null 2>&1; then
  echo "[deploy] Önceki uygulama image'ına dönülüyor" >&2
  docker image tag "$ROLLBACK_IMAGE" haz-expense-agent:latest
  tar -xzf "$BACKUP_DIR/live-code-before-deploy.tar.gz" -C "$LIVE_DIR"
  cd "$LIVE_DIR"
  docker compose up -d --no-deps --force-recreate app_haz app_pietra || true
fi

exit 1
