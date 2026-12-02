"""
Standalone OCR service. Wraps RapidOCR behind a small HTTP API so the bear-hunt /
attendance Discord bots can offload OCR instead of running onnxruntime locally.

This is an independent service: it does not import or depend on any bot. A bot is
just a client - it POSTs images here when OCR_REMOTE_URL is set. The response
shapes mirror the bot's local OCR (same text / boxed output, same MAX_OCR_DIM
downscale) so a bot gets identical results whether it runs OCR locally or here.

Requests authenticate with an X-API-Key header (see SHARED_OCR_KEY below).
"""
import asyncio
import hmac
import io
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import numpy as np
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.datastructures import Headers
from fastapi.responses import JSONResponse
from PIL import Image
from rapidocr import RapidOCR, LangRec

logger = logging.getLogger(__name__)

# Cap decoded pixels so a crafted file can't expand to billions and OOM the box.
Image.MAX_IMAGE_PIXELS = 25_000_000

DEFAULT_LANG = "en"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


# Baked-in shared key (sent as X-API-Key), like the gift-code API key: a gate not
# a secret, so the limits below do the real protecting. Override for a private one.
SHARED_OCR_KEY = "wos_ks_ocr_shared_key"
OCR_TOKEN = os.environ.get("OCR_REMOTE_TOKEN", "").strip() or SHARED_OCR_KEY

# onnxruntime threads per engine; 0 = one per core.
OCR_NUM_THREADS = _int_env("OCR_NUM_THREADS", 0)

# Max image edge before downscale (matches the bot for identical output).
MAX_OCR_DIM = _int_env("MAX_OCR_DIM", 1600)

# Reject larger request bodies before decoding.
MAX_UPLOAD_BYTES = _int_env("MAX_UPLOAD_BYTES", 15 * 1024 * 1024)

