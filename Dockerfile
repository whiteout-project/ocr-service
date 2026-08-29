FROM python:3.13-slim

# libGL + glib are needed by opencv (a rapidocr dependency); without them the
# import fails with "libGL.so.1: cannot open shared object file".
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

# Pre-download every OCR model at build so the image is self-contained: no
# runtime fetch, no dependency on the model host, identical models on every box.
RUN python -c "import numpy as np; from rapidocr import RapidOCR, LangRec; b=np.zeros((64,64,3),dtype=np.uint8); [RapidOCR(params={'Rec.lang_type': LangRec(l)})(b) for l in ['en','ch','japan','korean','chinese_cht','latin','arabic','cyrillic','devanagari']]"

# Run as a non-root user. The models now live in RapidOCR's package dir, so it
# (and /app) must be owned by the user.
RUN MODELS="$(python -c 'import rapidocr, os; print(os.path.join(os.path.dirname(rapidocr.__file__), "models"))')" \
    && mkdir -p "$MODELS" /app/db \
    && useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser "$MODELS" /app
USER appuser

# MALLOC_ARENA_MAX caps glibc per-thread arenas (set before the process starts);
# without it onnxruntime across threads grows RSS unbounded. Same fix as the bot.
ENV OCR_NUM_THREADS=0 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=131072
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health', timeout=4)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
