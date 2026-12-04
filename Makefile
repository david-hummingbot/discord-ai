.PHONY: install packs packs-local test eval run up down logs

install:
	uv sync

packs:            ## clone/pull source repos into ./sources and build packs/out
	uv run bash scripts/nightly.sh

packs-local:      ## build packs from sibling checkouts in ~/development (no network)
	mkdir -p sources
	for r in hummingbot-site condor deploy hummingbot-api; do ln -sfn $(HOME)/development/$$r sources/$$r; done
	uv run python -m discord_ai.packs --sources sources --out packs/out

test:
	uv run pytest -q

eval:             ## make eval MODEL=deepseek/deepseek-chat
	uv run python evals/run.py $(if $(MODEL),--model $(MODEL),)

run:
	uv run discord-ai

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail 200
