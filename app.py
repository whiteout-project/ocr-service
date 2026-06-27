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
import os

import numpy as np
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from PIL import Image
from rapidocr import RapidOCR, LangRec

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


@app.middleware("http")
async def _limit_body(request, call_next):
    """Reject oversized uploads up front, before the body is parsed/spooled."""
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            oversize = int(cl) > MAX_UPLOAD_BYTES
        except ValueError:
            return JSONResponse({"detail": "invalid content-length"}, status_code=400)
        if oversize:
            return JSONResponse({"detail": "image too large"}, status_code=413)
    return await call_next(request)


def _check_auth(api_key: "str | None") -> None:
    # Constant-time compare so the key can't be recovered by timing.
    if not hmac.compare_digest(api_key or "", OCR_TOKEN):
        raise HTTPException(status_code=401, detail="invalid or missing API key")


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
    finally:
        _in_flight -= 1


@app.get("/health")
def health():
    return {"ok": True, "langs_loaded": sorted(_engines.keys()),
            "concurrency": OCR_CONCURRENCY, "max_queue": OCR_MAX_QUEUE,
            "in_flight": _in_flight}


@app.post("/ocr")
async def ocr(image: UploadFile = File(...), lang: str = Form(DEFAULT_LANG),
              x_api_key: str = Header(None, alias="X-API-Key")):
    _check_auth(x_api_key)
    data = await image.read()
    return {"text": await _ocr_guarded(_text, data, lang)}


@app.post("/ocr/boxes")
async def ocr_boxes(image: UploadFile = File(...), lang: str = Form(DEFAULT_LANG),
                    x_api_key: str = Header(None, alias="X-API-Key")):
    _check_auth(x_api_key)
    data = await image.read()
    return {"results": await _ocr_guarded(_boxed, data, lang)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
