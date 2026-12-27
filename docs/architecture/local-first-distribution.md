# ADR: ローカルファースト配布 — 同一ソフトの 3 つの置き場所と、その間の受け渡し

状態: **実装済（中核）**（2026-08-12 着手 / 最終更新 2026-12-27）— Phase 1（`asterism-local`）・Phase 2（デスクトップシェル＋自己完結バンドル＋署名/公証/updater）・Phase 3（snapshot exchange v1）まで実装済。残タスクは §7。

関連: [`instance-iri-base.md`](instance-iri-base.md)（IRI の所有と `.invalid` 既定）/
[`store-mcp-split.md`](store-mcp-split.md)（トポロジ A/B・露出プロファイル・publish=Crucible 橋渡し）/
[`production-deployment.md`](production-deployment.md)（ホスト型 1-box の正）/
[`crucible-registration.md`](crucible-registration.md)（Crucible 登録の手動レシピ）/
[`kantan-mode-two-tier-ux.md`](kantan-mode-two-tier-ux.md)（研究者ひとりで完走する UX）。

## 0. 一行サマリ

Asterism は 1 つのソフトのまま **手元（ラップトップ）／常時稼働（組織サーバー・共有ホスト）** のどこにでも置け、手元は「作る場所」・常時稼働は「引用できる置き場」と役割分担する。Phase 1 は `asterism-local` ＝ Docker なし 1 コマンドのループバック専用起動。

## 1. 文脈

サポートされるインストールは `docker compose up`（README）で、体験するにはサーバーが要る。
ホストすると VPN/パスワードの壁で共有しづらく、なにより主要ユーザー（未公開の実験データを持つ研究者）は**データを外部サーバーへアップロードできない**。一方で実装はもともとローカル寄りに出来ている:

- api は既定 127.0.0.1 バインド・完全シングルテナント・全パス env 化（`main.py` `Settings`）。
- ホスト運用の関心事（TLS・ログイン・SPA 配信・トークン注入）は caddy+authgate 層に隔離済み。
  **FastAPI に SPA を配信するコードは無い**（`ui/vite.config.ts` の「prod は FastAPI が配信 (M0c)」コメントは stale）。
- ストアは外部 Oxigraph HTTP サーバ（組み込みモード無し）。
- ローカル LLM は openai-compatible クライアントで対応済み（Ollama / LM Studio を docstring で名指し）。

## 2. 決定: 3 つの置き場所は「同一ソフトの構成違い」

| 置き場所 | 役割 | 実体 |
|---|---|---|
| 手元（ローカルモード → 将来デスクトップシェル） | **作る場所**。未公開データを外に出さず設計・取り込み・検証 | `asterism-local`（本 ADR Phase 1） |
| 常時稼働（組織サーバー / 共有ホスト） | **引用できる置き場**。安定 IRI・`/describe`・SPARQL/MCP を常時応答 | 既存 `compose.prod.yaml`（変更なし） |
| Crucible | その上の**登録簿**。エンドポイント+メタデータのみ、データは持たない | 既存 ADR（store-mcp-split §7 / crucible-registration） |

手元は電源が落ちる＝公開の窓口にはなれない。「引用できる事実」は常時稼働層に置いてはじめて引用できる。**3 层は別プロダクトではなく、同じコードベースの配布形態**（README の設計原則 "Self-hostable, single deployment" の延長）。

### 用語の整理（既存 2 軸に第 3 の軸を追加）

| 軸 | 意味 | 決定の場所 |
|---|---|---|
| promote（昇格） | インスタンス**内**で draft→canonical（引用可能化） | 既存（lifecycle ADR） |
| publish（外部公開） | MCP フロントを外部に出す（Asterism→Crucible 橋渡し） | 既存（store-mcp-split §7） |
| **exchange（受け渡し）** | **インスタンス間**でデータセット版を移す（手元→常時稼働、NAS 経由共有） | **本 ADR §5（設計のみ）** |

## 3. 決定: ローカルモード `asterism-local`（Phase 1・本 PR）

新モジュール `api/src/asterism_api/local.py` + console script。**`main.py` は無改修** — `build_app` が返す app を外から装飾する。

