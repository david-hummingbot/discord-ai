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
