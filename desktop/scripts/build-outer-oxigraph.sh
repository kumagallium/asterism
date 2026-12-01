#!/usr/bin/env bash
# 外側のストア用の Oxigraph を、HTTP クライアントの機能なしで組む（P0 Step 4d・契約 §11.2）。
#
# なぜ: 外側の Oxigraph は、SPARQL の SERVICE／LOAD で他のサーバ（内側のストアを含む）へ届いては
# ならない。Oxigraph 0.5.13 に、起動の引数でこれを止める設定は無い。HTTP クライアントの機能
# （既定で入る `http-client`）を外して組むと、SERVICE は "not supported"・LOAD は
# "HTTP client is not available" になる。通常の問い・更新・Graph Store・起動の引数
# （serve --location --bind --timeout-s）は公式の物と同じ。
#
# 使い方: build-outer-oxigraph.sh <出力先のファイル>
#   要る物: cargo と C コンパイラ（clang）。ネットワーク（crates.io）。
#   組むのは**この機械のターゲットだけ**（クロスのビルドはしない）。Windows の分岐は無い
#   （デスクトップの束ね方 bundle-backend.sh が Windows を扱っていないのと同じ）。
#   ビルドの置き場は一時フォルダ（終われば消す）。~/.cargo/bin へは入れない。
#
# 版と組み方は固定: ここを変えるときは docs/architecture/oxigraph-upgrade.md の手順
# （戸口の突き合わせの検査と、起動時の確かめの検査を必ず通す）に従う。
set -euo pipefail

OXI_CRATE_VERSION="0.5.13"
OXI_FEATURES="geosparql,rdf-12"
# 組む Rust の版（固定）。上げるときは workflow（desktop-build・desktop-release・ci の outer-nohttp）の
# `toolchain:` も同じ値にする（api/tests/test_outer_netcheck_packaging.py が固定）。
OUTER_RUST_VERSION="1.94.1"

OUT="${1:?usage: build-outer-oxigraph.sh <output file>}"

# 組んだ物が本当に外へつなげないかを、実際に起こして確かめる（名前や版では信じない）。
verify_no_http() {
  local bin="$1" work port dead out_load out_service pid status=0
  work="$(mktemp -d)"
  # いま誰も使っていないポートを選ぶ（ほかの物と取り合わない）
  for _ in $(seq 1 30); do
    port=$((49152 + RANDOM % 8000))
    dead=$((port + 1))    # 宛先は、いま閉じている loopback のポート（外へは出ない）
    (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null && continue
    (exec 3<>"/dev/tcp/127.0.0.1/${dead}") 2>/dev/null && continue
    break
  done
  "$bin" serve --location "$work/store" --bind "127.0.0.1:${port}" >"$work/log" 2>&1 &
  pid=$!
  for _ in $(seq 1 50); do
    curl -fs -o /dev/null "http://127.0.0.1:${port}/" 2>/dev/null && break
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.2
  done
  out_load="$(curl -s -X POST -H 'Content-Type: application/sparql-update' \
    --data "LOAD <http://127.0.0.1:${dead}/asterism-net-check>" "http://127.0.0.1:${port}/update" || true)"
  out_service="$(curl -s -X POST -H 'Content-Type: application/sparql-query' \
    --data "ASK { SERVICE <http://127.0.0.1:${dead}/sparql> { ?s ?p ?o } }" "http://127.0.0.1:${port}/query" || true)"
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  rm -rf "$work"
  case "$out_load" in *"HTTP client is not available"*) ;; *) echo "verify: LOAD reply was: ${out_load}" >&2; status=1 ;; esac
  case "$out_service" in *"is not supported"*) ;; *) echo "verify: SERVICE reply was: ${out_service}" >&2; status=1 ;; esac
  return "$status"
}

if [ -x "$OUT" ] && "$OUT" --version 2>/dev/null | grep -q "oxigraph ${OXI_CRATE_VERSION}" && verify_no_http "$OUT"; then
  echo "outer oxigraph already built and verified: $OUT"
  exit 0
fi

