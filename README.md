# OCR service

Standalone OCR worker for the WOSLand Python Discord bot. Runs RapidOCR behind a small HTTP API so a bot can offload OCR instead of processing screenshots locally.

**This is an independent service.** It does not import or depend on any bot; a bot is just a client that POSTs images to it. One running instance can back many bots.

## Point a bot at it

On the **bot**, set:

    OCR_REMOTE_URL=http://your-ocr-host:8080
    OCR_REMOTE_TOKEN=your-own-secret   # optional; only for a PRIVATE instance
    OCR_REMOTE_TIMEOUT=60              # optional, seconds

Leave `OCR_REMOTE_URL` unset and the bot uses local OCR. On any request failure the bot falls back to its local engine, so a restart or outage here never breaks OCR.

The bot ships with a **baked-in shared key** (sent as `X-API-Key`), so it can call a public instance out of the box. Only set `OCR_REMOTE_TOKEN` if you run a private instance and want your own key - in which case set the same value here and on the service (see below).

## Endpoints

- `POST /ocr` - form `image` (file) + `lang` -> `{"text": "..."}`
- `POST /ocr/boxes` - form `image` (file) + `lang` -> `{"results": [{"text": ..., "box": [[x,y],...]}, ...]}`
- `GET /health` -> `{"ok": true, "langs_loaded": [...], "concurrency": N, "max_queue": N, "in_flight": N}`
- `GET /metrics` -> usage counters: `{"total": N, "today": N, "by_day": {...}, "by_status": {...}, "by_endpoint": {...}, "by_lang": {...}}`

All `POST` requests must carry the `X-API-Key` header. Other responses you may see: `400` (unsupported/undecodable/oversized-by-pixels image), `401` (bad/missing key), `413` (body over `MAX_UPLOAD_BYTES`), `429` (queue full - retry shortly).

`lang` codes match the bot's OCR language list (en, ch, japan, korean, chinese_cht, latin, arabic, cyrillic, devanagari). Other codes fall back to en, and only these languages are loaded.

## Service env vars

- `OCR_REMOTE_TOKEN` - the `X-API-Key` clients must send. Defaults to the shared baked-in key (so the public fleet works out of the box). Set it to your own long random value for a private instance, and set the same value on every bot.
- `OCR_NUM_THREADS` - onnxruntime threads per engine. `0` (default) uses all cores. Concurrency auto-derives from this (`cpu / threads`, min 1) so the CPU is never oversubscribed; cap threads on a shared host.
- `MAX_OCR_DIM` - max image dimension before downscale (default 1600).
- `MAX_UPLOAD_BYTES` - reject larger request bodies before decoding (default 15 MB).
- `OCR_MAX_QUEUE` - max requests in flight before new ones get `429` (default 16).
- `PORT` - only used when running `python app.py` directly (default 8080).
- `USAGE_DB_PATH` - SQLite file backing `GET /metrics` (default `db/usage.sqlite`, kept in the mounted `db/` volume so counts survive restarts). Set empty to turn usage tracking off.

## Usage metrics

`GET /metrics` reports how much the service is being used, aggregated per day and persisted in a small SQLite file (`db/usage.sqlite`). Both compose files mount a `db/` volume so the counts survive restarts and Watchtower auto-updates. It counts every `/ocr` and `/ocr/boxes` request (including `401`/`429`), broken down by day, HTTP status, endpoint, and language; there is no per-bot attribution (all bots share one key). Like `/health` it needs no API key, so keep it behind the tunnel with the rest of the service. Set `USAGE_DB_PATH=` empty to disable.

## Run

Docker:

    docker compose up -d --build

or:

    docker build -t ocr-service .
    docker run -d --name ocr-service -p 8080:8080 ocr-service

Local (dev):

    pip install -r requirements.txt
    python app.py

The container runs as a non-root user and has `mem_limit` / `pids_limit` caps in `docker-compose.yml` - tune them to your box. All OCR models are baked into the image at build, so a box needs no model download at runtime.

## Run a pre-built image (fleet / multi-host)

To run the service on one or more hosts, pull the published image instead of building it. It is multi-arch (amd64 + arm64) with all OCR models baked in, so there is nothing to compile or download on the box.