1. **ユーザーデータディレクトリ**が既定（macOS `~/Library/Application Support/Asterism`、Linux XDG、Windows `%APPDATA%`。`--data-dir` / `ASTERISM_LOCAL_HOME` で変更）。compose の `/data/sources` 既定のままだと laptop では lifespan 冒頭の `ensure_dirs()` が `PermissionError` で死ぬ＝env 既定値は化粧ではなく必須。
2. **書き込みトークンの自動発行**（`<home>/write_token`、0600）と、**ループバック限定のサーバー側注入 middleware**。本番 caddy の `header_up X-Asterism-Token` のプロセス内等価物で、**replace 意味論**（クライアント発の `Authorization`/`X-Asterism-Token` を先に落とす。`require_write_auth` は `Authorization` 優先なので、迷い込んだ Bearer が注入トークンを影に隠すため）。ユーザーはトークンを見ない・貼らない。
3. **`--host` は意図的に無い**。ループバック注入と広いバインドは両立しない（LAN の誰でも書けることになる）。LAN 共有をしたければそれは常時稼働層（compose）の仕事。
4. **SPA 配信**は caddy の分割を再現: `/assets/*` のミスは**素の 404**（`vite:preloadError` の stale-chunk 自己修復が index.html フォールバックで壊れる — 2026-07 の実障害）、それ以外は index.html フォールバック（SPA はハッシュルーティングなのでこれで十分）+ `Cache-Control: no-cache`。`/api/*`・`/jobs`・`/health`・`/describe`・`/upload/*` は先に登録済みなので影にならない。`ui/dist` が無ければ API のみで起動し、ビルド方法を案内。
5. **Oxigraph 子プロセス**: `oxigraph serve --location <home>/oxigraph_store --bind 127.0.0.1:<空きポート>`（固定 argv・シェル無し・ログは `<home>/logs/oxigraph.log`・終了時 terminate→kill）。バイナリ探索は `ASTERISM_OXIGRAPH_BIN` → PATH。見つからなければ**インストール手順つきの明確な失敗**（brew / cargo / releases）。既に動いているストアがあれば `--oxigraph-url` / `CSV2RDF_OXIGRAPH_URL` で子プロセスを起こさない。
5b. **読みの子プロセス**（公開データの問いの読み。ADR `proposal-confirmation-model.md` §14.1）: 最初の読みのときに、`sys.executable -I <asterism_api/sparql_reader_child.py>` を最大 4 つ（外 2・中 2）起こす（標準入出力で 1 行ずつ・環境は空・作業の場所 `/`）。束ねたデスクトップでは `sys.executable` が束ねた Python（`uv-python/…/bin/python3`）なので、起こし方は追加の設定なしで同じ。アプリと同じプロセスグループに居るので、殻のグループごとの停止（SIGTERM→SIGKILL）で止まる。さらに、アプリだけが SIGKILL されても、標準入力が閉じ・親の PID の見張り（0.5 秒おき）で数百ミリ秒内に終わる（孤児が残らない）。起こせないときはアプリのプロセスの中で読み、`/health` の `sparql_reader` が `inline`。
6. **env 既定（`setdefault`＝ユーザー設定が勝つ）**: データパス一式のほか
   `ASTERISM_EXPOSE_RAW_SPARQL=1`（単一ユーザーのループバック箱は露出プロファイルの「同居・開」端。SPARQL ビューは製品の一部）と
   `ASTERISM_ALLOW_PRIVATE_LLM_BASE=1`（ローカル Ollama/LM Studio をモデル一覧に出す）。
7. **`asterism_api.main` の import は env 設定の後**（`ASTERISM_MAX_UPLOAD_BYTES` が import 時読みのため）。

### 縮退（すべて既存の明示 4xx に乗る）

- Docling 未設定 → PDF のみ 4xx（既存）。pandoc 無し → .docx のみ 4xx(既存)。この 4xx は最後の砦で、画面は置く前に知らせる（§6.3）。
- morph-kgc 未 install → materialize/ingest が失敗するため、extras `asterism-api[local]`（= `asterism-ingest[substrate]` + `asterism-mcp-tools`）を用意。
- **Ask は実接続**（Phase 1 追補で実装）: demo-agent を子プロセス起動（`uvicorn app:app --app-dir demo-agent`・空きポート・loopback）し、`/demo/*` を同一オリジン中継（本番 caddy `reverse_proxy /demo/*` の等価物）。中継は Ask 契約ヘッダ（`X-API-Key`/`X-LLM-*`）だけを転送し、**注入された `X-Asterism-Token` は子に渡さない**。`/demo/ask` は内部タイムアウト無しの LLM ループがあり得るため read timeout 無制限。子の `/health` は `/demo/*` 外で api 自身の `/health` と衝突するため中継せず、親が直接ポーリング。SPA は `VITE_DEMO_MODE=live VITE_DEMO_AGENT_URL=/` でビルド（本番イメージと同じ）。mcp 依存が無い/子が起動しない場合は警告して Ask のみ縮退（`--no-ask` で明示無効化も可）。

### セキュリティ意味論

「ローカルマシンに居る者＝所有者」モデル。127.0.0.1 バインド + ループバック注入 + umask 0o077（`asterism-api` と同じ private-by-default at-rest）。これは本番の「caddy セッションの内側＝トークン注入」と同じ信頼構造を 1 台に畳んだもの。

#### 追補（2026-10-05）: ブラウザはループバックの接続元だが、所有者ではない

**決定: ローカルモードは、トークン注入の外側に門（`LoopbackOriginGuard`・`local.py`）を置き、よそのサイトと DNS リバインディングからの要求を 403 で断る。**

利用者がブラウザで開いている**任意のサイト**のスクリプトも 127.0.0.1 に要求を送れ、注入はそれにもトークンを足していた。Origin・Sec-Fetch-Site・Host を見る箇所はどこにも無かった。実機（`asterism-local`・一時ホーム）での再現:

