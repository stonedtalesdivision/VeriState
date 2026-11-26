#!/usr/bin/env bash
set -euo pipefail

# Idempotent VPS bootstrap script for Ubuntu/Debian hosts.
APP_DIR="${APP_DIR:-/opt/veristate}"
cd "$APP_DIR"

if ! command -v docker >/dev/null 2>&1; then
  echo "Installing Docker..."
  curl -fsSL https://get.docker.com | sh
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Installing Docker Compose plugin..."
  apt-get update && apt-get install -y docker-compose-plugin
fi

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example"
fi

SANDBOX_IMAGE=$(grep -E '^VERISTATE_SANDBOX_IMAGE=' .env | cut -d= -f2- || echo "python:3.11-slim")
SANDBOX_IMAGE="${SANDBOX_IMAGE:-python:3.11-slim}"

echo "Pulling sandbox image: $SANDBOX_IMAGE"
docker pull "$SANDBOX_IMAGE"

COMPOSE_PROFILES=""
if [ "${ENABLE_CADDY:-false}" = "true" ]; then
  COMPOSE_PROFILES="--profile caddy"
fi

echo "Building and starting VeriState..."
docker compose $COMPOSE_PROFILES up -d --build

echo "Waiting for health check..."
for i in $(seq 1 20); do
  if docker exec veristate-api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).read().decode())" 2>/dev/null; then
    echo "VeriState is healthy."
    exit 0
  fi
  sleep 2
done

echo "VeriState failed health check; recent logs:"
docker compose logs --tail=50
exit 1