A box needs only `docker-compose.prod.yml` and a `.env` with `OCR_IMAGE` and `CLOUDFLARE_TUNNEL_TOKEN` set:

    docker compose -f docker-compose.prod.yml pull
    docker compose -f docker-compose.prod.yml up -d

`docker-compose.prod.yml` includes the cloudflared sidecar and an optional Watchtower service that auto-updates the container when a new image is published - point `OCR_IMAGE` at a moving tag (`ghcr.io/whiteout-project/ocr-service:latest`) for that, or pin a version (`:1.0.0`) and update on your own schedule. Every box runs the same image, so OCR output is identical across hosts.

### Deploy and update with the helper scripts

Two scripts wrap the commands above (both run as root, pull the published image, and exit - they never build on the box):

- **`start-prod.sh`** - first-time bring-up: pulls the image and starts the containers as daemons. Re-run any time; it is idempotent.
- **`update-prod.sh`** - pulls the latest image and recreates the container only if it changed, then reports whether anything updated and prunes the old image. This is the manual equivalent of the Watchtower sidecar - use it if you dropped Watchtower or prefer to update on your own schedule.

```
chmod +x start-prod.sh update-prod.sh
./start-prod.sh     # first deploy
./update-prod.sh    # later, to pull a new release
```

**Publishing a new version** happens from your dev machine, not the box: push a version tag and CI ([.github/workflows/docker-publish.yml](.github/workflows/docker-publish.yml)) builds and pushes the multi-arch image to GHCR.

```
git tag v1.0.1 && git push --tags
```

Boxes on `:latest` then pick it up via Watchtower automatically, or on the next `./update-prod.sh`. If the GHCR package is private, run `docker login ghcr.io` once on each box first.

### Sizing and load sharing

OCR is CPU-bound, so per-box throughput scales with cores, not RAM. With the `MALLOC_ARENA_MAX=2` cap (set in the image) each resident language engine is ~250 MB, so RAM is rarely the limit. For a busy public box, set `OCR_NUM_THREADS=2` (not the default `0`, which runs one all-core job at a time and serializes requests) so several OCRs run in parallel, and give it 4-8+ vCPU. A saturated box returns `429` and the calling bot falls back to local OCR, so over-subscription degrades gracefully rather than failing.

To spread load across machines on one hostname, either run the cloudflared sidecar with the **same tunnel token** on every box (Cloudflare distributes across the replicas - free, but not load-aware or weightable), or put a **Cloudflare Load Balancer** in front with each box as a health-checked, weighted origin (best for mixed-size boxes - weight the bigger hosts higher).

## Security

This service decodes attacker-controllable image bytes and runs CPU-heavy OCR, so it ships with several guards: a request-size cap (`MAX_UPLOAD_BYTES`), a CPU concurrency cap with `429` shedding (`OCR_MAX_QUEUE`), a decoded-pixel cap (decompression-bomb guard), an image-format allowlist (PNG/JPEG/WEBP/BMP only), a language allowlist that bounds the engine cache, a non-root container, and container resource limits. Keep these in mind if you change defaults.

**The shared key is a gate, not a secret.** It ships in the bot's source, so it only filters drive-by traffic - it does not stop anyone who reads the repo. Treat it accordingly:

- **Bots on a private LAN with the service:** bind it to the LAN/loopback and firewall the port. The baked-in key is then a fine gate; you need nothing more.
- **Remote bots (over the internet):** do **not** publish `:8080` directly. Put it behind a **Cloudflare Tunnel** (sidecar block is in `docker-compose.yml`): drop the published port and point the tunnel at `http://ocr:8080` (the `ocr` service name on the compose network; use `http://localhost:8080` only if you run cloudflared outside this compose project). You get TLS, no open inbound port, and a hidden origin. For real "only my bots" auth at the edge, add **Cloudflare Access service tokens** (or mTLS) - the M2M equivalent of a login. Keep `OCR_REMOTE_TOKEN` set as defense-in-depth behind the tunnel.

The service has no TLS of its own; the tunnel / a reverse proxy provides it.