| よそのページからの送り方 | 結果（直す前） |
|---|---|
| no-cors の multipart POST（`/api/staging`・`/upload/samples`） | 200。ファイルが置かれ、取り込みジョブまで走った |
| no-cors の本文なし POST（`/api/datasets/world/retract`） | 200。見本データセットが引用対象から外れた |
| no-cors の text/plain・型なし Blob（JSON 経路） | 422（FastAPI 0.142 は JSON として読まない）＝副作用なし |
| application/json の POST・DELETE | プリフライトが 405 になり、要求は送られない |
| リバインディング相当（Host が `rebind.localhost:<port>`。ブラウザから見て同一オリジン） | トークンの要る読み取り（snapshot の書き出し）も DELETE も 200。**応答も読める** |

門の判定:

1. **Host がループバックの名前（`127.0.0.1`・`localhost`・`[::1]`＋ポート）でなければ、全メソッド・全経路で 403。** リバインディングでは Origin も同じよその名前になる＝Origin と Host が一致して 2. では止まらない。残る手がかりは Host だけ。照合は文字列で行う（URL として解釈すると `evil@127.0.0.1` が通る）。`0.0.0.0` も断る（よそのページが手元のサーバに届く既知の経路）。
2. **GET・HEAD・OPTIONS 以外と WebSocket は、出どころが同じオリジンであること。** Origin があれば、scheme が http（ローカルモードは http しか話さない）で、その host:port が Host と一致すること。無ければ Sec-Fetch-Site が `same-origin`／`none` であること。**どちらも無い要求（curl・登録した MCP クライアント・demo-agent の子）は今までどおり通す。** ブラウザは書き込み系の要求に必ずどちらかを付けるので、ここを通れるのはブラウザ以外だけ。

判断と含意:

- **注入を絞るだけの案（よそのオリジンにはトークンを足さない）は採らなかった**（利用者が選択）。状態を変える経路のおよそ半数は書き込みゲートを持たない（AI 呼び出し＝利用者の鍵を消費する `/api/propose` など・`/api/appdata/cards` の PUT/DELETE・ジョブの取り消しなど）。注入を絞っても、これらは素通しのまま残る。
- **不変条件: ローカルモードの GET 経路は状態を変えない。** 門は GET の出どころを見ない（よそのサイトからのリンク・`<img>`・IRI の参照を壊さないため）。GET で状態を変える経路を足せば、この門の外側になる（2026-10-05 に全 GET 経路を確認。`GET /api/staging/{id}/reshape` が結果をキャッシュに書くのは、意味のある状態の変更に数えない）。
- 経路ごとの既存の守り（見本の入れ替え＝JSON 本文＋`X-Asterism-Intent` を必須にしている。PDF 部品の導入・削除＝Origin を確認している）は、残しても門と二重になるだけで害は無い。
- MCP 仕様が求める「Origin の確認によるリバインディング対策」も、この門で満たす。ブラウザ上の別オリジンから `/mcp` を直接叩くクライアントは届かない（もともと CORS 応答が無いので、応答は読めていなかった）。
- **サーバ版は `build_local_app` を通らないので挙動は変わらない**（caddy＋authgate が信頼の境界）。
- 検証（実機）: 直した後は、上の表のよそのページからの 5 本がすべて 403 になり、副作用は残らない。リバインディング相当の Host も 403。同じ URL を `127.0.0.1` と `localhost` の両方で開いた画面からの書き込み（POST・PUT・DELETE）、デスクトップ版と同じエンジン（WKWebView）で開いたページからの書き込み、curl、MCP の `initialize` は通る。WebKit も書き込み系の要求に Origin と Sec-Fetch-Site を付ける（門のログで確認）。

#### 追補（2026-12-27）: 起こした子の口に、起動ごとの合言葉を掛ける

**決定: loopback の空きポートで起こす子の口は、起動ごとの合言葉（`Authorization: Bearer`）を持つ要求だけに答える。** 実装は `ingest/src/asterism/loopback_auth.py`。上の門はアプリの口、こちらは子の口の守り。

