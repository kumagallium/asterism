# Oxigraph の版を上げる手順（外側のストアは HTTP クライアントなしで組む）

最終更新: 2026-12-01（P0 Step 4d・契約 §11.2・[`proposal-confirmation-model.md`](proposal-confirmation-model.md) §16）

Asterism は Oxigraph を 2 つ起こす（内側＝全部の原本・外側＝公開してよい写し）。守りは 3 枚ある:
読むだけの戸口（`api/src/asterism_api/outer_door.py`）／**外側の Oxigraph が SPARQL の `SERVICE`・`LOAD` で他のサーバへ届かない**事
（HTTP クライアントの機能なしで組む）／起動のたびの確かめ（`ingest/src/asterism/outer_netcheck.py`）。
Oxigraph の版を上げると、この 3 枚の前提が変わりうる。**下の手順を飛ばさない。**

## 版が書いてある所（全部そろえる）

| 所 | 何 |
|---|---|
| `desktop/scripts/build-outer-oxigraph.sh` | `OXI_CRATE_VERSION`（外側用を組む版・`--locked`・`--no-default-features --features geosparql,rdf-12`） |
| `desktop/scripts/bundle-backend.sh` | `OXI_VERSION`（内側用＝公式の配布物の版・`vX.Y.Z`） |
| `infra/oxigraph-outer/Dockerfile` | `ARG OXIGRAPH_CLI_VERSION`（外側の image）・基の image の digest |
| `compose.yaml`・`compose.prod.yaml` | 内側の `ghcr.io/oxigraph/oxigraph:<版>`・外側の `asterism-oxigraph-outer:<版>` |
| `desktop/third-party/oxigraph/` | ライセンス（MIT／Apache-2.0）と依存の一覧（版を上げたら**作り直す**） |

`api/tests/test_outer_netcheck_packaging.py` が、これらが同じ版（と同じ組み方）である事を固定している（上げるときは、この検査の定数も一緒に直す）。

## 手順

1. 版を上げる前に、上流の変更を読む: `SERVICE`・`LOAD`・`http-client` の feature・`serve` の引数・SPARQL の字句の変更。
2. 版をそろえて直す（上の表）。外側の image の基の image の digest は、registry で確かめた値に更新する。
3. **外側用を組んで、確かめる**: `bash desktop/scripts/build-outer-oxigraph.sh <出力先>`（cargo と clang が要る・約 3 分）。
   スクリプトは組んだ物を実際に起こして、`LOAD`＝「HTTP client is not available」・`SERVICE`＝「is not supported」を確かめてから置く。
   返事の言い回しが変わっていたら、ここで落ちる。**その場合は言い回しに合わせて `outer_netcheck.py` の判定と、
   `api/tests/test_outer_netcheck.py` の固定の返事（実物）を直す**（直すのは、実際の返事を取って確かめたあと）。
4. **戸口の突き合わせの検査**（rdflib と Oxigraph が同じ文を同じ意味に読むか）を通す:
   `test_outer_door_checker.py`・`test_outer_door_canon_oxigraph.py`・`test_outer_door.py`・`test_outer_no_leak.py`・
   `test_outer_equivalence.py`。字句の切り方が変わると、守りが破れる（§14.1・契約 §10）。
5. **起動時の確かめの検査**を、2 種類の Oxigraph（公式の物・HTTP クライアントなしの物）で通す:
   ```
   export ASTERISM_OXIGRAPH_BIN=<公式の oxigraph>
   export ASTERISM_OXIGRAPH_OUTER_BIN=<手順 3 で組んだ物>
   cd api && uv run pytest tests/test_outer_netcheck.py tests/test_outer_netcheck_packaging.py tests/test_outer_launch.py
   ```
   `ASTERISM_OXIGRAPH_OUTER_BIN` が無いと、HTTP クライアントなしの物が要る検査は飛ばされる（CI の
   `api` ジョブには入れていない・下の「CI」）。**上げるときは必ず自分で組んで通す。**
6. 依存の一覧を作り直す（`desktop/third-party/oxigraph/THIRD-PARTY.md` の先頭にコマンドがある）。
7. サーバの形: `docker compose -f compose.prod.yaml build oxigraph-outer` が通り、手順は [`proposal-confirmation-model.md`](proposal-confirmation-model.md) §16 の「サーバの形の確かめ」。
8. デスクトップ: CI の `Desktop Build` のスモーク（束ねた外側用の物で `/health` の `outer_store` が `ok` になる）が緑。

## CI

- `Desktop Build`・`Desktop Release` は `bundle-backend.sh` を通して外側用を毎回組む（約 3 分・キャッシュ無し）。
  スモークが「束ねた形（`require`）で外側の口が開く」ところまで確かめる。
- 標準の `api` ジョブ（`ci.yml`）には、HTTP クライアントなしの物を組むジョブを**足していない**。理由: ビルド約 3 分に加え、
  キャッシュ（`actions/cache` 等の新しい Action）を足さない方針で毎回組む事になり、api ジョブ（実測 31〜45 分）の外に
  もう 1 本の長いジョブが要る。確かめの見分けそのもの（返事 → 3 つの結果）は固定の返事で `api` ジョブでも必ず走り、
  束ねた物の実機の確かめは `Desktop Build` のスモークが担う。

## ライセンス・署名（確かめた物・確かめていない物）

- ライセンス: 外側用の Oxigraph（自前で組んだ物）の MIT／Apache-2.0 の本文と、依存の一覧を `Contents/Resources/backend/licenses/oxigraph/` に同梱する。
  RocksDB（`oxrocksdb-sys` が同梱する C/C++）は Apache-2.0 OR GPL-2.0-only の二重ライセンスで、Apache-2.0 を選ぶ。
- 署名・公証: `sign-notarize-macos.sh` は `Contents/Resources` の下の実行できる物を全部深く署名する（`find … -perm +111`）ので、
  `backend/oxigraph-outer` は公式の `backend/oxigraph` と同じ道に載る。手元で確かめた事: arm64 の Mach-O・依存は
  システムの `libc++`／`libiconv`／`libSystem` だけ・ad hoc で `--options runtime` を付けて署名し直して動く。
  **確かめていない事**: Developer ID での署名と公証が通る事（証明書と Apple の資格情報が要る）。確かめる手順: リリースの
  `Desktop Release` が通り、`xcrun notarytool log <id>` に `oxigraph-outer` が出て `status: Accepted`、
  署名したアプリで `codesign --verify --deep --strict --verbose=2 Asterism.app` と `spctl -a -vv Asterism.app` が通る事。
