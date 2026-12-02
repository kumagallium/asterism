# 本番デプロイ構成（Private 完結・1箱バンドル）

Asterism を「本番と同じように運用」するための構成。`compose.prod.yaml` とその周辺
（`infra/caddy/`・`asterism.env`）の決定記録。実行手順も兼ねる。

## 方針：1箱 = 配布できる Asterism インスタンス1つ

ユーザー（DB 提供側）に Asterism サーバーを渡すときの**管理対象を増やさない**ため、
**1台に製品一式＋Private Crucible を載せた自己完結ユニット**を「1デプロイ」とする。
組織横断の【限定公開】Crucible（外部多者・国外ツール）は per-user 配布物ではなく
**別ホスト（crucible-prod）に隔離**するプラットフォーム共通基盤。本 ADR は前者を扱う。

```
                         Internet (443 / 80)
                              │
                    ┌─────────▼──────────┐
                    │  caddy             │  TLS + 全サイト Basic 認証 + SPA + ルーティング
                    │  (唯一の公開面)     │  ← ここだけがホストポートを持つ
                    └───┬───────────┬────┘
              /api,/jobs │           │ /demo
                         ▼           ▼
                    ┌────────┐  ┌────────────┐
              web ──│  api   │  │ demo-agent │── web
                    └───┬────┘  └─────┬──────┘
                        │  data       │ data
              ┌─────────┼─────────────┼──────────┐
              ▼         ▼             ▼          (caddy は data 網に居ない)
        ┌──────────┐ ┌──────────┐
        │ oxigraph │ │ docling  │   ← どちらも内部のみ・ホストポートなし
        │ -inner   │ │ (PDF ML) │   （内側のストア。網 `data`）
        └──────────┘ └──────────┘
   api ──(outer・内部)──▶ oxigraph-outer      外側のストア。api の写す役と戸口だけが届く
   api ──(relay・内部)──▶ oxigraph (nginx)     `/query` だけを返す中継 → api の戸口 /outer/query
                              └─(reader)── 外から入る MCP（Crucible の MCP・togomcp）
```

## サービスとポート

| サービス | コンテナ内 | 公開 | 役割・接続 |
|---|---|---|---|
| caddy | 80/443 | **80/443** | TLS・`forward_auth`→authgate・`ui/dist` 静的配信・`/api`/`/jobs`→api・`/demo`→demo-agent |
| authgate | 9000 | なし | セッション Cookie ログイン（標準ライブラリのみ）。caddy が `/__auth/verify` を検証 |
| api（asterism-api） | 8080 | なし | フルワークベンチ＋watcher。`ASTERISM_INNER_STORE_URL`・`ASTERISM_OUTER_STORE_URL`（無ければ `CSV2RDF_OXIGRAPH_URL` を内側として読む）・`ASTERISM_DOCLING_URL` |
| demo-agent | 8090 | なし | 接地 Ask。registry を read 共有・Anthropic キーは毎リクエスト持参 |
| oxigraph-inner（コンテナ `asterism_prod_oxigraph_inner`） | 7878 | **なし** | 内側のストア（今までのストア）。認証なし＝**絶対に公開しない**。`oxigraph-data` volume（今のボリュームそのまま）。網 `data` |
| oxigraph-outer（コンテナ `asterism_prod_oxigraph_outer`） | 7878 | **なし** | 外側のストア（公開済みの写しを置く新しいストア。作られるまでは空）。`oxigraph-outer-data` volume。網 `outer`（内部・api だけが載る） |
| oxigraph（コンテナ `asterism_prod_oxigraph`） | 7878 | **なし** | 外側の読むだけの中継（nginx）。**今までの名前**。`/query` だけを返し、api の戸口へ流す（Oxigraph ではない）。網 `relay`（api へ）・`reader`（外の MCP が入る） |
| docling | 8090 | なし | PDF→構造の ML サイドカー（CPU torch・OCR オフ・同時1）。落ちても非PDFは無影響 |

ネットワーク 5 枚で **oxigraph/docling を公開面（caddy）から隔離**する: `web`＝caddy・api・demo-agent・authgate／`data`＝api・demo-agent・内側のストア・docling／`outer`（内部）＝api と外側のストア／`relay`（内部）＝api と中継／`reader`＝中継と、外から入る MCP（実際の名前は `asterism-prod_reader`）。
詳しくは [`proposal-confirmation-model.md`](proposal-confirmation-model.md)。

