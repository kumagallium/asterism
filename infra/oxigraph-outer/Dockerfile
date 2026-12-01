# 外側のストア用の Oxigraph — HTTP クライアントの機能なしで組む（P0 Step 4d・契約 §11.2）。
#
# 外側の Oxigraph は、SPARQL の SERVICE／LOAD で他のサーバ（内側のストア・api を含む）へ届いては
# ならない。Oxigraph 0.5.13 に、起動の引数でこれを止める設定は無い。既定で入る `http-client` の
# 機能を外して組むと、SERVICE は "not supported"・LOAD は "HTTP client is not available" になる。
# 通常の問い・更新・Graph Store・起動の引数（serve --location --bind --timeout-s）は公式の物と同じ
# なので、compose の `command:` はそのまま使える（ENTRYPOINT は公式の image と同じ形）。
#
# 多段: 組む段（rust）と、動かすだけの小さい段（distroless/cc）。版は固定（下の ARG）。
# 内側のストアは公式の image の版つきのタグ（ghcr.io/oxigraph/oxigraph:0.5.13）を使う。
# Oxigraph の版を上げるときは docs/architecture/oxigraph-upgrade.md の手順に従う
# （desktop/scripts/build-outer-oxigraph.sh の版と、内側のタグを同じ版にそろえる）。
#
# 組んだ物が本当に外へつなげないかは、api が起動のたびに実際の返事で確かめる
# （asterism.outer_netcheck）。確かめられなければ、外側の口は開かない。

# 基の image は digest まで固定（2026-12-01 に registry で確かめた値。上げるときは意識して更新する）
ARG RUST_IMAGE=rust:1.91-bookworm@sha256:c1e5f19e773b7878c3f7a805dd00a495e747acbdc76fb2337a4ebf0418896b33
ARG RUNTIME_IMAGE=gcr.io/distroless/cc-debian12@sha256:e5d81ddde149641e2a9ba55be4545bc125c67de07508b03ba4c22e6eb0ded5aa

FROM ${RUST_IMAGE} AS build
ARG OXIGRAPH_CLI_VERSION=0.5.13
# RocksDB の C++ と bindgen が clang を要る
RUN apt-get update \
    && apt-get install -y --no-install-recommends clang libclang-dev \
    && rm -rf /var/lib/apt/lists/*
RUN cargo install oxigraph-cli \
      --version "${OXIGRAPH_CLI_VERSION}" --locked \
      --no-default-features --features geosparql,rdf-12 \
      --root /out

FROM ${RUNTIME_IMAGE}
COPY --from=build /out/bin/oxigraph /usr/local/bin/oxigraph
ENTRYPOINT ["/usr/local/bin/oxigraph"]
CMD ["serve", "--location", "/data", "--bind", "0.0.0.0:7878"]
