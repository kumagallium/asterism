# Oxigraph（デスクトップの束のストア用・HTTP クライアントなしの組み）— 第三者のライセンス

`desktop/scripts/build-outer-oxigraph.sh` が、crates.io の `oxigraph-cli` **0.5.13** の `.crate` を取得して
SHA-256 を確かめ、下のパッチを当てて、`--locked --no-default-features --features geosparql,rdf-12` で組んだ物。
アプリの束では、内側のストア（`Contents/Resources/backend/oxigraph`）と外側のストア
（`Contents/Resources/backend/oxigraph-outer`）の両方が、この同じ 1 本。

- Oxigraph 本体: **MIT OR Apache-2.0**（`LICENSE-MIT`・`LICENSE-APACHE`＝同じ版の上流の写し）。
  ソースは <https://github.com/oxigraph/oxigraph>（タグ `v0.5.13`）。
- **改変している**（Asterism による変更）: [`access-token.patch`](access-token.patch) を当てて組む。変えたファイルは
  `src/access_token.rs`（新規）・`src/cli.rs`（版の行）・`src/main.rs`（サーバを包む所）の 3 つ。
  環境変数 `ASTERISM_OXIGRAPH_ACCESS_TOKEN` が在れば、全部の要求に `Authorization: Bearer <その値>` を求める
  （無ければ 401。環境変数が無ければ上流と同じ動き）。`--version` は `oxigraph 0.5.13+asterism.1`。
  変更の許諾は上流と同じ **Apache-2.0 OR MIT**（パッチの冒頭にも書いてある）。パッチは、束の許諾の置き場にも写す。
- `oxrocksdb-sys` が C/C++ のソースを同梱して組み込む: RocksDB（**Apache-2.0 OR GPL-2.0-only** の二重
  ライセンス。ここでは **Apache-2.0** を選ぶ）・LevelDB 由来の部分（BSD-3-Clause）・LZ4（ライブラリ部分は
  BSD-2-Clause）。これらは cargo のライセンス欄には出ないので、下の一覧に別に書く。
- Rust の依存（下の表）: 版は `oxigraph-cli` 0.5.13 の `Cargo.lock`（`--locked`）で固定。

## 依存の一覧（`cargo tree -e normal` の出力から作った。組んだ構成で実際に入る物）

作り直し方: 組む元のソース（`oxigraph-cli` 0.5.13 の `.crate` を展開した物。パッチは依存を足さない）の
フォルダで `cargo tree --offline --locked --no-default-features --features geosparql,rdf-12 -e normal --prefix none --format "{p}|{l}"`。
Oxigraph の版を上げるときは、この表も作り直す（`docs/architecture/oxigraph-upgrade.md`）。