- **対象**: `asterism-local` の 4 つの子（内側の Oxigraph・外側の Oxigraph・Ask の子・PDF の子）と、`asterism-agent serve` の Oxigraph。
- **合言葉**: 起こすたびに、子ごとに別の値（ランダム・43 文字）。子へは環境変数で渡し、引数・URL には載せない。親はプロセスの中の表にだけ持ち、その子の出どころ（scheme・host・port）への要求にだけ付ける。外側の Oxigraph を起こし直したときは新しい値になり、次の要求から新しい値が付く。子を止めたら、表からも消す。
- **環境変数**: Oxigraph の子は `ASTERISM_OXIGRAPH_ACCESS_TOKEN`。Python の子は、自分の口の分が `ASTERISM_DOOR_TOKEN`、つなぐ先の分が `ASTERISM_PEER_TOKENS`（出どころ → 合言葉の JSON）で、起動の直後に取り出して環境から消す。どれも無いとき（compose・単体で起こす形）は、合言葉なしで動く。
- **子の側**: 合言葉の無い要求は、中身を見ずに 401（`/health` も `OPTIONS` も同じ）。Oxigraph は、確かめるようにパッチを当てて組んだ物（[`oxigraph-upgrade.md`](oxigraph-upgrade.md)）。
- **確かめ**: 起こした側は、起こすたびに、合言葉を付けない要求が 401 で断られる事を 1 回確かめる（名前や版では信じない）。
- **つなぎ方**: 合言葉を付ける要求は、環境のプロキシ設定（`HTTP_PROXY`・macOS のシステム設定）に関わらず、子へ直につなぐ（合言葉をプロキシへ送らない）。子へ届きうる通信の呼び出しが合言葉の付け方を決めている事と、付けるときに直につなぐ指定を対で持つ事は、`api/tests/test_loopback_auth_callers.py` が固定する。
- **方針**: デスクトップの殻は `ASTERISM_OUTER_NET_POLICY=require` を明示して渡す。`require` で断らない子は使わない（内側の Oxigraph ならアプリは起動せず終了コード 2・外側は止めて外側なしで続ける・Ask の子は止めて Ask を無効にする）。外側の見張りは、合言葉なしの要求に答えた物を起こし直さない（確かめが届かなかっただけなら、次の周期でまた起こす）。明示が無いとき（ソースから起こす開発の形。`ASTERISM_OXIGRAPH_OUTER_BIN` だけを渡した形を含む）は、警告をログに出して続ける。PDF の子は、方針に関わらず、断らなければ使わない。`asterism-agent serve` は stderr に警告を 1 回出して続ける。
- **守る相手**: 同じ機械のブラウザで開いたほかのページからの要求・同じ機械のほかの利用者・loopback へは届くが、この利用者のプロセスやファイルは読めないプログラム。
- **対象外**: この利用者の権限で動く、制限の無いプログラム（データのファイルを直に読めるので、口の合言葉では守れない）。
- **残る所**: 公式の配布物の Oxigraph は合言葉を確かめない。それを使う形（ソースから起こす `asterism-local`・pip で入れた `asterism-agent`）では、警告は出るが、ストアの口は開いたまま。
- **使い方の変化**: 起動中のデスクトップ版のストアへ、別に起こした道具から直につなぐ事はできない（合言葉は起動ごと・アプリのプロセスの中だけ）。

## 4. IRI — 新しい決定は無い（既存 ADR がそのまま効く）

[`instance-iri-base.md`](instance-iri-base.md) の設計はローカルモードのためにあったかのように噛み合う:

- 手元の既定は `ASTERISM_IRI_BASE` 未設定 = **`https://asterism.invalid`**。RFC 2606 により「まだ公開の住所を持たない」ことが識別子自身に書いてある。ゼロ設定の試用はこのままで正しい。
- **出版する瞬間が実ベースを決める瞬間**（既存 ADR の文言どおり）。公開先が最初から分かっているなら、手元でも `ASTERISM_IRI_BASE=<公開先のベース>` を設定してから設計する＝exchange 時のリベースが不要になる（推奨）。
- IRI 不変性も既存のまま: ベース変更は以後の設計にのみ効く。既に**引用された** IRI は書き換えない。

## 5. snapshot exchange（Phase 3・**v1 実装済**）

状態: **実装済（v1）** — `api/src/asterism_api/exchange.py`。`GET /api/datasets/{id}/snapshot`（export・token-gated: アーカイブは source を含む機微 read のため `/api/sparql` と同格のゲート）＋ `POST /api/datasets/import`（multipart・token-gated）。v1 の確定判断:

- **export は promoted（公開済み確定版）のみ**。「確定版だけを出版する」の機械化。
- **import は ingested（取り込み済み・未公開）で着地**し、公開は**既存の promote ゲートを再利用** — 整合レポート・オントロジー投影（model.yaml から決定論再投影）・crosswalk 再構築・togomcp 配信は全て既存経路が実行し、exchange は一切再実装しない。引用可能化のゲートは 1 つのまま。
- meta.json は許可リストでサニタイズ（ライフサイクル/グラフポインタはインスタンス結合状態なので持ち込まない）+ `imported` 来歴（origin base・exported_at・rebased・sha256）を記録。
- 既存 id との衝突は 409（再取り込み/新版化は将来）。tar は traversal/伸長サイズをガード。
- **実 2 インスタンス e2e 済**: A（`.invalid`）で確定→export→B（実ベース）へ import（決定論リベース）→promote→B の SPARQL で B ベースの IRI が引ける。

以下は当初の取り決め（実装が従った設計）:

