# Oxigraph の版を上げる手順（外側のストアは HTTP クライアントなしで組む）

最終更新: 2026-12-27（P0 Step 4d・契約 §11.2・[`proposal-confirmation-model.md`](proposal-confirmation-model.md) §16）

Asterism は Oxigraph を 2 つ起こす（内側＝全部の原本・外側＝公開してよい写し）。守りは 3 枚ある:
読むだけの戸口（`api/src/asterism_api/outer_door.py`）／**外側の Oxigraph が SPARQL の `SERVICE`・`LOAD` で他のサーバへ届かない**事
（HTTP クライアントの機能なしで組む）／起動のたびの確かめ（`ingest/src/asterism/outer_netcheck.py`）。
Oxigraph の版を上げると、この 3 枚の前提が変わりうる。**下の手順を飛ばさない。**

これとは別の話として、デスクトップの束は、内側・外側の口に起動ごとの合言葉を掛ける（[`local-first-distribution.md`](local-first-distribution.md) §3 の追補 2026-12-27）。
Oxigraph 0.5.13 には口の認証が無いので、束の Oxigraph はパッチ（`desktop/third-party/oxigraph/access-token.patch`）を当てて組み、内側も外側も同じ 1 本を使う。
版を上げるときは、このパッチが当たる事も確かめる。サーバの形（compose）の Oxigraph にパッチは当てない。

## 版が書いてある所（全部そろえる）

| 所 | 何 |
|---|---|
| `desktop/scripts/build-outer-oxigraph.sh` | `OXI_CRATE_VERSION`（デスクトップの束を組む版・`--locked`）・`OXI_CRATE_SHA256`（`.crate` の SHA-256）・`OXI_FEATURES`（`geosparql,rdf-12`・`--no-default-features`）・`OXI_PATCH_SHA256`（パッチの SHA-256。合わなければ組まない）・`OXI_BUILD_TAG`（`asterism.1`）・`OUTER_RUST_VERSION` |
| `desktop/scripts/bundle-backend.sh` | `OXI_VERSION`（束ねる版・`vX.Y.Z`。内側の `backend/oxigraph` は、組んだ `backend/oxigraph-outer` の写し） |
| `desktop/third-party/oxigraph/access-token.patch` | 当てる先の版（冒頭の説明）・`--version` に足す印（`src/cli.rs`・`OXI_BUILD_TAG` と同じ） |
| `infra/oxigraph-outer/Dockerfile` | `ARG OXIGRAPH_CLI_VERSION`（外側の image）・基の image の digest |
| `compose.yaml`・`compose.prod.yaml` | 内側の `ghcr.io/oxigraph/oxigraph:<版>`・外側の `asterism-oxigraph-outer:<版>` |
| `desktop/third-party/oxigraph/` | ライセンス（MIT／Apache-2.0）と依存の一覧（版を上げたら**作り直す**） |

`api/tests/test_outer_netcheck_packaging.py` が、これらが同じ版（と同じ組み方）である事を固定している（上げるときは、この検査の定数も一緒に直す）。

## 版を 0.5.9 → 0.5.13 に上げたときに確かめた事（2026-12-01・scratch・実データは使っていない）

- 外へつなげない事の確かめ: 新しい公式の物・組んだ物の返事は 0.5.9 と**同じ言い回し**（固定の値は変えていない）。features の名前（`geosparql`・`rdf-12`）も同じ。組み方は変えない。
- ストア: 0.5.9 の公式の物で作った（約 17.5 万文・名前つきグラフ 7・旗のグラフ・blank node・言語タグ `ja`／`en-GB`）ストアを、0.5.13 の公式の物と HTTP クライアントなしの物のそれぞれで開き、全部の文の dump（sha256）と 7 つの問いの答えが 0.5.9 と同じ。上げた後に 0.5.9 で開き直した（下げる向き）ら、開けて、書き足した 1 文も含めて読めた。
- 戸口の突き合わせの検査・外側の関係の検査・ingest 全件の結果は ADR §16.10。

