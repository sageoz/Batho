#!/usr/bin/env bash
# batho-refine — community refinement — apply decisions.json (the only writer).
# Usage: apply_decisions.sh <decisions.json> [--dry-run] [--source <harness>] [--model <tag>]
# Env: BATHO_BIN (default: batho on PATH), BATHO_ROOT (default: .)
set -euo pipefail
BATHO_BIN="${BATHO_BIN:-batho}"
ROOT="${BATHO_ROOT:-.}"
DECISIONS="${1:?usage: apply_decisions.sh <decisions.json> [--dry-run] [--source <harness>] [--model <tag>]}"
shift || true
exec "$BATHO_BIN" communities apply --root "$ROOT" "$@" "$DECISIONS"