**api コンテナのプロセス**: api は、公開データの問い（SPARQL）を読む**子プロセス**（同じ Python・`-I` で起こす小さなスクリプト）を、最大 4 つ（外の呼び手用 2・中の呼び手用 2）持つ。最初の読みのときに起き、1 つ 約 40〜50 MB（4 つ全部で約 200 MB を api のメモリの見積りに足す）。環境は空で起こす（秘密は届かない）。api が落ちる・止まると子も終わる。起こせないときは api のプロセスの中で読み、`/health` の `sparql_reader` が `inline`。数・上限の時間の設定は ADR §14.1（`ASTERISM_OUTER_DOOR_PARSE_WORKERS`・`…_PARSE_TIMEOUT_S` ほか）。Docker のコンテナでの起動は、手元では未確認（Docker を起こして確かめていない。束ねた物と同じ形の Python では確かめた）。

## TLS / 認証モデル

- **TLS は env 駆動**（`infra/caddy/Caddyfile`）。`ASTERISM_DOMAIN` に**サーバ IP**を入れると
  その IP の自己署名証明書（DNS 不要・即起動・ブラウザ警告）、**FQDN**を入れ `ASTERISM_TLS_EMAIL`
  をメールにすると Let's Encrypt。自己署名→実証明書の切替は**env 2本のみ・ファイル編集不要**。
  Caddy グローバル `default_sni {$ASTERISM_DOMAIN}` が必須＝**IP アクセスは TLS が SNI を送らない**ため、
  これが無いとハンドシェイクが `internal error` で落ちる。
- **サイト全体をセッション Cookie ログインで保護**（Private 完結＝登録利用者のみ）。caddy が
  `forward_auth` で全リクエストを `authgate`（`infra/authgate/`・標準ライブラリのみの極小サービス）の
  `/__auth/verify` に問い合わせ、**HMAC 署名付き・期限付き・HttpOnly・Secure・SameSite=Lax Cookie**を検証。
  **なぜ Basic 認証でないか**：SPA＋自己署名では**ブラウザ native Basic が更新/ナビ毎に再プロンプト**する
  （資格情報を保持しない）。Cookie は全リクエスト（ページ・fetch・SSE）に自動で乗り、IP/自己署名でも
  どこからでも動く。`/__auth/*`（ログイン画面・verify・logout）のみ非ゲート。失敗時ディレイでブルートフォース緩和。
- **api は読み口も書き込み・設計ルートも `ASTERISM_API_TOKEN` で fail-closed**（`X-Asterism-Token` ヘッダ。鍵なしで答えるのは `/health`・`/describe`・`/outer/query` など許可リストの口だけ。ADR `proposal-confirmation-model.md` §15）。
  **caddy が「Cookie ゲートを通った＝認証済み」リクエストにこのトークンを `header_up` で注入**するので、
  ユーザーはトークンを UI に入れる必要がない（＝**ログイン1回が唯一の認証**）。トークンは caddy↔api の
  サーバ内共有秘密（`asterism.env`）でブラウザには出ない。`header_up` は SET なのでクライアント詐称も不可。
  Anthropic キーは別の `X-API-Key`（ユーザーが毎回持参・Ask/propose 用）。
- caddy が SPA・`/api`・`/demo` を**同一オリジン**で配るので、ブラウザ↔backend は CORS 不要。
- **store 境界**：内側の oxigraph は `data` 網のみ・外側の oxigraph は内部の網 `outer` のみ（api だけが載る）。外から入る MCP（Crucible が deploy する公開フロント・togomcp）は、網 `reader` の中継 `oxigraph`（`/query` だけ）から api の戸口（問いを読み・公開中の物だけに範囲を絞る）経由で外側を読む。内側へは届かない。

## シークレット / 設定（`asterism.env`）