command -v cargo >/dev/null || { echo "cargo not found (needed to build the outer-store Oxigraph)" >&2; exit 1; }
command -v clang >/dev/null || command -v cc >/dev/null || { echo "a C compiler (clang) is needed" >&2; exit 1; }

# Rust の版を固定する。違えば、rustup が在れば固定の版で組む（`cargo +<版>`）。無ければ失敗にする
# （リリースの日にだけ別の版で組めなくなる、を減らす）。開発で別の版を許すときだけ
# OUTER_RUST_ALLOW_ANY=1。
CARGO=(cargo)
RUSTC_V="$(rustc --version | awk '{print $2}')"
if [ "$RUSTC_V" != "$OUTER_RUST_VERSION" ] && [ "${OUTER_RUST_ALLOW_ANY:-}" != "1" ]; then
  if command -v rustup >/dev/null 2>&1 && rustup toolchain list | grep -q "^${OUTER_RUST_VERSION}"; then
    CARGO=(cargo "+${OUTER_RUST_VERSION}")
    RUSTC_V="$OUTER_RUST_VERSION"
  else
    echo "rustc ${RUSTC_V} is not the pinned ${OUTER_RUST_VERSION} (install it, or set OUTER_RUST_ALLOW_ANY=1)" >&2
    exit 1
  fi
fi

# 組んだ物の cache（任意）。鍵＝Oxigraph の版・Rust の版・ターゲット・features・このスクリプトのハッシュ。
# cache が無くても組める。**cache から出した物も、置く前に必ず verify_no_http を通す**。
CACHE_FILE=""
if [ -n "${OUTER_OXIGRAPH_CACHE_DIR:-}" ]; then
  HOST_TRIPLE="$(rustc -vV | sed -n 's/^host: //p')"
  SCRIPT_SHA="$(shasum -a 256 "${BASH_SOURCE[0]}" | cut -d' ' -f1)"
  CACHE_KEY="$(printf '%s|%s|%s|%s|%s' "$OXI_CRATE_VERSION" "$RUSTC_V" "$HOST_TRIPLE" "$OXI_FEATURES" "$SCRIPT_SHA" | shasum -a 256 | cut -d' ' -f1)"
  CACHE_FILE="${OUTER_OXIGRAPH_CACHE_DIR}/${CACHE_KEY}/oxigraph"
  if [ -f "$CACHE_FILE" ]; then
    mkdir -p "$(dirname "$OUT")"
    cp "$CACHE_FILE" "$OUT.tmp"
    chmod +x "$OUT.tmp"
    if "$OUT.tmp" --version 2>/dev/null | grep -q "oxigraph ${OXI_CRATE_VERSION}" && verify_no_http "$OUT.tmp"; then
      mv "$OUT.tmp" "$OUT"
      echo "outer oxigraph restored from cache and verified: $OUT"
      exit 0
    fi
    echo "cached binary failed verification — discarding it and building" >&2
    rm -f "$OUT.tmp" "$CACHE_FILE"
  fi
fi

BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
echo "building oxigraph-cli ${OXI_CRATE_VERSION} (rustc ${RUSTC_V}) without the HTTP client (features: ${OXI_FEATURES})"
CARGO_TARGET_DIR="$BUILD/target" "${CARGO[@]}" install oxigraph-cli \
  --version "$OXI_CRATE_VERSION" --locked --no-default-features --features "$OXI_FEATURES" \
  --root "$BUILD/root"

mkdir -p "$(dirname "$OUT")"
cp "$BUILD/root/bin/oxigraph" "$OUT.tmp"
chmod +x "$OUT.tmp"
"$OUT.tmp" --version | grep -q "oxigraph ${OXI_CRATE_VERSION}" \
  || { echo "built binary is not oxigraph ${OXI_CRATE_VERSION}" >&2; rm -f "$OUT.tmp"; exit 1; }
verify_no_http "$OUT.tmp" || { echo "the built binary can still reach other servers" >&2; rm -f "$OUT.tmp"; exit 1; }
if [ -n "$CACHE_FILE" ]; then
  mkdir -p "$(dirname "$CACHE_FILE")"
  cp "$OUT.tmp" "$CACHE_FILE"
fi
mv "$OUT.tmp" "$OUT"
echo "built: $OUT"
