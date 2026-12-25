# Multi-stage Docker build: keeps the final production image tiny and secure.
FROM python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
# Install dependencies into an isolated virtual environment
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim AS runtime

# Security best practice: never run production containers as root
RUN groupadd --system appgroup && useradd --system --gid appgroup appuser

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY app ./app

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER appuser
EXPOSE 8000

# In production behind a load balancer, scale horizontally with multiple replicas
# (or workers once rate limiting is moved to Redis).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]