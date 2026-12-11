#!/usr/bin/env bash
# Бэкап PostgreSQL прод-стека (docker-compose.prod.yml): pg_dump | gzip
# в backups/opentowork_<дата_час>.sql.gz, хранятся последние 14 копий.
#
# Вручную:      ./scripts/backup_pg.sh
# По расписанию (crontab -e):
#   0 4 * * * cd /opt/opentowork && ./scripts/backup_pg.sh >> backups/backup.log 2>&1
#
# Восстановление — см. DEPLOY_VPS.md, раздел «Бэкапы и восстановление».
set -euo pipefail
cd "$(dirname "$0")/.."

# юзер/база — те же значения, что читает docker-compose.prod.yml из .env
# (|| true: нет переменной в .env — это норма, берём дефолт, а не падаем)
env_value() {
  grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | cut -d'#' -f1 | tr -d ' ' || true
}
PGUSER="$(env_value POSTGRES_USER)"; PGUSER="${PGUSER:-otw}"
PGDB="$(env_value POSTGRES_DB)";   PGDB="${PGDB:-opentowork}"

STAMP="$(date +%F_%H-%M)"
mkdir -p backups

# pipefail: если pg_dump упал — скрипт завершится с ошибкой, а не запишет битый дамп
docker compose -f docker-compose.prod.yml exec -T postgres \
  pg_dump -U "$PGUSER" "$PGDB" | gzip > "backups/opentowork_${STAMP}.sql.gz"

# ротация: оставляем 14 newest
ls -1t backups/opentowork_*.sql.gz | tail -n +15 | xargs -r rm --
echo "OK: backups/opentowork_${STAMP}.sql.gz"