- **単位 = データセットの版**。スナップショット = ①canonical グラフの Turtle ダンプ ②レジストリ一式（meta/model/mie/mapping/diagram + 履歴）③マニフェスト（dataset id・slug・**発行元インスタンスと `iri_base`**・版・トリプル数・ハッシュ）。不変・追記オンリー。
- **受け入れ側**が新データセット（または既存の新版）として取り込み、`data_seq` は**受け入れ側で採番**（単調性はインスタンス内不変条件のまま）。
- **IRI の跨ぎ方**: マニフェストの `iri_base` が受け入れ側と同じならそのまま。`.invalid`（未公開）や別ベースなら、`…/datasets/<slug>/(ontology#|resource/)` 形を受け入れ側ベースへ**決定論リベース**（K13 `normalize_dataset_namespace` が設計に対して既にやっていることの、データグラフへの拡張。prefix 置換で機械的に可能）。**公開済みベースの IRI はリベースしない**（引用の同一性）。
- **NAS 共有は同じスナップショットの置き先違い**。ライブの data root を SMB/NFS で複数人共有するのは**不可**（RocksDB は単一 LOCK ライタ・`meta.json` はロックレス RMW・watcher は inotify で遠隔書込を見ない）。共同編集が要るなら常時稼働層を 1 つ立てる。
- store-mcp-split §7 の publish（MCP フロント公開）とは**別物**。exchange はデータが動く、publish はエンドポイントが公開される。

## 6. 検証（本 PR）

- 単体（`api/tests/test_local.py`）: 注入 middleware（追加・strip・非ループバック不注入・`require_write_auth` を素通しで通る end-to-end・非ループバックは 401 のまま）／門（§3 追補 2026-10-05: ループバック名でない Host・よそのオリジンからの書き込み・WebSocket は断る、同じオリジン・Origin の無いクライアントは通す。`test_local_mcp.py` で `/mcp` も）／SPA 分割（`/assets` 実 404・fallback no-cache・`/health` `/jobs` 非遮蔽）／env 既定・トークン 0600 冪等／oxigraph 不在の明確な exit 2。
- 実機: `asterism-local`（実 Oxigraph +ビルド済み SPA）でブラウザ起動 → `/health` ok → トークン無しの書き込み系呼び出しがループバックから通ることを確認。
- 副次修正: 4 パッケージの `readme = "../README.md"`（プロジェクト外パス）を撤去 — 最新 hatchling が拒否するため**新規 venv 作成（=CI）が repo 全体で壊れていた**。

## 6.1 決定: 更新フィードは Pages の固定 URL（2026-08-14）

**フィードの置き場所は `docs/updater/latest.json`（GitHub Pages）であって、
リリースアセットではない。**

当初は `releases/latest/download/latest.json` を使っていた（「Pages の配管が
要らない」という理由で選んだ）。これは壊れる。`releases/latest` は **tagpr が
リリースを publish した瞬間に新しいタグを指す**が、その `latest.json` を作って
添付するのは Desktop Release ワークフローで、ビルドに約 15 分かかる。その窓の
あいだフィードは 404 になり、api はそれを 502 に翻訳する。**v0.14.0 のリリース
直後に実際に発生**（設定→このアプリ→今すぐ確認が「更新の確認に失敗しました —
HTTP 502」）。手動確認だけでなく、同じ URL を見る Tauri のネイティブ自動更新も
黙って失敗していた。リリースのたびに必ず開く窓であり、たまたま踏まれていな
かっただけ。

Pages のコピーは**ビルドが成功した後にだけ**書き換わるので、

- 欠けている瞬間が無い（切り替わりが原子的）、
- ビルドが落ちたときは「前の版を提供し続ける」＝壊れるのではなく止まる、
- `releases/latest` のようにタグの publish と連動しない。

同じ事故を先に踏んだ Graphium（v0.16.4 / v0.16.5 で公証失敗により
`latest.json` が古い版に固定された）の `tauri-build.yml` が出典で、逆行防止の
semver 比較・同版は通す・push race の rebase リトライも含めて倣っている。

Tauri の `endpoints` は **Pages を先頭・旧リリース URL を fallback** の 2 本
立てにする。既に配布済みの 0.13.x は旧 URL しか焼き込んでいないため、旧 URL も
生かしておく必要がある。

**二重の安全網**: `release-update-drift-check.yml`（日次 cron）が「最新の
安定版リリース」と「Pages が配信している version」の乖離を検知し、
`release-failure` ラベル付き Issue を 1 本だけ起票する。ビルド失敗そのものは
Actions の通知で分かるが、こちらは*結果として更新が出ていない*状態を直接見る。

## 6.2 決定: 更新の日常導線は SPA のバナー（2026-08-17）

**更新は画面上部のバナーからワンクリック**（Graphium と同じ）。ネイティブの
メニュー項目「アップデートを確認…」は fallback として残す。

それまでの形（#338/#350）は「起動 8 秒後にネイティブの modal ダイアログ、
以後はメニューバーから探す」で、設定→このアプリの「今すぐ確認」も知らせる
だけだった（更新にはメニューを辿らせる）。ユーザー報告＝「Graphium は
UI 上部にボタンが出る。asterism はメニューの中から選ばないといけないので手間」。

