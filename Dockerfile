# Build Python dependencies as wheels, then install them in a clean runtime image.
FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY requirements.txt .
RUN python -m pip wheel --wheel-dir /wheels -r requirements.txt

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WEBUI_HOST=0.0.0.0 \
    WEBUI_PORT=8000 \
    AGENT_DICTIONARY_DIR=/app/dictionary \
    AGENT_DATA_DIR=/app/data
WORKDIR /app

COPY --from=builder /wheels /wheels
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \
    && rm -rf /wheels

COPY agent ./agent
COPY dictionary ./dictionary
COPY fronthand ./fronthand

RUN mkdir -p /app/data
EXPOSE 8000
CMD ["python", "-m", "fronthand.server"]
