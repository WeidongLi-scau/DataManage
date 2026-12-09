FROM python:3.13-slim-bookworm AS base

ARG PIP_INDEX_URL="https://pypi.org/simple"
ARG APT_MIRROR=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN if [ -n "${APT_MIRROR}" ] && [ "${APT_MIRROR}" != "deb.debian.org" ]; then \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
    poppler-utils \
    7zip \
    libarchive-tools \
    tesseract-ocr \
    tesseract-ocr-chi-sim \
    tesseract-ocr-eng \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 --create-home appuser

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --retries 5 --timeout 60 \
    --index-url "${PIP_INDEX_URL:-https://pypi.org/simple}" -r /app/requirements.txt


FROM base AS web

COPY --chown=appuser:appuser . /app
RUN mkdir -p /app/data/files /app/staticfiles \
    && chown appuser:appuser /app/data /app/data/files /app/staticfiles

USER appuser
EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--worker-class", "gthread", "--threads", "4", "--timeout", "180"]


FROM base AS worker

ARG APT_MIRROR=""

RUN if [ -n "${APT_MIRROR}" ] && [ "${APT_MIRROR}" != "deb.debian.org" ]; then \
        sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get -o Acquire::Retries=5 update && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
    libreoffice-writer \
    libreoffice-impress \
    libreoffice-calc \
    && rm -rf /var/lib/apt/lists/*

COPY --chown=appuser:appuser . /app
RUN mkdir -p /app/data/files /app/staticfiles \
    && chown appuser:appuser /app/data /app/data/files /app/staticfiles

USER appuser
CMD ["python", "manage.py", "rqworker", "search", "default"]