# Cap concurrent OCR to cpu/threads (min 1) to avoid CPU oversubscription; shed
# with 429 past OCR_MAX_QUEUE in flight.
_threads_per_engine = OCR_NUM_THREADS if OCR_NUM_THREADS > 0 else (os.cpu_count() or 1)
OCR_CONCURRENCY = max(1, (os.cpu_count() or 1) // _threads_per_engine)
OCR_MAX_QUEUE = _int_env("OCR_MAX_QUEUE", 16)
_ocr_sem = asyncio.Semaphore(OCR_CONCURRENCY)
_in_flight = 0

# Languages the bots use; bounds the engine cache and blocks lang-cycling abuse.
ALLOWED_LANGS = {"en", "ch", "japan", "korean", "chinese_cht",
                 "latin", "arabic", "cyrillic", "devanagari"}

# Only the formats real screenshots use, to shrink Pillow's parser surface.
ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP", "BMP"}

# Persistent per-day usage counters so /metrics survives restarts (mount db/ as a
# volume). Best-effort: any DB error is logged, never fails a request. Each call
# opens its own short-lived connection, so nothing is shared across threads.
USAGE_DB_PATH = os.environ.get("USAGE_DB_PATH", "db/usage.sqlite").strip()
# Only these are counted, so random 404 probes can't bloat the counter table.
_COUNTED_PATHS = {"/ocr", "/ocr/boxes"}


@contextmanager
def _usage_conn():
    """A short-lived counter-DB connection, always closed on exit."""
    conn = sqlite3.connect(USAGE_DB_PATH, timeout=30.0)
    try:
        yield conn
    finally:
        conn.close()


def _init_usage_db() -> None:
    """Create the db/ dir and counter table once at startup; best-effort."""
    if not USAGE_DB_PATH:
        return
    try:
        os.makedirs(os.path.dirname(USAGE_DB_PATH) or ".", exist_ok=True)
        with _usage_conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS usage_daily ("
                "day TEXT NOT NULL, endpoint TEXT NOT NULL, status INTEGER NOT NULL, "
                "lang TEXT NOT NULL DEFAULT '', count INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (day, endpoint, status, lang))")
            conn.commit()
    except Exception as exc:
        logger.error(f"usage DB init failed: {exc}")
        print(f"usage DB init failed: {exc}")


def _record_usage(endpoint: str, status: int, lang: str) -> None:
    """Bump today's (endpoint, status, lang) counter by one; best-effort."""
    if not USAGE_DB_PATH:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with _usage_conn() as conn:
            conn.execute(
                "INSERT INTO usage_daily (day, endpoint, status, lang, count) "
                "VALUES (?, ?, ?, ?, 1) ON CONFLICT(day, endpoint, status, lang) "
                "DO UPDATE SET count = count + 1",
                (day, endpoint, status, lang))
            conn.commit()
    except Exception as exc:
        logger.error(f"usage record failed: {exc}")
        print(f"usage record failed: {exc}")


def _read_usage():
    """All counter rows, or None if tracking is disabled/unavailable."""
    if not USAGE_DB_PATH:
        return None
    try:
        with _usage_conn() as conn:
            return conn.execute(
                "SELECT day, endpoint, status, lang, count FROM usage_daily").fetchall()
    except Exception as exc:
        logger.error(f"usage read failed: {exc}")
        print(f"usage read failed: {exc}")
        return None


_init_usage_db()


class UnsupportedImageError(Exception):
    """Image whose detected format isn't in ALLOWED_FORMATS."""


_engines: "dict[str, RapidOCR]" = {}


def _get_engine(lang: str) -> RapidOCR:
    """Cached engine for `lang`; unknown or non-allowlisted langs fall back to default."""
    if lang not in ALLOWED_LANGS:
        lang = DEFAULT_LANG
    try:
        lang_rec = LangRec(lang)
    except ValueError:
        lang, lang_rec = DEFAULT_LANG, LangRec(DEFAULT_LANG)
    eng = _engines.get(lang)
    if eng is None:
        params = {"Rec.lang_type": lang_rec}
        if OCR_NUM_THREADS > 0:
            params["EngineConfig.onnxruntime.intra_op_num_threads"] = OCR_NUM_THREADS
            params["EngineConfig.onnxruntime.inter_op_num_threads"] = OCR_NUM_THREADS
        eng = RapidOCR(params=params)
        _engines[lang] = eng
    return eng


def _run(image_bytes: bytes, lang: str):
    """Decode, downscale to MAX_OCR_DIM, run OCR. Mirrors the bot's local path."""
    with Image.open(io.BytesIO(image_bytes)) as src:
        if src.format not in ALLOWED_FORMATS:
            raise UnsupportedImageError(src.format)
        image = src.convert("RGB")
    try:
        if max(image.size) > MAX_OCR_DIM:
            image.thumbnail((MAX_OCR_DIM, MAX_OCR_DIM), Image.LANCZOS)
        return _get_engine(lang)(np.array(image))
    finally:
        image.close()


def _box_to_list(box):
    """Normalise a box (numpy array or nested seq) to [[x, y], ...] floats."""
    return np.asarray(box, dtype=float).tolist()


def _text(image_bytes: bytes, lang: str) -> str:
    """Space-joined text. Mirrors the bot's _ocr_image_with_engine."""
    result = _run(image_bytes, lang)
    if not result:
        return ""
    if hasattr(result, "txts") and result.txts:
        return " ".join(str(t) for t in result.txts)
    if hasattr(result, "__iter__"):
        texts = [str(item[1]) for item in result
                 if isinstance(item, (list, tuple)) and len(item) >= 2]
        return " ".join(texts)
    return str(result)


def _boxed(image_bytes: bytes, lang: str) -> list:
    """[{text, box}, ...]. Mirrors the bot's _ocr_image_with_engine_boxed."""
    result = _run(image_bytes, lang)
    if not result:
        return []
    if hasattr(result, "txts") and hasattr(result, "boxes") and result.txts:
        return [{"text": str(t), "box": _box_to_list(b)}
                for t, b in zip(result.txts, result.boxes)]
    if hasattr(result, "__iter__"):
        out = []
        for item in result:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                out.append({"text": str(item[1]), "box": _box_to_list(item[0])})
        return out
    return []


app = FastAPI(title="OCR service")


def _upload_rejection(headers: Headers) -> "JSONResponse | None":
    """The error for a bad key or declared size, or None if the upload may be read."""
    if not _key_matches(headers.get("x-api-key")):
        return JSONResponse({"detail": "invalid or missing API key"}, status_code=401)
    declared = headers.get("content-length")
    if declared is None:
        return None
    try:
        oversize = int(declared) > MAX_UPLOAD_BYTES
    except ValueError:
        return JSONResponse({"detail": "invalid content-length"}, status_code=400)
    return JSONResponse({"detail": "image too large"}, status_code=413) if oversize else None


def _limited_receive(receive):
    """Count body bytes as they arrive, since a chunked upload declares no size."""
    received = 0

    async def limited():
        nonlocal received
        message = await receive()
        received += len(message.get("body", b""))
        if received > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="image too large")
        return message

    return limited