`asterism.env`（gitignore・テンプレ = `asterism.env.example`）を **`env_file` でコンテナに注入**する。
**落とし穴**：新しい Compose は **env_file の値も `${}` 補間する**ので、値に `$` があると変数参照と誤解される
（`$`→`$$` でエスケープ）。必須：`ASTERISM_API_TOKEN`（**未設定なら api は起動を断る**。開発用の鍵 `local-dev` のままでも断る）・`ASTERISM_GATE_PASSWORD`
（ログインパスワード）・`ASTERISM_GATE_SECRET`（Cookie 署名 HMAC 鍵）。いずれも `openssl rand -hex 32` 等
**`$` を含まない値**にすればエスケープ不要。

## 永続データ（volumes）

| volume | 内容 |
|---|---|
| `oxigraph-data` | 内側のストア（昇格済みグラフ等。今までのボリュームを名前を変えずに載せる） |
| `oxigraph-outer-data` | 外側のストア（新しい。作られるまでは空） |
| `asterism-data` | `/data/sources`：registry・取り込み元・jobs.jsonl・append inbox |
| `caddy-data` / `caddy-config` | ACME 証明書 / ローカル CA（再起動で証明書を再取得しないため） |

### 消えた ID の控えの秘密（Step 5）

- 取り下げた・削除した ID を引いたときの案内（410）は、ID を**鍵つきのハッシュ**にして控える。鍵になる秘密は、データの根のフォルダのファイル `retired-id-secret`（サーバでは `/data/sources/retired-id-secret`＝`asterism-data` ボリュームの直下。`ASTERISM_DATA_ROOT` で場所を替えられる。`ASTERISM_RETIRED_ID_SECRET` で値だけ上書きもできる。32 バイト以上）。
- **この秘密は、ストア（`oxigraph-data`）と一緒に控える物**。ストアだけを戻して秘密を無くすと、削除した ID の案内は二度と引けない（ハッシュしか残していないため）。秘密を替える操作は P0 では用意していない（替えると、指紋の違う控えが `/health` の `retired_ids.other_fingerprint_runs` に数えられる）。
- ファイルが無いのに控えが在る場合は、新しい秘密を黙って作らず、この仕組みだけ止める（アプリは起きる。`/health` の `retired_ids.status` が `missing_with_runs`）。初回の起動（控えが 1 つも無い）は自動で作る（0600）。
- 外側のストア・単体の MCP・持ち帰りの束には、この秘密を渡さない（api のプロセスの中だけ）。
- データの根には、秘密のほかに `retired-unrecorded.json`（秘密が使えない間に、控えなしで外した操作の回数。`/health` の `retired_ids.unrecorded_operations`）も置く。再起動で 0 に戻らない。
- 取り下げ・削除・線を外す操作が、外側の更新（大きい版の写し）を待つ上限は `ASTERISM_OUTER_LOCK_WAIT_S`（任意・既定 120 秒）。超えると操作は 503 で失敗し、何も変わらない。

## 2 つのストアへ上げる手順（既存の本番機・初回だけ）

今のコンテナ `asterism_prod_oxigraph` が今のボリューム `oxigraph-data` を開いたまま、新しい `oxigraph-inner` が同じボリュームを開くと、同じ RocksDB を取り合う。**先に止める**。

```bash
docker compose --env-file asterism.env -f compose.prod.yaml down      # 止める（ボリュームは消えない。-v を付けない）
docker compose --env-file asterism.env -f compose.prod.yaml up -d --build
```

**上げる手順のコマンドは、どれも `--env-file asterism.env` を付けて打つ。** 付け忘れると、`up`・`build`・`config` は変数が足りず止まって何も変わらないが、**`ps`・`restart`・`stop`・`start`・`down` は付けなくても通る**（旧い形の上で付け忘れて `down` を打つと、caddy だけが止まる）。

- `oxigraph-inner` が今のボリュームを開き、api が起動時に内側の印を付ける。`oxigraph-outer`（外側）は新しいボリュームで空のまま起きる。`oxigraph`（今までの名前）は nginx の中継に替わる（Oxigraph ではない）
### Oxigraph の版の固定（上げる手順の最初に）

今までの compose は内側を `ghcr.io/oxigraph/oxigraph:latest` で動かしていた。`0.5.13`（2026-12-01 の最新の安定版）に固定する。**歯止め: 今の内側の版が `0.5.13` より新しければ、ここで止まる**（固定は版を下げる事になる。保存の形式が下がっても開けるかは未確認）。

