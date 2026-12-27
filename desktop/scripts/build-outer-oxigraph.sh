#!/usr/bin/env bash
# デスクトップに束ねる Oxigraph を、ソースから組む。外側のストアにも内側のストアにも、この 1 本を使う
# （名前は外側用だった頃のまま。P0 Step 4d・契約 §11.2）。公式の配布物との違いは 2 つ:
#
# 1. HTTP クライアントの機能なし。ストアは、SPARQL の SERVICE／LOAD で他のサーバ（もう片方のストアを
#    含む）へ届いてはならない。Oxigraph 0.5.13 に、起動の引数でこれを止める設定は無い。HTTP
#    クライアントの機能（既定で入る `http-client`）を外して組むと、SERVICE は "not supported"・LOAD は
#    "HTTP client is not available" になる。
# 2. 口の合言葉を確かめる小さなパッチ入り（desktop/third-party/oxigraph/access-token.patch）。
#    環境変数 ASTERISM_OXIGRAPH_ACCESS_TOKEN を渡して起こすと、`Authorization: Bearer <合言葉>` の無い
#    要求を全部 401 で断る。ストアの口は loopback で、同じ機械のほかのプログラムからも、ブラウザで
#    開いたよそのページからも届く。Oxigraph 0.5.13 に、口を守る設定は無い。
#    環境変数が無ければ、公式の物と同じ動き。
#
# 通常の問い・更新・Graph Store・起動の引数（serve --location --bind --timeout-s）は公式の物と同じ。
# `--version` は "oxigraph 0.5.13+asterism.1"（公式の物と見分けられる）。
#
# 使い方: build-outer-oxigraph.sh <出力先のファイル>
#   要る物: cargo と C コンパイラ（clang）・patch・curl・tar・shasum。ネットワーク（crates.io）。
#   組むのは**この機械のターゲットだけ**（クロスのビルドはしない）。Windows の分岐は無い
#   （デスクトップの束ね方 bundle-backend.sh が Windows を扱っていないのと同じ）。
#   ビルドの置き場は一時フォルダ（終われば消す）。~/.cargo/bin へは入れない。
#   OXIGRAPH_CLI_CRATE=<ファイル>: oxigraph-cli の .crate の置き場。在ればそれを使い、無ければそこへ
#   取得して残す（次からは取得しない）。どちらでも SHA-256 を確かめる。
#
# 版と組み方は固定: ここを変えるときは docs/architecture/oxigraph-upgrade.md の手順
# （戸口の突き合わせの検査と、起動時の確かめの検査を必ず通す）に従う。
set -euo pipefail

OXI_CRATE_VERSION="0.5.13"
# crates.io が配る oxigraph-cli-<版>.crate の SHA-256（crates.io の索引の cksum と同じ値）。
OXI_CRATE_SHA256="9d0c8f66008bed5920e04ad53ae9e99463627d8a4f0c05acfdc4e4ab1a9f1d87"
OXI_FEATURES="geosparql,rdf-12"
# 当てるパッチ（desktop/third-party/oxigraph/access-token.patch）の SHA-256 と、パッチが `--version` に
# 足す印。パッチを変えたら、印（パッチの中の src/cli.rs と下の OXI_BUILD_TAG）を上げ、ここのハッシュを
# 必ず一緒に変える。ここが変わる＝このスクリプトのハッシュが変わる＝workflow の cache の鍵が変わる
# （古い組みを拾わない）。
OXI_PATCH_SHA256="50b4d3d957c33e91aab26658f31f52a3815d3ef225ba53dfe75c767576e75bf6"
OXI_BUILD_TAG="asterism.1"
# 組む Rust の版（固定）。上げるときは workflow（desktop-build・desktop-release・ci の outer-nohttp）の
# `toolchain:` も同じ値にする（api/tests/test_outer_netcheck_packaging.py が固定）。
OUTER_RUST_VERSION="1.94.1"

OUT="${1:?usage: build-outer-oxigraph.sh <output file>}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_FILE="$HERE/../third-party/oxigraph/access-token.patch"
VERSION_LINE="oxigraph ${OXI_CRATE_VERSION}+${OXI_BUILD_TAG}"
# 下の確かめは、呼び手の環境に合言葉が在っても、それに左右されない
unset ASTERISM_OXIGRAPH_ACCESS_TOKEN

