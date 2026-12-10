FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv \
    && useradd -m -u 1000 bot

WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --extra kb --no-install-project
COPY . .
RUN uv sync --no-dev --extra kb && chown -R bot:bot /app
USER bot

# fastembed downloads the embedding model (~130 MB) once; keep it on the data volume
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 FASTEMBED_CACHE_PATH=/app/data/models
# Build packs on start (clones the public source repos), then run the bot.
CMD ["bash", "-c", "scripts/nightly.sh && exec discord-ai"]
