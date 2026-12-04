FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv \
    && useradd -m -u 1000 bot

WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --no-install-project
COPY . .
RUN uv sync --no-dev && chown -R bot:bot /app
USER bot

ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
# Build packs on start (clones the public source repos), then run the bot.
CMD ["bash", "-c", "scripts/nightly.sh && exec discord-ai"]
