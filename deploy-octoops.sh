#!/usr/bin/env bash
# Despliega el árbol de trabajo actual (con cambios sin commit) en el EC2 de OctoOps.
# El .env del servidor no se toca. Antes de cambiar nada hace backup de la base
# `beauty` y guarda la imagen anterior como beauty-assistant:prev.
#
# Uso: ./deploy-octoops.sh
# Volver atrás:
#   ssh ... 'docker tag beauty-assistant:prev beauty-assistant:latest && cd ~/beauty-assistant && docker compose up -d'
set -euo pipefail

cd "$(dirname "$0")"
# KEY y HOST vienen de .deploy.env (no versionado) o del entorno.
[ -f .deploy.env ] && source .deploy.env
: "${KEY:?Define KEY (ruta a la llave .pem) en .deploy.env}"
: "${HOST:?Define HOST (usuario@servidor) en .deploy.env}"
SSH=(ssh -i "$KEY" -o ConnectTimeout=15 "$HOST")

STAMP=$(date +%Y%m%d-%H%M%S)
TARBALL=$(mktemp --suffix=.tgz)
trap 'rm -f "$TARBALL"' EXIT

echo "📦 Empaquetando código (archivos versionados y nuevos, sin .env ni demos)..."
git ls-files -co --exclude-standard -z \
  | grep -zv -e '^docs/demo/' -e '^\.env' \
  | while IFS= read -r -d '' f; do if [ -e "$f" ]; then printf '%s\0' "$f"; fi; done \
  | tar --null -T - -czf "$TARBALL"
scp -i "$KEY" -q "$TARBALL" "$HOST:/tmp/beauty-src-$STAMP.tgz"

"${SSH[@]}" STAMP="$STAMP" bash -s <<'REMOTE'
set -euo pipefail
cd ~/beauty-assistant
# El compose del servidor puede llamarse docker-compose.yml o docker-compose.prod.yml
COMPOSE=(docker compose)
[ -f docker-compose.yml ] || [ -f compose.yaml ] || COMPOSE=(docker compose -f docker-compose.prod.yml)

echo "💾 Backup de la base de datos..."
DB_URL=$(grep -E '^DATABASE_URL=' .env | cut -d= -f2-)
DB_USER=$(echo "$DB_URL" | sed -E 's#^[^/]*//([^:@]+).*#\1#')
DB_NAME=$(echo "$DB_URL" | sed -E 's#.*/([^/?]+)(\?.*)?$#\1#')
DB_CONTAINER=$(docker ps --format '{{.Names}} {{.Image}}' | awk '$2 ~ /postgres/ {print $1; exit}')
mkdir -p backups
docker exec "$DB_CONTAINER" pg_dump -U "$DB_USER" "$DB_NAME" | gzip > "backups/$DB_NAME-$STAMP.sql.gz"
echo "   backups/$DB_NAME-$STAMP.sql.gz ($(du -h "backups/$DB_NAME-$STAMP.sql.gz" | cut -f1)) desde $DB_CONTAINER"

echo "🔨 Compilando imagen..."
rm -rf src && mkdir src && tar -xzf "/tmp/beauty-src-$STAMP.tgz" -C src && rm "/tmp/beauty-src-$STAMP.tgz"
docker tag beauty-assistant:latest beauty-assistant:prev
docker build -q -t beauty-assistant:latest src

echo "🔄 Reiniciando contenedor..."
"${COMPOSE[@]}" up -d

echo "⏳ Esperando /health..."
for i in $(seq 1 30); do
  if docker exec beauty-assistant python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" 2>/dev/null; then
    echo "✅ App arriba"
    docker logs --tail 15 beauty-assistant
    docker exec "$DB_CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -tAc \
      "SELECT 'business_hours: ' || count(*) FROM information_schema.columns WHERE table_name='salons' AND column_name='business_hours'"
    exit 0
  fi
  sleep 2
done
echo "❌ La app no respondió. Logs:"
docker logs --tail 40 beauty-assistant
echo "Para volver atrás: docker tag beauty-assistant:prev beauty-assistant:latest && ${COMPOSE[*]} up -d"
exit 1
REMOTE

echo "✨ Desplegado. Prueba escribiéndole al bot por WhatsApp."