**なぜ SPA から直接できなかったか**: 窓は `http://127.0.0.1:<port>` の
**リモート**オリジンで、Tauri はリモートオリジンに **capability が名指し
しない限り一切の IPC を許さない**（`capabilities/default.json` はローカル
`tauri://` 文脈にしか効かない）。「SPA は IPC に繋がない」はこの制約の裏返し
であって、目的ではなかった。

**決定**:

- シェルが起動時、窓が読み込む**その 1 オリジンだけ**を対象に runtime
  capability を登録する（`desktop/src-tauri/src/lib.rs`
  `grant_spa_update_ipc`＝`tauri::ipc::CapabilityBuilder` を
  `.remote("http://127.0.0.1:{port}")` で）。ポート込みなので、8765 が
  取られていて乱数ポートに落ちた起動でも効く。**開くのは 3 つだけ**＝
  `updater:default`（check / download-and-install。endpoints と minisign
  公開鍵は tauri.conf.json 固定＝ページは接続先を変えることも署名検証を
  飛ばすこともできない）・`process:allow-restart`・`core:resources:allow-close`
  （`check()` が返す Update ハンドルの返却）。shell/fs/dialog/window は開けない。
  ＝ページが乗っ取られても「正規に署名されたリリースをインストールする」
  「アプリを再起動する」以上のことはできない。
- SPA（`ui/src/desktop/updater.ts` + `UpdateBanner.tsx`）が Graphium の
  `lib/updater.ts` + `components/UpdateBanner.tsx` と同じ形で持つ: 起動 5 秒後
  と 24 時間ごとに `@tauri-apps/plugin-updater` の `check()`、見つかれば
  CustomEvent → 最上部の全幅バナー「Asterism X.Y.Z が利用できます
  ［今すぐ確認］［再起動して更新］」、押せば `downloadAndInstall`（DL 進捗 %
  を表示）→ `relaunch`。Tauri の JS パッケージは dynamic import＝web 版では
  遅延チャンクが存在するだけで読み込まれない。`isTauri()`
  （`__TAURI_INTERNALS__` の有無）が false なら全て no-op。
- 設定→このアプリの「今すぐ確認」も同じ `check()` を叩き、更新があれば
  「画面上部のお知らせから更新できます」。デスクトップのバックエンドを普通の
  ブラウザで開いている場合（`/api/instance` は desktop・IPC は無い）だけ、
  api の `/api/desktop/update-check`（報告のみ）に fallback。
- シェルの起動時ネイティブ自動チェック（modal）は撤去。メニュー項目は
  ページが助けにならないとき（白い窓・IPC 拒否・壊れたビルド）のために残す。

**検証（実機）**: `tauri build --debug --bundles app` で版数 0.1.0 の .app を
作り、checkout バックエンド＋本 PR の SPA で起動 → 8765 は本物の Asterism が
使用中で**乱数ポート（57245）に落ちた状態のまま**バナー「Asterism 0.15.0 が
利用できます」が出る（＝runtime capability がその場のポートで効いている）→
「再起動して更新」→ 28%→100% → 差し替え → 再起動後の `/api/instance` が
`app_version 0.15.0`・`update-check` が `update_available false`。
一周が SPA のクリック 1 回で完了。

**罠**: `tauri dev` の生バイナリで「再起動して更新」を押してはいけない。
updater の macOS 差し替え先は実行ファイルの親（`Contents/MacOS` を含まなければ
そのディレクトリ）＝`target/debug/` ごと置き換えに行く。検証は必ず .app で。

## 6.3 決定: 変換できない文書の形式は、置く前に画面へ伝える（2026-10-05）

**サーバが「いま Word／PDF を変換できるか」を `/api/instance` で返し、画面は
変換できない形式を置く前に外す。判定は「デスクトップかどうか」ではなく
「実際に変換できるか」。**

それまで画面は、どの置き場所でも Word・PDF を受け付けると案内していた
（置く欄の文言・ファイル選択の `accept`・「文書を追加」）。デスクトップ版は
pandoc も Docling も同梱せず、Finder から起動したアプリの PATH
（`/usr/bin:/bin:/usr/sbin:/sbin`）には Homebrew の pandoc も入らないので、
置いてから §3 の 4xx で止まっていた。開発用の `compose.yaml` も Docling が
無く、PDF で同じことが起きる。

- `/api/instance` に真偽値を 2 つ足す: `can_convert_docx`（pandoc が見つかる＝
  `documents.pandoc_available()`。探す順は `ASTERISM_PANDOC_BIN` → PATH（§7）。`pandoc_version()` の前半だけで、
  子プロセスは起こさない — この経路は認証なしで何度も呼ばれるため）と
  `can_convert_pdf`（`ASTERISM_DOCLING_URL` が設定されている。届くかどうかまでは
  見ない）。どちらも「部品はあるが変換に失敗する」場合は既存の 4xx のまま。
  サーバはリクエストごとに調べるが、画面は `/api/instance` の答えをページを
  開いているあいだ覚えているので、あとから入れた pandoc が画面に出るのは
  再読み込みのあと。論文の XML（JATS）は変換が
  要らないので常に取り込める。
