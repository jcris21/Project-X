# =========================
# Builder Stage
# =========================
FROM python:3.10-slim AS builder

# Install build tools
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Upgrade pip tools
RUN pip install --upgrade pip setuptools wheel

# Copy requirements
COPY ms_ai/requirements.txt .

# Build wheels (torch already satisfied -> no CUDA pulled)
RUN pip wheel --wheel-dir=/wheels -r requirements.txt


# =========================
# Production Stage
# =========================
FROM python:3.10-slim AS production

# Environment settings
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRANSFORMERS_NO_TF=1

WORKDIR /app

# Copy built wheels
COPY --from=builder /wheels /wheels
COPY ms_ai/requirements.txt .

# Install dependencies from wheels
RUN pip install --upgrade pip && \
    pip install --no-index --find-links=/wheels -r requirements.txt --no-cache-dir

# Copy source code
COPY ms_ai/ /app/ms_ai/

# Expose port
EXPOSE 8000

# Production command
CMD ["uvicorn", "ms_ai.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]


# =========================
# Development Stage
# =========================
FROM production AS development

# Install dev dependencies
COPY ms_ai/requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt

EXPOSE 8000

# Dev command with reload
CMD ["uvicorn", "ms_ai.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--proxy-headers", "--forwarded-allow-ips", "*"]
