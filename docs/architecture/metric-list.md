# 指標の一覧 — `list_metrics` と、動いている間に足した道具

状態: 実装（M1）。設計は AI for Science 側 `ui-redesign-2026-10-19/design.md` §24.6・§24.9。
前提 = [`object-cards-ui.md`](object-cards-ui.md)（答えの形 `output_kind`）・
[`mcp-endpoint-on-the-app.md`](mcp-endpoint-on-the-app.md)。

## 背景

名前つき・型つきの集計は、データセットごとの `registry/<id>/query_tools.yaml` に既にあり、
MCP に個別の道具として出ている。足りなかったのは 3 つ。

| 足りなかった物 | 決め |
|---|---|
| データセットをまたぐ指標の持ち主 | **共有のことば（`registry/vocab-shared/query_tools.yaml`）。** 用語（`for_terms`）に結んだ・複数のデータセットが答える問いを、既にここが持っている。新しい置き場は作らない |
| 一覧する口 | MCP の道具 `list_metrics`（`asterism.catalog.list_metrics`） |
| 動いている間に足した指標が `/mcp` に出るか | **出なかった**（実測）。登録が `build_server` の時の 1 回だけだった。この PR で直した（下） |

## 指標とは

型つきの道具（`query_tools.yaml` の宣言）のうち、答えの形（`output_kind`）が `facts` 以外のもの
（`quantity`・`series`・`pairs`・`ranked`・`breakdown`）。宣言が `output_kind` を言っていない道具は（明示の `facts` は推定しない＝指標にしない。`QueryTool.kind_declared`）、
画面のカードと同じ機械の推定（`infer_output_kind`）で決め、`output_kind_inferred` を真にする。
正本は宣言のまま。`list_metrics` は読むだけで、ストアにも別のファイルにも写しを置かない。

知識の問い（`kq_…`・`answer_knowledge_question`）は指標に数えない。

## 1 件の形

| 欄 | 中身 |
|---|---|
| `name` | 呼ぶときの名前（`resolve_tool_names` の結果。`find_datasets` の `tools[].name` と同じ） |
| `title`・`description` | 宣言のまま |
| `output_kind`・`output_kind_inferred` | 答えの形と、それが推定か |
| `params` | `name`・`type`・`required`、あれば `description`・`default`・`enum`・`minimum`・`maximum` |
| `values` | 値の列（札 `value`・`count`・`x`・`y`、または札の無い数の列）。あれば `quantity_kind`・`unit`・`label` |
| `owner` | `{kind, id, name}`。`kind` は `dataset`（そのデータセットの指標）か `shared`（共有のことばが持つ、データセットをまたぐ指標） |
| `terms`・`answering_datasets` | `for_terms` のある指標だけ。結んだ用語の IRI と、全部の用語に答えるデータセットの数の下限（`wired.json`） |

- 下書き・取り下げたデータセットの指標は `include_drafts` のときだけ（`find_datasets` と同じ規則）
- 答えるデータセットの無い共有の問いは出ない（`prune_unwired_tools` のまま）
- 見本（`datasets/<name>/`）の指標は `ASTERISM_BUNDLED_TOOLS=1` のときだけ
- 並びは、共有のことば → 持ち主の名前 → 指標の名前

## 動いている間に足した道具

`find_datasets` はレジストリを毎回読むので、起動の後に公開したデータセットの道具の名前を言う。
しかし道具の登録は起動の時の 1 回だけで、その名前は `tools/list` に無く、呼べなかった
（「登録されていない名前を言う発見は、発見が無いより悪い」— `catalog.py` 冒頭）。

`asterism_mcp.server._DeclaredQueryTools`（FastMCP の中間処理）が、`tools/list` と `tools/call` の前に
宣言と登録を突き合わせる。

| 宣言の変化 | すること |
|---|---|
| 足された | 登録する |
| 消えた | 引っ込める |
| 中身が変わった（引数・問い合わせ・題） | 入れ替える |
| 変わっていない | 何もしない（各 `query_tools.yaml` と `vocab-shared/wired.json`・`knowledge.json` の時刻と大きさ、見本の環境変数を印にして見分ける） |

宣言の道具でない名前（`@mcp.tool` の道具・アプリが足す書き込みの道具）は触らない。
生成したコードは実行しない（登録するのは、宣言を閉じ込めた決まった処理だけ。これまでと同じ）。

## 予約名

`catalog.RESERVED_TOOL_NAMES` に `list_metrics`・`list_relations`・`answer_knowledge_question` と、
アプリ内の `/mcp` が足す書き込みの道具 `append_rows`・`resync_rows` を足した（どれも抜けていて、
同じ名前の宣言がサーバ自身の道具を黙って置き換えていた）。データセットがこの名前の道具を宣言すると `{dataset}_` が付く。

## 残した穴

- つながったままの別のセッションには、道具が増えたことを知らせない（次に一覧を取るか、その道具を呼んだ時に合う）
- 同じ時刻・同じ大きさで中身だけ変わった宣言は、次に変わるまで古いまま
- 登録に失敗した宣言（警告は出る）は、宣言が次に変わるまで試し直さない
- 見本（`datasets/`）の宣言は印に入れていない（動いている間に変わらない前提。開発中に変えたら再起動）
- 突き合わせが失敗したとき（警告は出る）は、前の登録のまま一覧・呼び出しを続ける
- 指標を足す画面・HTTP の口（`GET /api/metrics`）は無い。足す道は今のまま（設計の公開・`save_query_tool`・テーマの問い）
- 「指標」は答えの形で決めるので、数の列が 2 つ以上あって形を言っていない道具は入らない（推定が `facts` に倒す）
- demo-agent（Ask）の道具の一覧は、この PR では触っていない
