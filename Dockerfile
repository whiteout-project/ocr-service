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

# Run as a non-root user. RapidOCR downloads models into its own package dir on
# first use, so that dir (and /app) must be writable by the user.
RUN MODELS="$(python -c 'import rapidocr, os; print(os.path.join(os.path.dirname(rapidocr.__file__), "models"))')" \
    && mkdir -p "$MODELS" \
    && useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser "$MODELS" /app
USER appuser

ENV OCR_NUM_THREADS=0 \
    PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health', timeout=4)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
