#!/usr/bin/env bash
# Run a local substrate-enabled api against an existing Oxigraph, so you can
# exercise the Phase 5 human-gated ingest + promote (#15) in the browser.
#
#   scripts/run_local_substrate_stack.sh        # starts the api on :8085
#   # then, in another terminal:
#   VITE_API_PROXY=http://127.0.0.1:8085 npm --prefix ui run dev
#   # open the printed Vite URL:
#   #   ワークベンチ → propose (needs your API key) → 確定・保存
#   #     → 「Oxigraph へ投入（人間ゲート）」 (#15 S3)
#   #   Gallery → ドラフト → 「canonical へ昇格」 (#15 S4)
#
# Env overrides:
#   API_PORT            (default 8085)        port for the local api
#   OXIGRAPH_URL        (default http://localhost:7878; compose.yaml does not publish the
#                       inner store on the host by default — add the override file:
#                       docker compose -f compose.yaml -f compose.inner-port.yaml up -d oxigraph-inner)
#   STATE_DIR           (default /tmp/asterism-local)  registry / drop / logs root
#   ASTERISM_API_TOKEN  (default local-dev)   the api key (every read and write route
#                       needs it; the api refuses to start without one). The vite dev
#                       proxy adds the same default, so the UI needs no paste. If you
#                       change it, give the same value to `npm run dev` (ASTERISM_API_TOKEN).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
API_PORT="${API_PORT:-8085}"
OXIGRAPH_URL="${OXIGRAPH_URL:-http://localhost:7878}"
STATE_DIR="${STATE_DIR:-/tmp/asterism-local}"
# Local default so the browser walkthrough can actually publish (promote /
# rename / ingest are token-gated fail-closed; without one every write 503s and
# the kantan wizard dead-ends at S5). The api binds 127.0.0.1 only, so a
# well-known local token exposes nothing. ${VAR-default} (not :-) keeps an
# explicitly exported empty value as "no token".
ASTERISM_API_TOKEN="${ASTERISM_API_TOKEN:-local-dev}"
VENV_PY="$REPO/api/.venv/bin/python"

if [[ ! -x "$VENV_PY" ]]; then
  echo "error: $VENV_PY not found. Create api/.venv first (see docs)." >&2
  exit 1
fi

echo "==> ensuring morph-kgc (substrate extra) is installed in api/.venv"
if ! "$VENV_PY" -c "import morph_kgc" 2>/dev/null; then
  uv pip install --python "$VENV_PY" morph-kgc
fi

echo "==> checking Oxigraph at $OXIGRAPH_URL"
if ! curl -fsS --max-time 5 -X POST "$OXIGRAPH_URL/query" \
  -H 'Content-Type: application/sparql-query' --data 'ASK{?s ?p ?o}' >/dev/null; then
  echo "error: Oxigraph not reachable at $OXIGRAPH_URL." >&2
  echo "  start it with: docker compose -f compose.yaml -f compose.inner-port.yaml up -d oxigraph-inner" >&2
  exit 1
fi

mkdir -p "$STATE_DIR"/{registry,csv,rdf,err}

# 外側のストア（任意）。渡さないと、外側の口（/outer/query・/api/sparql・/describe・/mcp）は
# 503「準備中」のまま（外側が出来るまで答えない決まり）。空の Oxigraph をもう 1 つ起こして渡す:
#   OUTER_OXIGRAPH_URL=http://localhost:7879 ./scripts/run_local_substrate_stack.sh
OUTER_OXIGRAPH_URL="${OUTER_OXIGRAPH_URL:-}"
if [[ -z "$OUTER_OXIGRAPH_URL" ]]; then
  echo "note: OUTER_OXIGRAPH_URL is not set — the outer-store doors answer 503 (準備中)." >&2
fi
echo "==> starting substrate-enabled api on :$API_PORT  (Oxigraph: $OXIGRAPH_URL)"
echo "    registry: $STATE_DIR/registry"
if [[ -n "$ASTERISM_API_TOKEN" ]]; then
  echo "    api key: $ASTERISM_API_TOKEN   (the vite dev proxy adds it; no paste in the UI)"
fi
echo
echo "    Next, in another terminal, start the UI pointed at this api:"
echo "      VITE_API_PROXY=http://127.0.0.1:$API_PORT npm --prefix ui run dev"
echo
cd "$REPO"
exec env \
  CSV2RDF_OXIGRAPH_URL="$OXIGRAPH_URL" \
  ASTERISM_OUTER_STORE_URL="$OUTER_OXIGRAPH_URL" \
  ASTERISM_OUTER_NET_POLICY="${ASTERISM_OUTER_NET_POLICY:-warn}" \
  CSV2RDF_REGISTRY_ROOT="$STATE_DIR/registry" \
  CSV2RDF_DROP_ROOT="$STATE_DIR/csv" \
  CSV2RDF_RDF_ROOT="$STATE_DIR/rdf" \
  CSV2RDF_ERROR_ROOT="$STATE_DIR/err" \
  CSV2RDF_JOBS_LOG="$STATE_DIR/jobs.jsonl" \
  ASTERISM_API_TOKEN="$ASTERISM_API_TOKEN" \
  ASTERISM_ALLOW_DEV_KEY=1 \
  "$VENV_PY" -m uvicorn asterism_api.main:build_app --factory \
    --host 127.0.0.1 --port "$API_PORT"