1. 今の内側のコンテナで版を見る。**上げる前の旧い本番では、内側のコンテナの名前は `asterism_prod_oxigraph`**（上げた後は `asterism_prod_oxigraph_inner`）: `docker exec asterism_prod_oxigraph /usr/local/bin/oxigraph --version`（image に無ければ `docker ps --format '{{.Names}} {{.Image}}'` で名前と image を確かめ、同じ image で `docker run --rm <image> --version`）。
2. `0.5.13` 以下なら進んでよい（手元の実行では、0.5.9 で作ったストアを 0.5.13 が開けた・0.5.9 で開き直せた。本番の版が 0.5.9〜0.5.12 なら、ボリュームの**写し**で同じ事を 1 回確かめてから）。
3. `0.5.13` より新しければ**止まる**。次のどちらかを先に済ませる:
   - (a) ボリューム（`oxigraph-data`）の**写し**を取り、`0.5.13` の image で開けて読めるか確かめる（本番のボリュームで試さない）。
   - (b) 内側・外側・デスクトップの束ねの版をその新しい版へ**そろえる**: `OXIGRAPH_VERSION`（compose）と `bundle-backend.sh`・`build-outer-oxigraph.sh`・Dockerfile・`ci.yml` の版を直し、外側を組み直し、戸口の突き合わせの検査と確かめの検査を通す（[`oxigraph-upgrade.md`](oxigraph-upgrade.md)）。そろえ忘れは `test_every_oxigraph_version_is_the_same_everywhere` が落とす。

- **Oxigraph の版は固定**（`latest` をやめた）: 内側は `ghcr.io/oxigraph/oxigraph:0.5.13`・外側は自前の `infra/oxigraph-outer/Dockerfile`（Oxigraph 0.5.13 を **HTTP クライアントなし**で組む。SPARQL の `SERVICE`／`LOAD` で内側・api へ届かない）。api は `ASTERISM_OUTER_NET_POLICY=require` で起動し、起動のたびに外側が外へつなげないと確かめられたときだけ外側の口を開ける（確かめられなければ 503・`/health` の `outer_store` が `net_open`／`net_unknown`／`net_pending`）。上げる前に、サーバでは `docker compose --env-file asterism.env -f compose.prod.yaml build oxigraph-outer` を通す（**すべての compose コマンドに `--env-file asterism.env` が要る**: サービスごとに要る物だけを名指しで渡す作りになった）（手順と確かめ: [`oxigraph-upgrade.md`](oxigraph-upgrade.md)・[`proposal-confirmation-model.md`](proposal-confirmation-model.md) §16.8）。**確かめ済み（arm64 の手元の Docker で、この積みの先頭 `9542ae6b`）**: `--env-file` の手順での上げ替え・サービスごとの秘密の分離・確かめの受け口が api の外側の網の住所で届いて「つなげない」と判定される事・公式の物へ差し替えた直後から 503。**amd64 の本番機と、実データの規模では未確認**
- 外側（`oxigraph-outer`）は `--timeout-s 60` で起こす（`--union-default-graph` は付けない）。api は起動時に外側を内側から作る（出来た印が無ければ全部。裏で走り、画面は先に動く）。巨大なストアで時間が掛かるときは、上げる前に `asterism-outer rebuild`（`--inner-url`・`--outer-url`）で作っておける。`GET /api/outer/check` で食い違い・遅れ・漏れを見る（鍵が要る）。外側へ届かない間、取り下げ・削除・線を外す操作は失敗する（外が答え続けないため）
- 外に登録済みの MCP（Crucible の `asterism` など）は、**`data` 網から外し、`asterism-prod_reader` につなぎ直す**。向き先 `CSV2RDF_OXIGRAPH_URL=http://asterism_prod_oxigraph:7878` は今までの名前のまま（中継＝戸口）。外側が出来るまでは 503「準備中」を返す（空の答えは返さない）。`asterism_prod_oxigraph_inner` を向けたままにしない（内側の下書きが読めてしまう）。[`crucible-registration.md`](crucible-registration.md) 参照
- 未確認: 実際の本番機での手順の通し（この文書を書いた時点では手元の compose の構文と、今のボリュームを内側へ載せる定義までを確かめた）

## ビルド / デプロイ手順（x86_64 ホスト上で）

