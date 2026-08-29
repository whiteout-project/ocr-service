#!/usr/bin/env bash
# Bring the OCR service up in production from the published image (no build).
# Run as root on the Docker host / LXC. Pulls the image, starts the containers
# as daemons, then exits. Re-run any time; it is idempotent.
set -euo pipefail

cd "$(dirname "$0")"
COMPOSE="docker compose -f docker-compose.prod.yml"

if [ ! -f .env ]; then
    echo "ERROR: .env is missing. Copy .env.example to .env and set OCR_IMAGE" >&2
    echo "       and CLOUDFLARE_TUNNEL_TOKEN before running this." >&2
    exit 1
fi

# If the GHCR package is private, run 'docker login ghcr.io' once beforehand.
echo "Pulling images..."
$COMPOSE pull

echo "Starting containers..."
$COMPOSE up -d

echo
$COMPOSE ps
