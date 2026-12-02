# OCR Service

A small HTTP service that reads text from screenshots using [RapidOCR](https://github.com/RapidAI/RapidOCR). The WOSLand Discord bots can send their screenshots here instead of running OCR on their own host. One instance can serve many bots.

## Connect a bot

In the bot, open **Maintenance** > **External OCR Service** (Global Admin only) and enter the address of the service. The field is pre-filled with the free shared instance, `https://ocr.whiteout-bot.com`. Leave it blank to use local OCR.

You can also configure the bot with environment variables. An address saved in the menu takes priority over `OCR_REMOTE_URL`.

| Variable | Purpose |
| --- | --- |
| `OCR_REMOTE_URL` | Address of the service, for example `http://your-ocr-host:8080` |
| `OCR_REMOTE_TOKEN` | API key, if your instance uses its own (see [Security](#security)) |
| `OCR_REMOTE_TIMEOUT` | Seconds to wait for a response (default `60`) |

If a request fails, the bot reads that screenshot with its local OCR instead.

## Run your own instance

Both options require Docker with Compose. Start by cloning the repository and creating your `.env` file:

```bash
git clone https://github.com/whiteout-project/ocr-service.git
cd ocr-service
cp .env.example .env
```

### On your own network

```bash
docker compose up -d --build
```

This builds the image and serves it on port 8080. The build downloads the OCR models for every supported language.

### On the internet

`docker-compose.prod.yml` runs the published image (amd64 and arm64) behind a Cloudflare Tunnel.

1. Create a tunnel in the Cloudflare dashboard and point its public hostname at `http://ocr:8080`.
2. Set `CLOUDFLARE_TUNNEL_TOKEN` in `.env` to the tunnel's token.
3. Start the service as root:

```bash
./start-prod.sh
```

### Update

`docker-compose.prod.yml` includes Watchtower, which checks for a new image every 5 minutes and restarts the service when it finds one. Watchtower has access to the Docker socket, which is equivalent to root on the host. Remove the `watchtower` block if you prefer to update by hand:

```bash
./update-prod.sh
```

To stay on a fixed version, set `OCR_IMAGE` in `.env` to a version tag such as `ghcr.io/whiteout-project/ocr-service:1.0.2`.

If you build the image yourself, run `git pull` and then `docker compose up -d --build`.

### Run without Docker

For development, with Python 3.11 or newer:

```bash
pip install -r requirements.txt
python app.py
```

## Configuration

Set these in `.env`. The defaults suit most instances.

| Variable | Default | Purpose |
| --- | --- | --- |
| `OCR_REMOTE_TOKEN` | shared key | API key that bots must send |
| `OCR_NUM_THREADS` | `0` | CPU threads per OCR job. `0` uses all cores for one job at a time |
| `OCR_MAX_QUEUE` | `16` | Requests accepted at once before new ones get a `429` |
| `MAX_OCR_DIM` | `1600` | Images with a longer edge than this (in pixels) are scaled down |
| `MAX_UPLOAD_BYTES` | `15728640` (15 MB) | Largest request accepted, based on its `Content-Length` header |
| `USAGE_DB_PATH` | `db/usage.sqlite` | Where usage counts are stored. Set it to empty to turn them off |
| `PORT` | `8080` | Port for `python app.py`. Docker always uses 8080 |
| `OCR_IMAGE` | `...:latest` (in `.env.example`) | Image used by `docker-compose.prod.yml` |
| `CLOUDFLARE_TUNNEL_TOKEN` | empty | Tunnel token used by `docker-compose.prod.yml` |

### Performance

OCR speed depends mainly on the CPU. Each language in use takes about 250 MB of memory. Both compose files set a `mem_limit` you can adjust.

The service runs as many jobs in parallel as your core count divided by `OCR_NUM_THREADS`. For a busy instance, use at least 4 vCPUs and set `OCR_NUM_THREADS=2`.

To spread the load over several hosts, run the same tunnel token on each one and Cloudflare distributes the requests. A Cloudflare Load Balancer also lets you give larger hosts a bigger share.

## API

| Endpoint | API key | Returns |
| --- | --- | --- |
| `POST /ocr` | yes | `{"text": "..."}` |
| `POST /ocr/boxes` | yes | `{"results": [{"text": "...", "box": [[x, y], ...]}, ...]}` |
| `GET /health` | no | Service status, loaded languages and current load |
| `GET /metrics` | no | Request counts by day (last 30), status, endpoint and language, plus totals |

The `POST` endpoints take two form fields, `image` and `lang`, with the key in the `X-API-Key` header:

```bash
curl -H "X-API-Key: your-key" -F "image=@screenshot.png" -F "lang=en" http://localhost:8080/ocr
```

**Images:** PNG, JPEG, WEBP or BMP.

**Languages:** `en`, `ch`, `japan`, `korean`, `chinese_cht`, `latin`, `arabic`, `cyrillic`, `devanagari`. Anything else is read as `en`.

| Status | Meaning |
| --- | --- |
| `400` | The image is corrupt, too large or in an unsupported format |
| `401` | The API key is missing or wrong |
| `413` | The request is larger than `MAX_UPLOAD_BYTES` |
| `422` | A required form field is missing or invalid |
| `429` | The queue is full, try again shortly |

## Security

The default API key is public, because it ships in the source code of the bots. To limit an instance to your own bots, set `OCR_REMOTE_TOKEN` to a long random value on the service and the same value on each bot.

On a private network, publish the port only on the host's LAN address. Change the `ports` entry in `docker-compose.yml`, for example to `"192.168.1.10:8080:8080"`.

On the internet, use the Cloudflare Tunnel setup above. It provides HTTPS and keeps port 8080 closed. Anyone who knows the hostname can open `/health` and `/metrics`. To hide `/metrics`, block that path with a Cloudflare custom rule. Keep `/health` open, since the bots check it when they start.

The container runs as a non-root user with memory and process limits. The service also limits upload size, image dimensions, image formats, languages and queue length.

## Publish a release

Push a version tag. [GitHub Actions](.github/workflows/docker-publish.yml) builds the image for both architectures and publishes it to GHCR as that version and as `latest`.

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

## License

[MIT](LICENSE)