> **arch 注意**：本番の機械は amd64（api/docling は amd64 wheel〈CPU torch 等〉を焼く）。arm64 のノートでも、組めて動いた事は確かめた（2026-12-01・設計側の Docker の確かめ）が、本番の組みは amd64 の機械で行う。
> 本番機（asterism-prod = Ubuntu 22.04 / amd64）で直接 build & up する。

```bash
# 1. コードを本番機へ（公開リポジトリなので clone でよい）
git clone https://github.com/kumagallium/asterism.git
cd asterism && git checkout <この構成のブランチ/タグ>

# 2. シークレット生成（強乱数を自動充填し chmod 600 で asterism.env を作る）
#    引数 = clients が使うホスト（サーバ IP で自己署名／FQDN なら実証明書）。
#    ログインパスワードと API トークンが端末に表示されるので保存すること。
./scripts/init-secrets.sh 203.0.113.10
#    実証明書にする場合: ASTERISM_TLS_EMAIL=you@example.com ./scripts/init-secrets.sh asterism.example.com
#    （手で作る場合は cp asterism.env.example asterism.env して編集でも可）

# 3. 起動（docling のビルドはモデル DL 込みで初回数分かかる）
docker compose --env-file asterism.env -f compose.prod.yaml up -d --build

# 4. 確認（NAT ヘアピンを避け --resolve で自ホストを叩く）
#    ホスト名は必ず asterism.env の ASTERISM_DOMAIN と一致させる（理由は下の罠）。
docker compose --env-file asterism.env -f compose.prod.yaml ps
HOST=$(grep -oP '^ASTERISM_DOMAIN=\K.*' asterism.env)
curl -sk --resolve "$HOST:443:127.0.0.1" "https://$HOST/"   # -> 302 (/__auth/login へ)
```

### 更新デプロイ（2 回目以降）

```bash
cd ~/asterism
git pull --ff-only origin main
docker compose --env-file asterism.env -f compose.prod.yaml up -d --build   # 変更のない層はキャッシュで即終了
docker compose --env-file asterism.env -f compose.prod.yaml ps              # 全コンテナ Up を確認
docker logs --since 5m asterism_prod_api | grep -iE 'error|traceback' # 空なら健全
```

> **⚠️ 確認時の罠：`--resolve` のホスト名が `ASTERISM_DOMAIN` と違うと「壊れて見える」。**
> Caddy の site block は `ASTERISM_DOMAIN` 1 つ。別の名前（例：FQDN 運用中にサーバ IP）で
> 叩くと TLS SNI が site に一致せず、**全パスが `200` かつ `content-length: 0`** で返る
> （caddy のアクセスログは `"msg":"NOP"` / `"status":0`）。SPA も 404 も出ないので
> *デプロイでフロントが壊れた* ように見えるが、実際はホスト名違いなだけ。
> **健全な応答は未ログイン時 `302` → `location: /__auth/login`**（`/__auth/login` が `200`）。
> 迷ったら `docker logs asterism_prod_caddy | grep NOP` ── 出ていればホスト名違い。

### コンテナ内から直接叩く（API の切り分け）

authgate を経由せず api だけを確かめたいとき。**api の待受は `8080`**（`8000` ではない）。
`docker exec` は **`-i` を付けないと標準入力が渡らず**、heredoc が無反応で終わる。

```bash
docker exec -i asterism_prod_api python3 - <<'PY'
import os, json, urllib.request
req = urllib.request.Request("http://127.0.0.1:8080/api/datasets")
req.add_header("X-Asterism-Token", os.environ.get("ASTERISM_API_TOKEN", ""))
with urllib.request.urlopen(req, timeout=30) as r:
    print(r.status, len(json.loads(r.read()).get("datasets", [])), "datasets")
PY
```

## 検証（本番機で end-to-end）

1. ブラウザで `https://<ASTERISM_DOMAIN>/` → `/__auth/login` にリダイレクト →
   ログイン（authgate のセッション Cookie）→ UI 表示。