- 画面（`ui/src/documentFormats.ts`）は、変換できない形式を案内の文言と
  ファイル選択の `accept` から外し、「Word・PDF は、デスクトップ版ではまだ
  取り込めません。」と 1 行添える（利用者が「先に言う」案を選んだ）。ドラッグで
  置かれたときはサーバへ送る前に画面で止め、形式を名指しして理由を言う。
- `desktop` は言い方を分けるためだけに使う（「デスクトップ版ではまだ」／
  「このサーバでは」）。可否そのものには使わない。
- 旧 api（フィールドが無い）に当てた画面は「変換できる」とみなし、これまで
  どおりに振る舞う（§3 の 4xx が残る）。

**この形にした理由**: 可否が実際の状態で決まるので、あとで pandoc を同梱すれば
画面は作り直さずに Word を受け付けるようになる（§7）。

## 6.4 決定: AI の選択肢に Gemini と GitHub Copilot サブスクを足す（2026-10-20）

姉妹アプリ Graphium の AI プロバイダに揃える。ID は `gemini` と `copilot-subscription`。

| 項目 | 決定 |
|---|---|
| `gemini` | Google の OpenAI 互換エンドポイント `https://generativelanguage.googleapis.com/v1beta/openai/` に**固定**。利用者は base を入れない（入れても無視）・キー必須。中身は既存の `OpenAICompatibleLLMClient`。固定 base なので SSRF 検査の対象外。モデル一覧は `models/` 接頭辞を剥がす。共有キー（`server_keys`）の対象に加える |
| `copilot-subscription` | **GitHub 公式 SDK（PyPI `github-copilot-sdk`）** 経由で、利用者の手元の `copilot` CLI のログイン（`gh` のログインも可）を使う。キー無し・base 無し。共有キーの対象外 |
| 使える場所 | **単一ユーザー（`ASTERISM_SINGLE_USER=1`＝デスクトップ）だけ**。共有サーバでは 1 人のサブスクを全員が使うことになるので、LLM を作る前に 400（`detail.code = copilot_unavailable`）。`GET /api/llm/capabilities` が `{"copilot_subscription": bool}` を返す |
| 内蔵ツール禁止 | Copilot 内蔵のシェル・ファイル操作は**一切使わせない**。`available_tools` は空（Ask は自前ツール名だけ）・権限要求は全拒否・system は replace。自前ツールは SDK の `Tool`（handler 付き）として既存の `execute_tool` に流す |
| CLI の解決 | **SDK の CLI 自動ダウンロードは使わない**（`COPILOT_SKIP_CLI_DOWNLOAD=1`）。`ASTERISM_COPILOT_CLI` → PATH → `/opt/homebrew/bin` など既知の場所 → `npm prefix -g` の順に探す（Finder 起動のアプリは PATH が貧弱）。子プロセスの PATH にも同じ場所と `gh` の場所を足す。見つからなければ `copilot_cli_missing`、未ログインなら `copilot_not_signed_in`（`POST /api/models/available` の `detail` は `{code, message}`） |
| Claude サブスク | **入れない**。サブスクの一次クライアントを装う経路は規約に触れ、アカウント停止のおそれがある（Copilot は公式 SDK という許された経路があるので別） |
| 構造化出力 | Copilot に `response_format` の口は無い。Anthropic 経路と同じくプロンプト任せ |
| 使用量台帳 | provider 文字列は `copilot-subscription` / `gemini` のまま記録（Copilot は `assistant.usage` イベントの合算） |

共通部品（CLI 解決・クライアント生成・使用量の写像）は `step0/src/asterism_step0/copilot_support.py`。
api と demo-agent が同じものを使う（デスクトップ同梱は同じ site-packages）。Docker 版の demo-agent は
step0 を持たないが、Copilot は単一ユーザー限定なので影響しない。

## 6.5 決定: データの置き場の印（2026-12-02・P0 Step 5）

`asterism-local` は、起動のとき（ストアの子・トークン・控えより前）に、データの根の `asterism-api.lock` を OS の排他で握り、自分の PID を書く。握れなければ、終了コード 75 で終わる（二重起動・ポートを変えた起動・固まった古いバックエンドが残っている形）。デスクトップの殻は、再起動と「もう一度試す」で、印の持ち主が**自分の子か、殻が死んだ孤児のときだけ**止めてから起こす（印の PID の持ち主を、コマンドラインで確かめてから SIGTERM → SIGCONT → 待つ → もう一度確かめて SIGKILL）。持ち主の殻が生きている物は、固まって見えても止めない（`/health` では決めない）。止めないとき・止められないときは、画面が「アプリがすでに動いています。開いている Asterism を終了してから、もう一度開いてください。」を出す。決定の詳細・握る場所の理由は [proposal-confirmation-model.md §17.13](proposal-confirmation-model.md)。

## 7. スコープと残

