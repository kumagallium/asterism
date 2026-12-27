"""内側のストアのクライアント（読む・書く）。

ADR ``docs/architecture/proposal-confirmation-model.md`` §3。今のストアのフォルダ・ボリュームを
そのまま指す。受け取れる部品: アプリ本体の内側の口・取り込み・記録・写す役（読む側）。

``OuterStore``・``OuterStoreWriter`` とは継承しない。中の ``OxigraphClient`` は外へ出さない。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_role import ROLE_INNER, ask_via_select, ensure_seal


class InnerStore:
    def __init__(self, client: OxigraphClient) -> None:
        # 直接作るのは ``wrap``（印を確かめない）と ``open``（確かめる）だけに任せる。
        self.__client = client

    @classmethod
    def wrap(cls, client: OxigraphClient) -> InnerStore:
        """差し込まれたクライアントを内側として包む。**印は確かめない**（テストだけの抜け道）。"""
        return cls(client)

    @classmethod
    async def open(cls, url: str, *, config: OxigraphConfig | None = None) -> InnerStore:
        """URL から作り、内側の印を確かめる（無ければ書く）。合わなければ閉じて失敗する。"""
        client = OxigraphClient(config or OxigraphConfig(base_url=url))
        try:
            await ensure_seal(client, ROLE_INNER, write=True, label="内側のストア")
        except BaseException:
            await client.aclose()
            raise
        return cls(client)

    async def aclose(self) -> None:
        await self.__client.aclose()

    async def ping(self) -> bool:
        return await self.__client.ping()

    async def sparql_select(self, query: str) -> dict[str, object]:
        return await self.__client.sparql_select(query)

    async def sparql_select_scoped(
        self, query: str, *, default_graphs: Sequence[str], named_graphs: Sequence[str]
    ) -> dict[str, object]:
        return await self.__client.sparql_select_scoped(
            query, default_graphs=default_graphs, named_graphs=named_graphs
        )

    async def sparql_construct(self, query: str) -> str:
        return await self.__client.sparql_construct(query)

    async def sparql_ask(self, query: str) -> bool:
        return await ask_via_select(self.__client, query)

    async def sparql_update(self, update: str) -> None:
        await self.__client.sparql_update(update)

    async def post_turtle(self, turtle_path: Path | str, graph_iri: str | None = None) -> int:
        return await self.__client.post_turtle(turtle_path, graph_iri)

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        return await self.__client.post_turtle_bytes(payload, graph_iri)

    async def graph_triple_count(self, graph_iri: str) -> int:
        return await self.__client.graph_triple_count(graph_iri)