class _UploadGuard:
    """Checks key and size first, because FastAPI reads the upload before an endpoint runs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in _COUNTED_PATHS:
            await self.app(scope, receive, send)
            return
        rejection = _upload_rejection(Headers(scope=scope))
        if rejection is not None:
            await rejection(scope, receive, send)
            return
        await self.app(scope, _limited_receive(receive), send)


# Added before _count_usage so rejected uploads are still counted.
app.add_middleware(_UploadGuard)


@app.middleware("http")
async def _count_usage(request, call_next):
    """Record each counted request's endpoint/status/lang after it resolves."""
    response = await call_next(request)
    path = request.url.path
    if path in _COUNTED_PATHS:
        await run_in_threadpool(_record_usage, path, response.status_code,
                                getattr(request.state, "ocr_lang", ""))
    return response


def _key_matches(api_key: "str | None") -> bool:
    # Constant-time compare so the key can't be recovered by timing.
    return hmac.compare_digest((api_key or "").encode(), OCR_TOKEN.encode())


def _check_auth(api_key: "str | None") -> None:
    if not _key_matches(api_key):
        raise HTTPException(status_code=401, detail="invalid or missing API key")


async def _prepare(request: Request, image: UploadFile, lang: str,
                   api_key: "str | None") -> bytes:
    """Auth, note the (bounded) lang for /metrics, and read the upload."""
    _check_auth(api_key)
    request.state.ocr_lang = lang if lang in ALLOWED_LANGS else "other"
    return await image.read()


async def _ocr_guarded(fn, data: bytes, lang: str):
    """Run fn under the concurrency cap; 429 when full, 400 on bad-image input."""
    global _in_flight
    if _in_flight >= OCR_MAX_QUEUE:
        raise HTTPException(status_code=429, detail="OCR queue full, retry shortly")
    _in_flight += 1
    try:
        async with _ocr_sem:
            return await run_in_threadpool(fn, data, lang)
    except Image.DecompressionBombError:
        raise HTTPException(status_code=400, detail="image too large")
    except Image.UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="undecodable image")
    except UnsupportedImageError as exc:
        raise HTTPException(status_code=400, detail=f"unsupported image format: {exc}")
    except OSError:
        # Truncated / corrupt-body images raise here mid-decode; treat as bad input.
        raise HTTPException(status_code=400, detail="corrupt image")
    finally:
        _in_flight -= 1


@app.get("/health")
def health():
    return {"ok": True, "langs_loaded": sorted(_engines.keys()),
            "concurrency": OCR_CONCURRENCY, "max_queue": OCR_MAX_QUEUE,
            "in_flight": _in_flight}


@app.get("/metrics")
def metrics():
    """Aggregate usage counters (totals, today, per day/status/endpoint/lang)."""
    rows = _read_usage()
    if rows is None:
        return {"enabled": False}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    total = today_total = 0
    by_day: "dict[str, int]" = {}
    by_status: "dict[str, int]" = {}
    by_endpoint: "dict[str, int]" = {}
    by_lang: "dict[str, int]" = {}
    for day, endpoint, status, lang, count in rows:
        total += count
        if day == today:
            today_total += count
        by_day[day] = by_day.get(day, 0) + count
        by_status[str(status)] = by_status.get(str(status), 0) + count
        by_endpoint[endpoint] = by_endpoint.get(endpoint, 0) + count
        if lang:
            by_lang[lang] = by_lang.get(lang, 0) + count
    return {"enabled": True, "total": total, "today": today_total,
            "by_day": dict(sorted(by_day.items())[-30:]), "by_status": by_status,
            "by_endpoint": by_endpoint, "by_lang": by_lang}


@app.post("/ocr")
async def ocr(request: Request, image: UploadFile = File(...),
              lang: str = Form(DEFAULT_LANG),
              x_api_key: str = Header(None, alias="X-API-Key")):
    data = await _prepare(request, image, lang, x_api_key)
    return {"text": await _ocr_guarded(_text, data, lang)}


@app.post("/ocr/boxes")
async def ocr_boxes(request: Request, image: UploadFile = File(...),
                    lang: str = Form(DEFAULT_LANG),
                    x_api_key: str = Header(None, alias="X-API-Key")):
    data = await _prepare(request, image, lang, x_api_key)
    return {"results": await _ocr_guarded(_boxed, data, lang)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
