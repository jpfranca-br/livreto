FROM python:3.12-slim
# OCR languages to install (tesseract codes, space-separated). Build with --build-arg OCR_LANGS="eng por deu" to change.
ARG OCR_LANGS="eng por spa"
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr catdoc \
    $(for l in $OCR_LANGS; do echo tesseract-ocr-$l; done) \
 && (apt-get install -y --no-install-recommends antiword || echo "antiword not available; .doc files use catdoc") \
 && rm -rf /var/lib/apt/lists/* \
 && tesseract --list-langs
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ingest.py readers.py ./
ENV RAG_CONFIG=/app/collections.yaml SOURCES_DIR=/sources LIBRARY_DIR=/library SECRETS_FILE=/secrets/pdf-passwords.yaml \
    PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "ingest.py"]
CMD ["build"]
