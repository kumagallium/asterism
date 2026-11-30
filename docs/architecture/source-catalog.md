# 取り込み元の目録 — 設定の「説明の部分」だけを行にする

状態: 実装（S0）。設計は AI for Science 側 `ui-redesign-2026-10-19/design.md` §24.3・§24.9。
前提 = [`source-switch-mcp-client.md`](source-switch-mcp-client.md)・[`operation-catalog.md`](operation-catalog.md)。

## 背景

取り込み元（外の MCP サーバ）は設定（`appdata/settings.json` の `mcpServers`・`sourceHome`・
`sourceProvider`）としてあるが、目録の形ではなかった。AI が「どのシステムの何を、どの種類として、
どの読み方で読めるか」を Asterism に聞けるように、説明の部分だけを行にして出す。

## 出す物・出さない物

| | 欄 |
|---|---|
| **出す**（行） | `name`・`enabled`・`transport`（種類だけ）・`is_home`・`reading`・`roles`・`gives`・`takes` |
| **出さない** | `command`・`args`・`env`・`cwd`・`url`。読めなかった設定（`invalid`）のサーバ |

起動コマンドの正本は設定のまま。書けるのは画面だけ・有効化は人が全文を見てから・単一ユーザー限定、
も変えない。行はストアと MCP に出るので、ここに入れた物は外の AI が読める。`url` は起動コマンドでは
ないが、ホスト名とポートを含むので同じ扱いにした。

守り方は 2 段:

1. 行を作る側（`api/src/asterism_api/source_catalog.py` の `describe`）が、決まった欄だけで行を作る
2. ストアに書く側（`ingest/src/asterism/source_store.py`）が、欄の名前（`ALLOWED_FIELDS`・
   `ALLOWED_ROLE_FIELDS`）と値の形を検査し、合わなければ何も書かずに断る。値は、`transport`・`reading`・
   役が閉じた集合、種類と操作が短い名前、道具名が `[A-Za-z0-9_.-]{1,128}`（空白・`/`・`:` を含む値＝
   パス・URL・コマンドは通らない）。作る側も、この形に合わない道具名の役は行に出さない（警告を出す）

## 1 行の欄

| 欄 | 中身 | 出所 |
|---|---|---|
| `name` | サーバ名 | 設定 `mcpServers` のキー |
| `enabled` | 有効にしてあるか | 設定 |
| `transport` | `stdio`／`http` | 設定 |
| `is_home` | 家か | 設定 `sourceHome.server` |
| `reading` | 読み方。今は全部 `copy`（写す＝グラフに書き出し版で固定） | 固定。置いたまま問う道は V1 |
| `roles` | `[{role, tool, operation}]` — 役・相手での道具名・操作の目録の行の名前。書く道（`add`）は家の行にだけ付く | 下の「道具の役」＋`operation_catalog.roles()` |
| `gives` | 読める種類: `file`（`list` と `get` が両方ある）・`knowledge_bundle`（`knowledge` がある） | 役から導く |
| `takes` | 受け取る種類: `table_original`（家が有効で・`add` があり・設定 `sendOriginalsToHome` が切られていない） | 役・`is_home`・設定から導く |

種類の名前は操作の目録の `kinds` と同じ物。

## 名前（「取り込み元」の衝突）

「取り込み元（source）」は、登録した MCP サーバのほかに、写しの管理（`meta.knowledge_source`）・
問いの置き場（`vocab-shared/knowledge_sources.json` の `sources`）・原本の家
（`source_origins[].home.server`）にも使われている。

| 決め | 中身 |
|---|---|
| 行の単位 | 登録した MCP サーバ 1 つ |
| 行の `name` | **設定のサーバ名そのまま。別名を作らない。** `knowledge_source.name`（MCP から写した時）・`knowledge_sources.json` のキー・`home.server` と同じ値で突き合わせる |
| 道具と口の名前 | MCP `list_sources`・`GET /api/source-catalog`。返りは `{sources, count}` |
| 欄名 `source` | 使わない（`find_datasets` の `source`＝`registry`／`bundled`、`list_relations`・`list_operations` の `source`＝`store`／`code` と意味がぶつかる） |

## 道具の役をサーバごとに（利用者の裁定 2026-11-30・案 A）