## 手順

1. 版を上げる前に、上流の変更を読む: `SERVICE`・`LOAD`・`http-client` の feature・`serve` の引数・SPARQL の字句の変更。
2. 版をそろえて直す（上の表）。外側の image の基の image の digest は、registry で確かめた値に更新する。
   `OXI_CRATE_SHA256` は、crates.io の索引の `cksum` の値に更新する。
3. **束の Oxigraph を組んで、確かめる**: `bash desktop/scripts/build-outer-oxigraph.sh <出力先>`（cargo・clang・`patch` が要る・約 3 分）。
   スクリプトは `.crate` を取得して SHA-256 を確かめ、展開してパッチを当て（`patch -p1 -F0`。文脈がずれたら当たらずに止まる）、組む。
   そのあと組んだ物を実際に起こして、版の行・`LOAD`＝「HTTP client is not available」・`SERVICE`＝「is not supported」・合言葉の無い要求が 401 で断られる事（断られた書き込みで何も入らない事も）を確かめてから置く。
   パッチを直したら、`OXI_BUILD_TAG`（とパッチの中の `src/cli.rs` の印）の数字を上げ、`OXI_PATCH_SHA256` を更新する。
   返事の言い回しが変わっていたら、ここで落ちる。**その場合は言い回しに合わせて `outer_netcheck.py` の判定と、
   `api/tests/test_outer_netcheck.py` の固定の返事（実物）を直す**（直すのは、実際の返事を取って確かめたあと）。
4. **戸口の突き合わせの検査**（rdflib と Oxigraph が同じ文を同じ意味に読むか）を通す:
   `test_outer_door_checker.py`・`test_outer_door_canon_oxigraph.py`・`test_outer_door.py`・`test_outer_no_leak.py`・
   `test_outer_equivalence.py`。字句の切り方が変わると、守りが破れる（§14.1・契約 §10）。
5. **起動時の確かめの検査**を、2 種類の Oxigraph（公式の物・HTTP クライアントなしの物）で通す:
   ```
   export ASTERISM_OXIGRAPH_BIN=<公式の oxigraph>
   export ASTERISM_OXIGRAPH_OUTER_BIN=<手順 3 で組んだ物>
   cd api && uv run pytest tests/test_outer_netcheck.py tests/test_outer_netcheck_packaging.py tests/test_outer_launch.py tests/test_loopback_door.py tests/test_loopback_door_real.py
   ```
   `ASTERISM_OXIGRAPH_OUTER_BIN` が無いと、HTTP クライアントなしの物が要る検査は飛ばされる（CI の
   `api` ジョブには入れていない・下の「CI」）。**上げるときは必ず自分で組んで通す。**
6. 依存の一覧を作り直す（`desktop/third-party/oxigraph/THIRD-PARTY.md` の先頭にコマンドがある）。同じファイルの版・変えたファイル・版の行の説明も合わせる。
7. サーバの形: `docker compose --env-file asterism.env -f compose.prod.yaml build oxigraph-outer` が通り（`--env-file` は付け忘れない）、手順は [`proposal-confirmation-model.md`](proposal-confirmation-model.md) §16.8。
8. デスクトップ: CI の `Desktop Build` のスモーク（束ねた外側用の物で `/health` の `outer_store` が `ok` になる）が緑。

## CI

- `Desktop Build`・`Desktop Release` は `bundle-backend.sh` を通して束の Oxigraph を組む（約 3 分）。組んだ物は `actions/cache` に置き、
  鍵（OS・Oxigraph の版・Rust の版・機能・`build-outer-oxigraph.sh` のハッシュ）が完全に一致したときだけ使う。cache から出した物にも、置く前に同じ確かめを掛ける。
  パッチの SHA-256 はスクリプトに固定してあるので、パッチを変えると鍵も変わる。
  スモークが「束ねた形（`require`）で外側の口が開く」ところまで確かめる。
