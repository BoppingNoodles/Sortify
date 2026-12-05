# ==========================================
# Stage 1: Build dependencies
# ==========================================
FROM python:3.11-slim AS builder

WORKDIR /app

# gcc covers any dependency that has to compile from source; it stays in the
# builder stage only. (No PostgreSQL client is used, so no libpq-dev.)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Default to the slim ONNX-only runtime (no torch/torchvision/timm) to keep
# image size and 512 MB Render container RSS low. Pass --build-arg RUNTIME_BACKEND=torch
# to build the PyTorch fallback image instead.
ARG RUNTIME_BACKEND=onnx
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu

COPY backend/requirements.txt requirements.txt
COPY backend/requirements-onnx.txt requirements-onnx.txt

RUN if [ "$RUNTIME_BACKEND" = "torch" ]; then \
        pip install --no-cache-dir --user --index-url ${TORCH_INDEX_URL} torch torchvision \
        && pip install --no-cache-dir --user -r requirements.txt; \
    else \
        pip install --no-cache-dir --user -r requirements-onnx.txt; \
    fi

# ==========================================
# Stage 2: Production runtime image
# ==========================================
FROM python:3.11-slim AS runner

WORKDIR /app

ARG RUNTIME_BACKEND=onnx

COPY --from=builder /root/.local /root/.local

ENV PATH=/root/.local/bin:$PATH
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV INFERENCE_BACKEND=${RUNTIME_BACKEND}
ENV SORTIFY_DEFER_MODEL_LOAD=1

COPY backend /app/backend

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn backend.app.main:app --host 0.0.0.0 --port ${PORT}"]
