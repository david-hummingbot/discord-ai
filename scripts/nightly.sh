#!/usr/bin/env bash
# Pull the source repos and rebuild packs. Run at container start and nightly (the bot calls this at 03:00 UTC).
set -euo pipefail
cd "$(dirname "$0")/.."

SOURCES_DIR="${SOURCES_DIR:-$PWD/sources}"
mkdir -p "$SOURCES_DIR"

python3 - "$SOURCES_DIR" <<'PY' | while read -r name git; do
import sys, yaml
for name, spec in yaml.safe_load(open("packs/sources.yaml"))["repos"].items():
    print(name, spec["git"])
PY
  dest="$SOURCES_DIR/$name"
  if [ -L "$dest" ]; then
    echo "skip $name (symlinked local checkout)" >&2
  elif [ -d "$dest/.git" ]; then
    git -C "$dest" fetch -q --depth 1 origin && git -C "$dest" reset -q --hard FETCH_HEAD
  else
    git clone -q --depth 1 "$git" "$dest"
  fi
done

# Build into a temp dir and swap, so a failed build never leaves the bot with half a pack.
tmp="$(mktemp -d packs/out.tmp.XXXX)"
trap 'rm -rf "$tmp"' EXIT
python3 -m discord_ai.packs --sources "$SOURCES_DIR" --out "$tmp"
rm -rf packs/out.old
[ -d packs/out ] && mv packs/out packs/out.old
mv "$tmp" packs/out
rm -rf packs/out.old

# Knowledge index: refresh both docs repos and rebuild data/kb.sqlite. Discord cards (data/kb/cards.jsonl) are kept
# from the last `python -m discord_ai.kb discord` run; unchanged chunks reuse their embeddings, so this is quick.
# Never fatal: the bot keeps the previous index if it fails.
if [ "${KB_REBUILD:-1}" = "1" ] && python3 -c "import fastembed, sqlite_vec" 2>/dev/null; then
  python3 -m discord_ai.kb sync && python3 -m discord_ai.kb build || echo "knowledge index rebuild failed; keeping the old one" >&2
fi