これまで道具の役（`list`・`get`・`add`・`knowledge` → 道具名）は、全サーバ共通の 1 組
（設定 `sourceProvider`）だった。2 つ目のサーバは、同じ道具名を持っていないと読めなかった。

| | 規則 |
|---|---|
| 書く所 | 設定 `mcpServers.<名前>.roles = {list, get, add, knowledge}` |
| `roles` があるサーバ | **それがそのサーバの全部。** 書いていない役は「そのサーバには無い」（共通の 1 組から借りない＝2 つ目のサーバが 1 つ目の道具名を引き継がない） |
| `roles` が無いサーバ | これまでどおり共通の `sourceProvider` |
| 引く関数 | `mcp_client.parse_source_provider(settings, server)`。呼び口（`McpServerRegistry.provider(name)`）と目録（`source_catalog.provider_for`）が同じ関数で引く |

変えた呼び口: `/call` の許可の一覧（そのサーバの `list`・`get`）・`/source-items`・📎 の取得・
知識の束の 2 つの口（`knowledge-copy`・`knowledge-import`）・✓ の後の送り（家のサーバの `add`）。
どれも、サーバ名で役を引くようにしただけで、信頼の境界（`/call` は読む 2 つだけ・引数は固定・
`add` は ✓ の後だけ・単一ユーザー限定）は変えていない。**今の設定（`roles` 無し）のままなら、
振る舞いは同じ。**

`GET /api/mcp-servers` の `source_provider` は共通の 1 組のまま（画面は変えていない）。

## 置き場所と流れ

| 物 | 場所 |
|---|---|
| 設定 → 行（純関数） | `api/src/asterism_api/source_catalog.py` |
| ストアの写し | グラフ `…/graph/vocab/sources`（`substrate.SOURCE_CATALOG_GRAPH`）。項目は `…/vocab/source-catalog#s_<名前>`（英数字以外は 16 進に逃がす） |
| 写し方 | 設定の写しなので、毎回まるごと置き換える（サーバを消せば行も消える）。同じなら書かない |
| 写すとき | 起動時と、設定を保存したとき（`PUT /api/appdata/settings`）。単一ユーザーモードだけ。失敗しても起動・保存は止めない。写しは直列にし、設定は錠の中で読む（保存が並んでも、最後の設定に合う） |
| 読む口 | `GET /api/source-catalog`（設定から今の行を作る・単一ユーザーだけ・`write_auth`）・MCP `list_sources`（ストアの写しを読む。空・読めなければ 0 件） |

関係・操作の目録と違い、コードの目録（組み込み）は無い。グラフは正準でなく、`readable_graph_iris`
にも入らない。生の SPARQL（`sparql_query`・`/api/sparql`）から名前を挙げても読めない。

## 残した穴

- **`roles` を書く画面が無く、今の画面は `roles` を落とす。** 書くのは `settings.json` を直接か `PUT /api/appdata/settings`。設定の画面のフォーム・JSON の貼り付け・「Graphium と連携する」はサーバの 1 件を作り直すので `roles` が消え、そのサーバは共通の 1 組に戻る（有効の切り替えでは残る）。`GET /api/mcp-servers` の `source_provider` と、役が無いときの 409 の文言（「sourceProvider.knowledge が…」）も共通の 1 組の言い方のまま。O2 で画面と一緒に直す
- `roles` が `{}` のサーバは道具が 0（共通に戻らない）。誤って空で保存すると何も読めない
- ストアが落ちている間は、設定の保存のたびに写しが待って警告を出す（保存は成功する）
- `roles` の形の検査は緩い（オブジェクトでなければ無視・文字列でない値は空扱い）。設定の画面に誤りは出ない
- ファイルから入れた知識の束（サーバの無い取り込み元）は行にならない
- 写しの状態（`knowledge_source.version`・`copied_at`）や、行ごとの人が読む説明文は行に無い
- `settings.json` を手で書き換えたときは、次の起動か次の設定の保存まで、ストアの写し（MCP `list_sources`）が古い。`GET /api/source-catalog` は毎回設定から作るので新しい
- 道具名（`roles[].tool`）は行に出る。秘密ではないが、相手のシステムの形が外の AI に分かる
- 本物の Graphium では確かめていない（作り物の取り込み元 2 つで通した）
- 画面には出していない（マニュアルも変えていない）
