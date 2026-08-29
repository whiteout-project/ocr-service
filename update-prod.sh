#!/usr/bin/env bash
# Update the OCR service to the latest published image and recreate it if the
# image changed. Manual equivalent of the optional Watchtower sidecar - use this
# if you dropped Watchtower or want to update on your own schedule. Run as root.
set -euo pipefail

cd "$(dirname "$0")"
COMPOSE="docker compose -f docker-compose.prod.yml"

if [ ! -f .env ]; then
    echo "ERROR: .env is missing." >&2
    exit 1
fi

# Image ID the container runs now, so we can report whether the pull changed it.
before="$(docker inspect --format '{{.Image}}' ocr-service 2>/dev/null || echo none)"

echo "Pulling latest images..."
$COMPOSE pull

echo "Recreating containers whose image changed..."
$COMPOSE up -d

after="$(docker inspect --format '{{.Image}}' ocr-service 2>/dev/null || echo none)"
echo
if [ "$before" != "$after" ]; then
    echo "Updated: ${before} -> ${after}"
    docker image prune -f
else
    echo "Already on the latest image; nothing changed."
fi

echo
$COMPOSE ps