- **Phase 2（デスクトップシェル）**: **v1 実装済 = `desktop/`（Tauri v2）**。シェルの契約は 1 つだけ＝`asterism-local` を spawn（起動器が Oxigraph/demo-agent の孫を監督）→空きポートの HTTP readiness を待つ→そのループバック URL でネイティブウィンドウを開く。終了時は **SIGTERM**（SIGKILL は孫をみなしごにする）。起動器の解決順= `ASTERISM_LOCAL_CMD` → 実行ファイルから祖先を遡って `api/.venv/bin/asterism-local`（`tauri dev` と repo 内ビルドの .app を両カバー）→ PATH。バックエンドログは app log dir（`~/Library/Logs/com.kumagallium.asterism/backend.log`）。**v2 追補=自己完結バンドル実装済**: `scripts/bundle-backend.sh`（`beforeBuildCommand`）が `src-tauri/backend/` を組み立て（uv 管理の standalone CPython+全パッケージ非 editable install・Oxigraph 単一バイナリ・demo-agent・datasets・SPA）、Tauri resource として .app に同梱（約 370MB）。シェルは同梱 backend を最優先で解決し `python3 -m asterism_api.local` で起動（console script の shebang は再配置で壊れるため使わない）。env で全ペイロードをバンドルに向ける（`ASTERISM_UI_DIST`/`ASTERISM_OXIGRAPH_BIN`/`ASTERISM_DEMO_AGENT_DIR`/`ASTERISM_DATASETS_ROOT`。demo-agent の env override は本追補で `local.py` に追加）。**リポジトリ外・環境変数なしで全スタック起動を実機実証**（repo も Python も Docker も Homebrew も不要）。`tauri dev` はバンドルせず checkout 解決＝反復は速いまま。**v3 追補=署名/公証/updater 完了**: 自動アップデートは実装済（#338 クライアント＋#339 release workflow。フィードは §6.1 の Pages 固定 URL・日常導線は §6.2 の SPA バナー）。署名/公証は #346 で完了＝同梱バイナリ 133 個の deep-sign＋app/dmg の公証＋staple・実機で `spctl` = Notarized Developer ID を確認（Resources 内バイナリの署名カバレッジは前例どおり Graphium の node 同梱に倣った・secret 名も Graphium と同一を流用）。自動 dispatch（#342/#344）込みで次リリースから全自動。**残**= Windows（Job Object・バンドル script の asset 名）・Docling のオプショナルダウンロード。※Ask 実接続は Phase 1 追補で実装済（§3）。
- **デスクトップ版での文書の変換（Word・PDF）**: どちらも**実装済**（2026-10-05）。Word は同梱、PDF はあとから入れる。
  - Word＝pandoc を同梱する。`bundle-backend.sh` が公式リリースの無改変バイナリ（3.12 に固定・sha256 を検証）を `backend/pandoc` に置き、シェルが `ASTERISM_PANDOC_BIN` で場所を渡す（`documents.pandoc_path()` が env → PATH の順に探す。Oxigraph と同じ形）。画面は §6.3 の判定で自動的に Word を受け付ける（画面のコードは変えていない）。pandoc は GPL-2.0-or-later なので、ライセンス全文とソースの入手先を `backend/licenses/pandoc/` に同梱する（元は `desktop/third-party/pandoc/`）。Asterism 本体とはリンクせず、子プロセスとして呼ぶだけ。大きさ＝バイナリ約 190MB（配布時の圧縮後は約 40MB）で、同梱物全体は約 370MB → 約 530MB。公式バイナリは hardened runtime つきで署名済みで、付け直した署名（ad-hoc・runtime）でも動くことは手元で確認した。**リリースの署名・公証を通ることは未確認**（証明書が要るため。次のリリースで確かめる）。
  - PDF＝Docling は PyTorch とレイアウト解析モデルを要し（サイドカーの目安はメモリ 4〜8GiB）、同梱には向かない。利用者の意向（2026-10-05）: 最終的には、Graphium との連携も含めて Asterism 側でも PDF を扱えるようにしたい。方式は「Docling をあとから入れる」に決定（利用者の選択・2026-10-05）＝設定のボタンで実行環境とモデルを取得し、アプリが手元で Docling を子プロセスとして動かす。手元の実測（Apple Silicon・OCR なし）: 実行環境 1.0GB＋モデル 0.5GB・7 ページの PDF が 1.3 秒（モデル読み込み後）・メモリ最大 1.7GB。**実装済**（2026-10-05）＝ADR [`desktop-pdf-runtime.md`](desktop-pdf-runtime.md)。部品は同梱せず、設定の「このアプリ」タブにある「PDF の読み取り」から取得する（約 1.7GB）。
- **Phase 3（exchange）**: **v1 実装済（§5）** — マニフェスト形式・export/import 経路（token-gated API）・決定論リベースまで実 2 インスタンス e2e 済。残= かんたん UI への「書き出す/受け取る」導線・既存 id との衝突時の再取り込み/新版化。
- 残課題（本 ADR の外）: SSRF ガードの非対称（モデル一覧のみ private 拒否・ジョブ経路は素通し）の整理／env 名 `CSV2RDF_*`→`ASTERISM_*` 統一（既存の残課題）。