2. 設定で `ASTERISM_API_TOKEN` を入力 → CSV/JSON を設計→materialize→ingest→promote。
3. **PDF をアップロード → docling 変換 → 文まで構造化 → 引用**（PDF 経路の本番確認）。
4. Ask（Anthropic キー入力）で接地回答＋使用 SPARQL 開示。
5. `docker compose --env-file asterism.env -f compose.prod.yaml restart` 後もデータ（昇格済み・証明書）が残ること。

## プル型自動デプロイ（Dewy・api で PoC 稼働中）

**決定（2026-08-31）**: 上記の手動デプロイ（SSH → `git pull` → `compose build`）は、
**プル型の宣言的デプロイ**（[Dewy](https://github.com/linyows/dewy)・MIT・OSS）へ段階移行する。

- **なぜプル型か**: サーバへの inbound 経路（CI 用 SSH 鍵・deploy 鍵・webhook）を
  **1 つも増やさない**。通信はサーバ → GHCR への outbound pull のみ。CI が本番の鍵を
  持つ push 型の逆で、リリース権限は「レジストリに書ける人」に一元化される。
- **なぜ宣言的か**: 望ましい状態 = 「レジストリ上の最新 semver タグ」という宣言。
  サーバ側 agent（`dewy container`・systemd 常駐）が 30 秒間隔で収束させる。
  デプロイ手順書は「タグを push する」1 行になり、health ゲート付きゼロダウンタイム
  切替・drain・7 世代保持・数秒ロールバック（旧イメージへの前進 re-tag）が標準で付く。
- **供給側** = `.github/workflows/prod-api-release.yml`（`api-vX.Y.Z` タグ push →
  linux/amd64 ビルド → `ghcr.io/kumagallium/asterism-api` へ push・public で認証レス）。
- **サーバ側** = `infra/dewy/`（systemd unit と運用手順）。

**現状**: api 1 サービスで PoC が**実機稼働中**（既存 compose と並行・非破壊。
実証の全記録 = [`reports/dewy-pull-deploy-poc.md`](../reports/dewy-pull-deploy-poc.md)
＝検出→自動デプロイ→無断絶切替→digest 同一ロールバックまで実測済み）。
本節より上の手動手順は**残り 5 サービスの現行運用**として当面有効。
次段 = caddy upstream の切替（compose api の退役）→ demo-agent/docling への横展開 →
レジストリのさくらオブジェクトストレージ（S3 互換）代替の検討（`infra/dewy/README.md` §次段）。
なお TODO 節の「イメージのタグ固定」は、この経路では semver タグ運用として構造的に解消される。

## Private Crucible（次フェーズ）

製品が回ってから、**同一ホスト上で Crucible 自前 compose を隣接起動**（別プロダクトなので
本 compose に混ぜない）。共有 Docker 網で api と疎通し、deploy する公開フロントは
`/api/sparql` を読む。外部多者向けの【限定公開】Crucible は別ホスト（crucible-prod）へ。

## 既知の留意点 / TODO

- oxigraph/イメージは現状 `:latest`。本番は**タグ固定**が望ましい（追って pin）。
- 全 starrydata 数百万トリプルの一括取り込みは対話 ingest 向きでない（本番バッチ側）。
- authgate のセッション Cookie ログインは MVP。組織 SSO/forward-auth へ寄せる余地あり。
- root 実行（upload-api イメージのコメント参照）の非 root 化は別途。

## 外側のストアと読むだけの戸口（Step 4b）

- `oxigraph-outer`（外側の Oxigraph）は内部の網 `outer` にだけ在り、ホストのポートを持たない。届くのは api（写す役と戸口）だけ。
- 今までの名前 `oxigraph` は nginx の中継で、`/query` だけを api の戸口 `/outer/query` へ流す。外から入る MCP（Crucible に登録した物・togomcp）は、網 `reader` に載せ、`CSV2RDF_OXIGRAPH_URL=http://asterism_prod_oxigraph:7878` を向ける（内側の網 `data` には載せない）。
- 外側が出来るまで（既存のインスタンスを上げた最初の起動）、外側の口は 503「準備中」。進み具合は `GET /api/outer/check`、`/health` の `outer_store`（`building`→`ok`）。大きいストアは上げる前に `asterism-outer rebuild` で作っておける。
- **確かめていない**: Docker を走らせての `down`→`up`（今のボリュームを持つ作り物）。構文と引数は `api/tests/test_outer_launch.py` で固定した。
