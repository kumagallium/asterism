# 操作の目録 — 外の MCP を呼ぶ道を、行として書く（説明だけ）

状態: 実装（O0）。設計は AI for Science 側 `ui-redesign-2026-10-19/design.md` §24.5・§24.9。
手本 = [`relation-catalog.md`](relation-catalog.md)。前提 = [`source-switch-mcp-client.md`](source-switch-mcp-client.md)。

## 背景

Asterism が外の MCP サーバを呼ぶ道は 4 つで、道具の役・引数・返りの読み方はコードに固定されている。
「どのシステムのどの道具を、どの種類に対して、誰の承認で呼んでよいか」を 1 か所で読めるように、
関係の目録と同じ作りで目録にする。

**この段（O0）は説明だけ。行は実行の根拠にしない。** 呼び口（`mcp_client_routes.py`・`source_push.py`・
`knowledge_copy.py`・`knowledge_import.py`）と `/call` の許可の一覧は 1 行も変えていない。目録を
読みもしない（api の同期テストが、呼び口が目録を import していないことを見張る）。

## 行（4 つ）

| 行 | 文 | 向き | 相手（役） | 入力 → 出力 | 今の呼び手 | 承認 | 戻し方 |
|---|---|---|---|---|---|---|---|
| `source_list` | 〈取り込み元〉から〈ファイルの一覧〉を読む | 読む | `source`・`list` | `file_query` → `file_list` | 画面の口（`/call`・`/source-items`） | `each_time` | `not_needed` |
| `source_get` | 〈取り込み元〉から〈ファイル〉を 1 件読む | 読む | `source`・`get` | `file_ref` → `file` | 画面の口（`/call`）・📎 の取り込み（1 回で 20 件まで） | `each_time` | `not_needed` |
| `source_knowledge` | 〈取り込み元〉から〈知識の束〉を読む | 読む | `source`・`knowledge` | （なし）→ `knowledge_bundle` | 写す口（`knowledge-copy`）・入れる口（`knowledge-import`） | `each_time` | `not_needed` |
| `source_add` | 〈家〉に〈表の原本〉を足す | 書く | `home`・`add` | `table_original` → `home_ref` | ✓ の後の送り（`source_push`） | `pass` | `none` |

## 欄

| 欄 | 中身 |
|---|---|
| `name`・`label`・`sentence` | 行の名前・表示名（ja・en）・人が読める 1 文（〈 〉は種類） |
| `direction` | `read`／`write` |
| `target_server`・`target_role` | 相手を**役で指す**。サーバは `source`（登録して有効にした取り込み元のどれか。家も含む）／`home`（家＝設定 `sourceHome` だけ）、道具は設定 `sourceProvider` の欄名 |
| `input_kinds`・`output_kinds` | 種類の名前（`kinds` の節に表示名） |
| `args` | 引数の写像。相手の引数の名前 ← 種類。`required`（**Asterism が必ず渡すか**。相手にとって必須か、ではない）・`fixed`（固定の値。JSON の書き方の文字列で、`"true"` は真偽値の真）・`screen`（画面の口から渡せるか）・`note` |
| `returns` | 返りの写像。返りの欄（`path`）→ 種類。`required` は無いと失敗（または行を飛ばす）にする欄 |
| `callers` | 今の呼び手（複数ありうる）: `screen`（画面の口）／`attach`（📎 の取り込み）／`copy`（写す口）／`import`（入れる口）／`after_confirm`（✓ の後の送り） |
| `approval` | `each_time`（人の操作を受けて呼ぶ。1 回の操作で複数件を呼ぶことがある）／`pass`（設定で通してあり、人の操作なしに機械が呼ぶ。`source_add` は ✓ の後に機械が送り、設定 `sendOriginalsToHome` で切れる） |
| `undo` | `not_needed`（読むだけ）／`none`（Asterism からは取り消せない）／`tool`（取り消す道具がある・今は 0 件） |

