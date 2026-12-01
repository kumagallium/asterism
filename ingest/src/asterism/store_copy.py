"""外側のストアへ書くクライアント（写す役だけが持つ）。

ADR ``docs/architecture/proposal-confirmation-model.md`` §3。外側へ書くのは、アプリ本体の
「写す役」だけ。開くと外側の印を確かめ、印が無くて空なら書く。

``InnerStore``・``OuterStore`` とは継承しない。中の ``OxigraphClient`` は外へ出さない。
"""

from __future__ import annotations

from pathlib import Path

from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_role import ROLE_OUTER, ensure_seal


class OuterStoreWriter:
    def __init__(self, client: OxigraphClient) -> None:
        self.__client = client
        client._outer_role = True  # 実行時の見張り（内側の書き込みの印）の対象外

    @classmethod
    def wrap(cls, client: OxigraphClient) -> OuterStoreWriter:
        """差し込まれたクライアントを包む。**印は確かめない**（テストだけの抜け道）。"""
        return cls(client)

    @classmethod
    async def open(cls, url: str, *, config: OxigraphConfig | None = None) -> OuterStoreWriter:
        """URL から作り、外側の印を確かめる（無くて空なら書く）。合わなければ閉じて失敗する。"""
        client = OxigraphClient(config or OxigraphConfig(base_url=url))
        try:
            await ensure_seal(client, ROLE_OUTER, write=True, label="外側のストア")
        except BaseException:
            await client.aclose()
            raise
        return cls(client)

    async def aclose(self) -> None:
        await self.__client.aclose()

    async def ping(self) -> bool:
        return await self.__client.ping()

    async def sparql_update(self, update: str) -> None:
        await self.__client.sparql_update(update)

    async def post_turtle(self, turtle_path: Path | str, graph_iri: str | None = None) -> int:
        return await self.__client.post_turtle(turtle_path, graph_iri)

    async def post_turtle_bytes(self, payload: bytes, graph_iri: str | None = None) -> int:
        return await self.__client.post_turtle_bytes(payload, graph_iri)
