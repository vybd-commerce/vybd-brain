# Container image for Railway (Vercel uses api/index.py instead).
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.8.11 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    CONTENT_DIR=/app/content \
    PATH="/app/.venv/bin:$PATH"

COPY . .
RUN uv sync --frozen --no-dev

CMD ["sh", "scripts/railway_start.sh"]