- `ci.yml` の `outer-nohttp` ジョブが、束の Oxigraph を組み（`build-outer-oxigraph.sh`・パッチ込み・組んだ物の確かめ込み）、公式の物と組んだ物の 2 種類で
  `test_outer_netcheck*`・`test_outer_launch`・`test_loopback_door`・`test_loopback_door_real` を走らせる（`-rs` で飛ばされた検査を出す。組んだ物があるので 0 のはず）。
  新しい Action は足していない（ランナー同梱の cargo・clang）。標準の `api` ジョブでは、組んだ物が要る検査は
  理由つきで飛ばされるが、確かめの見分け（返事 → 結果）は固定の返事で必ず走る。**ビルド時間は未実測**（初回の結果を見てここに書く）。
- `outer-nohttp` ジョブの cache には、ソース（`oxigraph-cli` の `.crate`）も一緒に置く。組みが cache から出たときも、組みの経路の検査が同じファイルを使い、検査の中では取得しない（SHA-256 はスクリプトが毎回確かめる）。
- パッチの適用とビルドは、手元の macOS arm64（`patch` 2.0 と cargo・通信なし）で通した。**Linux（GNU patch）では未確認**（2026-12-27 の時点で CI がまだ走っていない）。

## 版は 1 か所で決める

`compose.yaml`・`compose.prod.yaml` は変数 `OXIGRAPH_VERSION`（既定 `0.5.13`）で、内側の image のタグ・外側の image のタグ・
外側の組みの引数を同時に決める。デスクトップは `bundle-backend.sh` の `OXI_VERSION`・`build-outer-oxigraph.sh` の
`OXI_CRATE_VERSION`、外側の Dockerfile の `ARG OXIGRAPH_CLI_VERSION`、`ci.yml` の `OXI_VERSION`。
`test_every_oxigraph_version_is_the_same_everywhere`（`test_outer_netcheck_packaging.py`）が、これらが全部同じである事を固定する。
**今の版は 0.5.13**（2026-12-01・crates.io の `oxigraph-cli` と GitHub のリリースの両方で最新の安定版。macOS・Linux の arm64／x86_64 の配布物と、`ghcr.io/oxigraph/oxigraph:0.5.13` が在る事を確かめた）。本番は `latest` で動いていたので、最新へそろえれば版を下げない（0.5.10 の `CLEAR NAMED` の直しは、版の本体を消す道に効く）。
**歯止め**: 本番の今の内側の版が、そろえる先より**新しければ止まる**（固定は版を下げる事になる。保存の形式が下がっても開けるかは未確認）。手順は [`production-deployment.md`](production-deployment.md) の「Oxigraph の版の固定（最初に）」。


## ライセンス・署名（確かめた物・確かめていない物）

- ライセンス: 束の Oxigraph（自前で組んだ物）の MIT／Apache-2.0 の本文と、当てたパッチ、依存の一覧を `Contents/Resources/backend/licenses/oxigraph/` に同梱する。
  RocksDB（`oxrocksdb-sys` が同梱する C/C++）は Apache-2.0 OR GPL-2.0-only の二重ライセンスで、Apache-2.0 を選ぶ。
- 署名・公証: `sign-notarize-macos.sh` は `Contents/Resources` の下の実行できる物を全部深く署名する（`find … -perm +111`）ので、
  `backend/oxigraph` と `backend/oxigraph-outer`（同じ 1 本）はこの道に載る。手元で確かめた事: arm64 の Mach-O・依存は
  システムの `libc++`／`libiconv`／`libSystem` だけ・ad hoc で `--options runtime` を付けて署名し直して動く。
  **確かめていない事**: Developer ID での署名と公証が通る事（証明書と Apple の資格情報が要る）。確かめる手順: リリースの
  `Desktop Release` が通り、`xcrun notarytool log <id>` に `oxigraph-outer` が出て `status: Accepted`、
  署名したアプリで `codesign --verify --deep --strict --verbose=2 Asterism.app` と `spctl -a -vv Asterism.app` が通る事。