| crate | 版 | ライセンス（Cargo.toml の宣言） |
|---|---|---|
| adler2 | 2.0.1 | 0BSD OR MIT OR Apache-2.0 |
| aho-corasick | 1.1.5 | Unlicense OR MIT |
| allocator-api2 | 0.2.21 | MIT OR Apache-2.0 |
| anstream | 1.0.0 | MIT OR Apache-2.0 |
| anstyle | 1.0.14 | MIT OR Apache-2.0 |
| anstyle-parse | 1.0.0 | MIT OR Apache-2.0 |
| anstyle-query | 1.1.5 | MIT OR Apache-2.0 |
| anyhow | 1.0.104 | MIT OR Apache-2.0 |
| approx | 0.5.1 | Apache-2.0 |
| block-buffer | 0.12.1 | MIT OR Apache-2.0 |
| byteorder | 1.5.0 | Unlicense OR MIT |
| bytes | 1.12.1 | MIT |
| cfg-if | 1.0.5 | MIT OR Apache-2.0 |
| clap | 4.6.7 | MIT OR Apache-2.0 |
| clap_builder | 4.6.7 | MIT OR Apache-2.0 |
| clap_derive | 4.6.7 (proc-macro) | MIT OR Apache-2.0 |
| clap_lex | 1.1.1 | MIT OR Apache-2.0 |
| colorchoice | 1.0.5 | MIT OR Apache-2.0 |
| const-oid | 0.10.2 | Apache-2.0 OR MIT |
| cpufeatures | 0.3.1 | MIT OR Apache-2.0 |
| crc32fast | 1.5.3 | MIT OR Apache-2.0 |
| crossbeam-deque | 0.8.8 | MIT OR Apache-2.0 |
| crossbeam-epoch | 0.9.21 | MIT OR Apache-2.0 |
| crossbeam-utils | 0.8.23 | MIT OR Apache-2.0 |
| crypto-common | 0.2.2 | MIT OR Apache-2.0 |
| dashmap | 6.2.1 | MIT |
| digest | 0.11.3 | MIT OR Apache-2.0 |
| displaydoc | 0.2.7 (proc-macro) | MIT OR Apache-2.0 |
| earcutr | 0.4.3 | ISC |
| either | 1.19.0 | MIT OR Apache-2.0 |
| equivalent | 1.0.3 | Apache-2.0 OR MIT |
| flate2 | 1.1.10 | MIT OR Apache-2.0 |
| float_next_after | 1.0.0 | MIT |
| foldhash | 0.2.0 | Zlib |
| form_urlencoded | 1.2.2 | MIT OR Apache-2.0 |
| geo | 0.31.0 | MIT OR Apache-2.0 |
| geo-traits | 0.3.0 | MIT OR Apache-2.0 |
| geo-types | 0.7.20 | MIT OR Apache-2.0 |
| geographiclib-rs | 0.2.7 | MIT |
| geojson | 1.0.0 | MIT/Apache-2.0 |
| getrandom | 0.3.4 | MIT OR Apache-2.0 |
| hash32 | 0.3.1 | MIT OR Apache-2.0 |
| hashbrown | 0.14.5 | MIT OR Apache-2.0 |
| hashbrown | 0.16.1 | MIT OR Apache-2.0 |
| heapless | 0.8.0 | MIT OR Apache-2.0 |
| heck | 0.5.0 | MIT OR Apache-2.0 |
| hex | 0.4.3 | MIT OR Apache-2.0 |
| http | 1.5.0 | MIT OR Apache-2.0 |
| httparse | 1.10.1 | MIT OR Apache-2.0 |
| hybrid-array | 0.4.15 | MIT OR Apache-2.0 |
| i_float | 1.15.0 | MIT |
| i_key_sort | 0.6.0 | MIT |
| i_overlay | 4.0.7 | MIT |
| i_shape | 1.14.0 | MIT |
| i_tree | 0.16.0 | MIT |
| icu_collections | 2.4.0 | Unicode-3.0 |
| icu_locale_core | 2.4.0 | Unicode-3.0 |
| icu_normalizer | 2.4.0 | Unicode-3.0 |
| icu_normalizer_data | 2.4.0 | Unicode-3.0 |
| icu_properties | 2.4.0 | Unicode-3.0 |
| icu_properties_data | 2.4.0 | Unicode-3.0 |
| icu_provider | 2.4.0 | Unicode-3.0 |
| idna | 1.1.0 | MIT OR Apache-2.0 |
| idna_adapter | 1.2.2 | Apache-2.0 OR MIT |
| is_terminal_polyfill | 1.70.2 | MIT OR Apache-2.0 |
| itertools | 0.11.0 | MIT OR Apache-2.0 |
| itoa | 1.0.18 | MIT OR Apache-2.0 |
| json-event-parser | 0.2.3 | MIT OR Apache-2.0 |
| libc | 0.2.191 | MIT OR Apache-2.0 |
| libm | 0.2.16 | MIT |
| litemap | 0.8.3 | Unicode-3.0 |
| lock_api | 0.4.14 | MIT OR Apache-2.0 |
| log | 0.4.34 | MIT OR Apache-2.0 |
| md-5 | 0.11.0 | MIT OR Apache-2.0 |
| memchr | 2.8.3 | Unlicense OR MIT |
| miniz_oxide | 0.9.1 | MIT OR Zlib OR Apache-2.0 |
| num-traits | 0.2.19 | MIT OR Apache-2.0 |
| once_cell | 1.21.4 | MIT OR Apache-2.0 |
| oxhttp | 0.3.3 | MIT OR Apache-2.0 |
| oxigraph | 0.5.13 | MIT OR Apache-2.0 |
| oxigraph-cli | 0.5.13 | MIT OR Apache-2.0 |
| oxilangtag | 0.1.6 | MIT |
| oxiri | 0.2.11 | MIT OR Apache-2.0 |
| oxjsonld | 0.2.7 | MIT OR Apache-2.0 |
| oxrdf | 0.3.5 | MIT OR Apache-2.0 |
| oxrdfio | 0.2.7 | MIT OR Apache-2.0 |
| oxrdfxml | 0.2.5 | MIT OR Apache-2.0 |
| oxrocksdb-sys | 0.5.13 | GPL-2.0-only OR Apache-2.0 |
| oxsdatatypes | 0.2.4 | MIT OR Apache-2.0 |
| oxttl | 0.2.5 | MIT OR Apache-2.0 |
| parking_lot_core | 0.9.12 | MIT OR Apache-2.0 |
| peg | 0.8.6 | MIT |
| peg-macros | 0.8.6 (proc-macro) | MIT |
| peg-runtime | 0.8.6 | MIT |
| percent-encoding | 2.3.2 | MIT OR Apache-2.0 |
| potential_utf | 0.1.6 | Unicode-3.0 |
| ppv-lite86 | 0.2.21 | MIT OR Apache-2.0 |
| proc-macro2 | 1.0.107 | MIT OR Apache-2.0 |
| quick-xml | 0.37.5 | MIT |
| quote | 1.0.47 | MIT OR Apache-2.0 |
| rand | 0.9.5 | MIT OR Apache-2.0 |
| rand_chacha | 0.9.0 | MIT OR Apache-2.0 |
| rand_core | 0.9.5 | MIT OR Apache-2.0 |
| rayon | 1.12.0 | MIT OR Apache-2.0 |
| rayon-core | 1.13.0 | MIT OR Apache-2.0 |
| regex | 1.13.1 | MIT OR Apache-2.0 |
| regex-automata | 0.4.18 | MIT OR Apache-2.0 |
| regex-syntax | 0.8.11 | MIT OR Apache-2.0 |
| robust | 1.2.0 | MIT OR Apache-2.0 |
| rstar | 0.12.2 | MIT OR Apache-2.0 |
| rustc-hash | 2.1.3 | Apache-2.0 OR MIT |
| ryu-js | 1.0.3 | Apache-2.0 OR BSL-1.0 |
| scopeguard | 1.2.0 | MIT OR Apache-2.0 |
| serde | 1.0.229 | MIT OR Apache-2.0 |
| serde_core | 1.0.229 | MIT OR Apache-2.0 |
| serde_derive | 1.0.229 (proc-macro) | MIT OR Apache-2.0 |
| serde_json | 1.0.154 | MIT OR Apache-2.0 |
| sha1 | 0.11.0 | MIT OR Apache-2.0 |
| sha2 | 0.11.1 | MIT OR Apache-2.0 |
| simd-adler32 | 0.3.10 | MIT |
| siphasher | 1.0.4 | MIT OR Apache-2.0 |
| smallvec | 1.16.3 | MIT OR Apache-2.0 |
| spade | 2.15.1 | MIT OR Apache-2.0 |
| sparesults | 0.3.5 | MIT OR Apache-2.0 |
| spareval | 0.2.9 | MIT OR Apache-2.0 |
| spargebra | 0.4.8 | MIT OR Apache-2.0 |
| spargeo | 0.5.7 | MIT OR Apache-2.0 |
| sparopt | 0.3.9 | MIT OR Apache-2.0 |
| stable_deref_trait | 1.2.1 | MIT OR Apache-2.0 |
| strsim | 0.11.1 | MIT |
| syn | 2.0.119 | MIT OR Apache-2.0 |
| syn | 3.0.9 | MIT OR Apache-2.0 |
| synstructure | 0.14.0 | MIT |
| thiserror | 1.0.69 | MIT OR Apache-2.0 |
| thiserror | 2.0.21 | MIT OR Apache-2.0 |
| thiserror-impl | 1.0.69 (proc-macro) | MIT OR Apache-2.0 |
| thiserror-impl | 2.0.21 (proc-macro) | MIT OR Apache-2.0 |
| tinystr | 0.8.5 | Unicode-3.0 |
| tinyvec | 1.13.3 | Zlib OR Apache-2.0 OR MIT |
| typenum | 1.20.1 | MIT OR Apache-2.0 |
| unicode-ident | 1.0.27 | (MIT OR Apache-2.0) AND Unicode-3.0 |
| url | 2.5.8 | MIT OR Apache-2.0 |
| utf8_iter | 1.0.4 | Apache-2.0 OR MIT |
| utf8parse | 0.2.2 | Apache-2.0 OR MIT |
| wkt | 0.14.0 | MIT OR Apache-2.0 |
| writeable | 0.6.4 | Unicode-3.0 |
| yoke | 0.8.4 | Unicode-3.0 |
| yoke-derive | 0.8.4 (proc-macro) | Unicode-3.0 |
| zerocopy | 0.8.63 | BSD-2-Clause OR Apache-2.0 OR MIT |
| zerofrom | 0.1.8 | Unicode-3.0 |
| zerofrom-derive | 0.1.8 (proc-macro) | Unicode-3.0 |
| zerotrie | 0.2.5 | Unicode-3.0 |
| zerovec | 0.11.9 | Unicode-3.0 |
| zerovec-derive | 0.11.7 (proc-macro) | Unicode-3.0 |
| zmij | 1.0.23 | MIT |
