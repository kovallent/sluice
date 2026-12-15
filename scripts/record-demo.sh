#!/usr/bin/env bash
# Record the README and website terminal demo.
#
#   scripts/record-demo.sh [outdir]
#
# Needs stoplog installed (pip install -e .), jq, asciinema 2.x and agg
# (https://github.com/asciinema/agg). Writes demo.cast and demo.gif to
# outdir (default docs/assets). AGG_FONT_DIR can point at IBM Plex Mono TTFs.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
out="${1:-$here/../docs/assets}"
mkdir -p "$out"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

cp "$here/demo/policies.yaml" "$work/"
python -c "import sys; from stoplog.demo import create_demo_db; create_demo_db(sys.argv[1])" "$work/demo.duckdb"

asciinema rec --overwrite --quiet --cols 112 --rows 30 \
  --title "Stoplog: an agent query allowed, two blocked, and the audit log" \
  --command "bash '$here/demo/session.sh' '$work'" "$out/demo.cast"

# Brand palette (docs/BRAND.md): warm black ground, lime accent in the cyan slot.
theme="0d0c0a,eeebe3,2e2c26,f2676b,5cc995,f0b44a,8eaaff,a996f7,c6f135,aaa598,8c877b,f2676b,5cc995,f0b44a,8eaaff,a996f7,d8f76e,eeebe3"
font_args=(--font-family "IBM Plex Mono,JetBrains Mono,DejaVu Sans Mono")
if [[ -n "${AGG_FONT_DIR:-}" ]]; then font_args+=(--font-dir "$AGG_FONT_DIR"); fi
agg --quiet --theme "$theme" "${font_args[@]}" --font-size 16 --line-height 1.4 \
  --idle-time-limit 3 --last-frame-duration 4 "$out/demo.cast" "$out/demo.gif"
echo "wrote $out/demo.cast and $out/demo.gif"
