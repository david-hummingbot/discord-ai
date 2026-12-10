.PHONY: install packs packs-local kb kb-cards test eval run up down logs

install:
	uv sync --extra kb

kb:               ## refresh both docs repos and rebuild data/kb.sqlite (reuses embeddings)
	uv run python -m discord_ai.kb sync
	uv run python -m discord_ai.kb build

kb-cards:         ## make kb-cards EXPORT=<dir of DiscordChatExporter JSON>, then make kb
	uv run python -m discord_ai.kb discord --export $(EXPORT)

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
