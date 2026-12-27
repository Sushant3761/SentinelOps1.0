FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY sentinelops/requirements.txt sentinelops/requirements.txt
RUN pip install --no-cache-dir pip==25.3 && \
    pip install --no-cache-dir -r sentinelops/requirements.txt

COPY pyproject.toml README.md LICENSE NOTICE ./
COPY sentinelops ./sentinelops
RUN pip install --no-deps .


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app"

RUN groupadd --gid 10001 --system sentinelops && \
    useradd --uid 10001 --gid sentinelops --system --create-home --home-dir /home/sentinelops --shell /usr/sbin/nologin sentinelops

WORKDIR /app

COPY --from=builder --chown=sentinelops:sentinelops /opt/venv /opt/venv
COPY --chown=sentinelops:sentinelops sentinelops /app/sentinelops
COPY --chown=sentinelops:sentinelops LICENSE NOTICE /app/

USER sentinelops

EXPOSE 8000

CMD ["sh", "-c", "exec python -m uvicorn sentinelops.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