sha256_of() { shasum -a 256 "$1" | cut -d' ' -f1; }
http_code() { curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$@" || true; }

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

# 組んだ物が、合言葉を渡して起こしたときに、合言葉の無い要求を本当に断るかを、実際に起こして確かめる
# （名前や版では信じない）。空の一時ストア・loopback の空きポート・この確かめだけの合言葉。
verify_requires_token() {
  local bin="$1" work port base pid got out status=0
  work="$(mktemp -d)"
  for _ in $(seq 1 30); do
    port=$((49152 + RANDOM % 8000))
    (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null && continue
    break
  done
  base="http://127.0.0.1:${port}"
  # 合言葉は curl の引数に書かず、見出しのファイルで渡す（引数はプロセスの一覧に出る）
  (
    umask 077
    printf 'Authorization: Bearer %s\n' "$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')" >"$work/auth"
    printf 'Authorization: Bearer %s\n' "$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')" >"$work/auth-other"
  )
  ASTERISM_OXIGRAPH_ACCESS_TOKEN="$(sed 's/^Authorization: Bearer //' "$work/auth")" \
    "$bin" serve --location "$work/store" --bind "127.0.0.1:${port}" >"$work/log" 2>&1 &
  pid=$!
  for _ in $(seq 1 50); do
    [ "$(http_code -H @"$work/auth" "$base/")" = "200" ] && break
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.2
  done
  want() {    # want <期待する状態コード> <何を確かめたか> <curl の引数…>
    local expected="$1" what="$2"
    shift 2
    got="$(http_code "$@")"
    [ "$got" = "$expected" ] || { echo "verify: ${what}: HTTP ${got} (want ${expected})" >&2; status=1; }
  }
  want 401 "GET / without the token" "$base/"
  want 401 "POST /query without the token" -X POST -H 'Content-Type: application/sparql-query' \
    --data 'ASK {}' "$base/query"
  want 401 "POST /update without the token" -X POST -H 'Content-Type: application/sparql-update' \
    --data 'INSERT DATA { <urn:asterism:check> <urn:asterism:check> "update" }' "$base/update"
  want 401 "POST /store without the token" -X POST -H 'Content-Type: text/turtle' \
    --data '<urn:asterism:check> <urn:asterism:check> "store" .' "$base/store?default"
  want 401 "POST /query with another token" -X POST -H @"$work/auth-other" \
    -H 'Content-Type: application/sparql-query' --data 'ASK {}' "$base/query"
  want 200 "POST /query with the token" -X POST -H @"$work/auth" \
    -H 'Content-Type: application/sparql-query' --data 'ASK {}' "$base/query"
  # 断られた書き込みは、ストアに入っていない
  out="$(curl -s --max-time 10 -X POST -H @"$work/auth" -H 'Content-Type: application/sparql-query' \
    -H 'Accept: application/sparql-results+json' --data 'ASK { ?s ?p ?o }' "$base/query" || true)"
  case "$out" in *false*) ;; *) echo "verify: the store is not empty after refused writes: ${out}" >&2; status=1 ;; esac
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  rm -rf "$work"
  return "$status"
}

# 置いてよい物か: 版の行（パッチの印つき）・外へつなげない・合言葉の無い要求を断る、の 3 つとも。
verify_built() {
  local bin="$1" line
  line="$("$bin" --version 2>/dev/null || true)"
  [ "$line" = "$VERSION_LINE" ] || { echo "verify: --version says '${line}' (want '${VERSION_LINE}')" >&2; return 1; }
  verify_no_http "$bin" || return 1
  verify_requires_token "$bin" || return 1
}

# パッチが、ここに固定した物と同じか（違えば、組む前に止める）。
[ -f "$PATCH_FILE" ] || { echo "patch not found: ${PATCH_FILE}" >&2; exit 1; }
PATCH_SHA="$(sha256_of "$PATCH_FILE")"
if [ "$PATCH_SHA" != "$OXI_PATCH_SHA256" ]; then
  echo "access-token.patch sha256 mismatch: expected ${OXI_PATCH_SHA256}, got ${PATCH_SHA}" >&2
  echo "(after changing the patch: bump OXI_BUILD_TAG here and in the patch, then update OXI_PATCH_SHA256)" >&2
  exit 1
fi

if [ -x "$OUT" ]; then
  if verify_built "$OUT"; then
    echo "oxigraph already built and verified: $OUT"
    exit 0
  fi
  echo "the existing binary is not the expected build — building" >&2
fi

command -v cargo >/dev/null || { echo "cargo not found (needed to build Oxigraph)" >&2; exit 1; }
command -v clang >/dev/null || command -v cc >/dev/null || { echo "a C compiler (clang) is needed" >&2; exit 1; }
command -v patch >/dev/null || { echo "patch not found (needed to apply access-token.patch)" >&2; exit 1; }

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

