"""外側のストアのクライアント（読むだけ）。

ADR ``docs/architecture/proposal-confirmation-model.md`` §3。外側の部品の全部（単体の MCP・
togomcp・MCP フロントなど）が受け取れるのは、この型だけ（入口で守る）。書く口は持たない:
``SELECT``・``CONSTRUCT``・``ASK``・件数・``ping`` だけ。

``InnerStore``・``OuterStoreWriter`` とは継承しない。中の ``OxigraphClient`` は外へ出さない。
"""

from __future__ import annotations

from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_role import ROLE_OUTER, ask_via_select, ensure_seal


class OuterStore:
    def __init__(self, client: OxigraphClient) -> None:
        self.__client = client

    @classmethod
    def wrap(cls, client: OxigraphClient) -> OuterStore:
        """差し込まれたクライアントを外側として包む。**印は確かめない**（テストだけの抜け道）。"""
        return cls(client)

    @classmethod
    async def open(cls, url: str, *, config: OxigraphConfig | None = None) -> OuterStore:
        """URL から作り、外側の印を確かめる（**書かない**）。

        印が無くて空のストア（写す役がまだ印を付けていない）は通す。データがあって印が無い・
        内側の印があるストアは、閉じて失敗する。
        """
        client = OxigraphClient(config or OxigraphConfig(base_url=url))
        try:
            await ensure_seal(client, ROLE_OUTER, write=False, label="外側のストア")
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

    async def sparql_construct(self, query: str) -> str:
        return await self.__client.sparql_construct(query)

    async def sparql_ask(self, query: str) -> bool:
        return await ask_via_select(self.__client, query)

    async def graph_triple_count(self, graph_iri: str) -> int:
        return await self.__client.graph_triple_count(graph_iri)