### 相手を役で指す理由

サーバ名・道具名（例: Graphium の道具の名前）は設定が決める物で、コードに置かない決まり
（`mcp_client.py` 冒頭）。目録の行も役で指し、名前を持たない。役 → 道具名の対応は、取り込み元の
目録（S0）が出す。

## 置き場所

| 物 | 場所 |
|---|---|
| コードの目録（葉のモジュール・JSON の形の dict） | `ingest/src/asterism/operation_catalog.py` |
| ストアの正本 | グラフ `…/graph/vocab/operations`（`substrate.OPERATION_CATALOG_GRAPH`）。項目は `…/vocab/operation-catalog#<名前>`・種類は `#kind-<名前>` |
| 種まき・読み戻し・読む口の中身 | `ingest/src/asterism/operation_store.py`（欄の型 → RDF の規則は `relation_store` の物をそのまま使う） |
| 起動時の種まき | `api` の起動（関係の種まきの隣・冪等・失敗しても止めない） |
| 読む口 | `GET /api/operations`（認証なし・秘密なし）・MCP `list_operations`。どちらも `{operations, kinds, source}` |

ストアが無い・読めない・空・形が壊れている（コードの目録の名前が欠けている）ときは、コードの目録を
返し `source` を `"code"` にする（関係の目録と同じ）。

グラフは正準でなく、`readable_graph_iris` にも入らない（データセットの範囲に混ざらない）。
関係の目録と違い、生の SPARQL（`sparql_query`）から名前を挙げて読む道は開けていない。

## 写しを見張る検査

行は実行に使わないので、ずれても何も壊れない。だから検査で落とす（`api/tests/test_operation_catalog_sync.py`）。

| 検査 | 中身 |
|---|---|
| 役 | 行の `target_role` の集合 = `SourceProvider` の欄 |
| 画面の口 | `callers` に `screen` のある行の役 = `CALL_ARGS_ALLOWED` の役、`screen` な引数 = 許可された引数 |
| 引数 | `source_push` が渡す 3 つ・`get` の `inline: true`・`list` の `exts`・`knowledge` の引数なし（2 か所とも） |
| 返り | 必須の欄だけの返りを読み手（`parse_source_items`・`parse_source_file`）が読める・1 つ欠くと飛ばす／失敗する・`add` の `id` と `duplicate` |
| 書く道 | `add` の相手は家だけ・設定で切れる・`/call` の許可の一覧に無い |
| 根拠にしない | 呼び口の 5 つのモジュールが目録を import していない |

## 残した穴

- **種類はオントロジーの IRI に結んでいない。** 短い名前と表示名だけ（`file`・`knowledge_bundle` …）。今のオントロジーに当たる種類が無い。O2（2 本目の相手）で写像の欄が足りるかを測る時に決める
- 返りの写像は「どの欄を読むか」まで。入れ子の束（知識の束）の中身は 1 行（`$`）で、形は `knowledge_bundle` の検査に任せている
- 人が操作を足す口・画面は無い（組み込みの 4 行だけ）
- 1 回ごとの来歴・AI が目録を通して呼ぶ道は無い（O1。ADR `source-switch-mcp-client.md` の改訂が要る）
- 同期の検査の一部は、呼び口のソースの文字列一致に頼る（変数名を変えると、事実が同じでも落ちる）。`approval`・`undo` は検査していない（人が読んで決めた欄）
- 種まきが失敗してストアが古いままだと、古い行が `source: store` で返る（形の検査は名前がそろっているかだけ。関係の目録と同じ）
- 欄の型 → RDF の規則は `relation_store` の private な関数を使う。値が全部文字列の入れ子の dict は言語つき文字列として写るので、そういう欄は足せない
- `append_rows`・`resync_rows` は行にしていない（逆向き＝外の AI が Asterism へ行を入れる道具）
- 画面には出していない（マニュアルも変えていない）