# 組んだ物の cache（任意）。鍵＝Oxigraph の版・Rust の版・ターゲット・features・このスクリプトのハッシュ
# （crate とパッチのハッシュは、このスクリプトに書いてある）。
# cache が無くても組める。**cache から出した物も、置く前に必ず verify_built を通す**。
CACHE_FILE=""
if [ -n "${OUTER_OXIGRAPH_CACHE_DIR:-}" ]; then
  HOST_TRIPLE="$(rustc -vV | sed -n 's/^host: //p')"
  SCRIPT_SHA="$(sha256_of "${BASH_SOURCE[0]}")"
  CACHE_KEY="$(printf '%s|%s|%s|%s|%s' "$OXI_CRATE_VERSION" "$RUSTC_V" "$HOST_TRIPLE" "$OXI_FEATURES" "$SCRIPT_SHA" | shasum -a 256 | cut -d' ' -f1)"
  CACHE_FILE="${OUTER_OXIGRAPH_CACHE_DIR}/${CACHE_KEY}/oxigraph"
  if [ -f "$CACHE_FILE" ]; then
    mkdir -p "$(dirname "$OUT")"
    cp "$CACHE_FILE" "$OUT.tmp"
    chmod +x "$OUT.tmp"
    if verify_built "$OUT.tmp"; then
      mv "$OUT.tmp" "$OUT"
      echo "oxigraph restored from cache and verified: $OUT"
      exit 0
    fi
    echo "cached binary failed verification — discarding it and building" >&2
    rm -f "$OUT.tmp" "$CACHE_FILE"
  fi
fi

BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT

# ソース: crates.io の .crate を取得し、SHA-256 を確かめ、展開して、パッチを当てる
# （`cargo install oxigraph-cli --version …` は、取得と組みが 1 つの手順で、間にパッチを挟めない）。
CRATE_NAME="oxigraph-cli-${OXI_CRATE_VERSION}"
CRATE="${OXIGRAPH_CLI_CRATE:-$BUILD/${CRATE_NAME}.crate}"
FETCHED=0
if [ ! -f "$CRATE" ]; then
  CRATE_URL="https://static.crates.io/crates/oxigraph-cli/${CRATE_NAME}.crate"
  echo "downloading ${CRATE_URL}"
  mkdir -p "$(dirname "$CRATE")"
  curl -fL --retry 3 -o "$CRATE.part" "$CRATE_URL"
  mv "$CRATE.part" "$CRATE"
  FETCHED=1
fi
CRATE_SHA="$(sha256_of "$CRATE")"
if [ "$CRATE_SHA" != "$OXI_CRATE_SHA256" ]; then
  echo "oxigraph-cli crate sha256 mismatch: expected ${OXI_CRATE_SHA256}, got ${CRATE_SHA} (${CRATE})" >&2
  # いま取得した物だけを消す（渡された手元のファイルには触らない）
  if [ "$FETCHED" = "1" ]; then rm -f "$CRATE"; fi
  exit 1
fi
mkdir "$BUILD/src"
tar -xzf "$CRATE" -C "$BUILD/src"
SRC="$BUILD/src/${CRATE_NAME}"
if [ ! -f "$SRC/Cargo.toml" ] || [ ! -f "$SRC/Cargo.lock" ]; then
  echo "unexpected layout in ${CRATE_NAME}.crate (no Cargo.toml / Cargo.lock)" >&2
  exit 1
fi
# -F0: 文脈が 1 行でもずれたら当てない（版が違うソースに、黙って当たらない）
patch -p1 -F0 -d "$SRC" <"$PATCH_FILE"

echo "building oxigraph-cli ${OXI_CRATE_VERSION}+${OXI_BUILD_TAG} (rustc ${RUSTC_V}) without the HTTP client (features: ${OXI_FEATURES})"
CARGO_TARGET_DIR="$BUILD/target" "${CARGO[@]}" install --path "$SRC" \
  --locked --no-default-features --features "$OXI_FEATURES" \
  --root "$BUILD/root"

mkdir -p "$(dirname "$OUT")"
cp "$BUILD/root/bin/oxigraph" "$OUT.tmp"
chmod +x "$OUT.tmp"
verify_built "$OUT.tmp" || {
  echo "the built binary is not usable (see the verify lines above: version, reaching other servers, access token)" >&2
  rm -f "$OUT.tmp"
  exit 1
}
if [ -n "$CACHE_FILE" ]; then
  mkdir -p "$(dirname "$CACHE_FILE")"
  cp "$OUT.tmp" "$CACHE_FILE"
fi
mv "$OUT.tmp" "$OUT"
echo "built: $OUT"
