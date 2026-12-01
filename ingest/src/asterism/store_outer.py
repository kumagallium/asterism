# ruff: noqa: E501, RUF001
"""外側のストアのクライアント（読むだけ）。

ADR ``docs/architecture/proposal-confirmation-model.md`` §3・§14。外側の部品の全部（単体の MCP・
togomcp・MCP フロントなど）が受け取れるのは、この型だけ（入口で守る）。書く口は持たない:
``SELECT``・``CONSTRUCT``・``ASK``・件数・``ping`` だけ。

2 つの作り方がある。

* **戸口越し**（外の部品・アプリ内の ``/mcp``・``/api/sparql``・``/describe``）: ``via_door(URL)``
  （HTTP）か ``over(転送の物)``（アプリの中）。問いは外側の戸口（``api`` の ``/outer/query``）へ渡り、
  戸口が読み範囲（公開中の版など）を決めて足す。**戸口は利用者の ``FROM``／``FROM NAMED`` を断る**ので、
  道具が自分で組み立てた ``FROM``（読み範囲をデータセット 1 つに絞るなど）は、問いの本文から外して
  「狭める引数」として渡す（範囲との積。広げられない）。
* **直に**（写す役だけ）: ``wrap``／``open``。外側の Oxigraph へ直に問う。外の部品には渡さない。

``InnerStore``・``OuterStoreWriter`` とは継承しない。中の ``OxigraphClient`` は外へ出さない。
"""

from __future__ import annotations

import json
import re
from typing import Any, Final, Protocol

import httpx

from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_role import ROLE_OUTER, ask_via_select, ensure_seal

#: 戸口（外側の読み口）へ送る、読み範囲を狭める引数の名前（api の ``outer_door`` と同じ）
NARROW_DEFAULT: Final[str] = "scope-default"
NARROW_NAMED: Final[str] = "scope-named"

CANONICAL_GRAPH_BASE: Final[str] = "https://kumagallium.github.io/asterism/graph/canonical/"


class OuterReadError(RuntimeError):
    """戸口が断った・外側が準備中・届かない。``status`` と ``code`` は戸口の返した決まった形。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    @property
    def not_ready(self) -> bool:
        return self.status == 503


class QueryTransport(Protocol):
    """外側の戸口への「問いを渡す」口。HTTP（外の部品）とアプリの中（``api``）の 2 つが満たす。"""

    async def query(
        self,
        text: str,
        *,
        narrow_default: list[str] | None = None,
        narrow_named: list[str] | None = None,
        ntriples: bool = False,
    ) -> tuple[str, str]:
        """``(本文, 内容の種類)`` を返す。断られた・準備中は :class:`OuterReadError`。"""
        ...

    async def aclose(self) -> None: ...


# ---------------------------------------------------------------------------
# 道具が組み立てた FROM を、問いの本文から外す（戸口は問いの FROM を断るので）

_FROM_AT = re.compile(r"(?<![\w:.\-])FROM(?![\w:\-])", re.IGNORECASE)
_FROM_IRI = re.compile(r"\s*(NAMED\b\s*)?<([^<>\"{}|^`\\\s]+)>", re.IGNORECASE)


def split_dataset_clauses(query: str) -> tuple[str, list[str] | None, list[str] | None]:
    """問いから ``FROM``／``FROM NAMED`` を外す。``(本文, 既定の一覧, 名前つきの一覧)``。

    どちらも無ければ ``(そのまま, None, None)``。**1 つでも在れば、SPARQL の決まりどおり、書いていない側は
    空**（``FROM`` だけなら名前つきは空・``FROM NAMED`` だけなら既定は空）。``<IRI>`` の形でない
    ``FROM`` が 1 つでも在れば、何も外さずそのまま返す（戸口が断る）。
    """
    from asterism.substrate import _scan_view  # 同じ読み方（コメント・文字列・IRI を空白にする）

    view = _scan_view(query)
    spans: list[tuple[int, int]] = []
    default: list[str] = []
    named: list[str] = []
    for m in _FROM_AT.finditer(view):
        im = _FROM_IRI.match(query, m.end())
        if im is None:
            return query, None, None
        (named if im.group(1) else default).append(im.group(2))
        spans.append((m.start(), im.end()))
    if not spans:
        return query, None, None
    out: list[str] = []
    pos = 0
    for a, b in spans:
        out.append(query[pos:a])
        pos = b
    out.append(query[pos:])
    return "".join(out), default, named


class HttpDoorTransport:
    """外の部品（単体の MCP・togomcp の中継）が、戸口へ HTTP で問う。

    ``base_url`` は、``/query`` を返す所（アプリの ``…/outer``、または compose の中継）。
    """

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 75.0,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=httpx.Timeout(timeout_s, connect=5.0)
        )
        self._owns = client is None

    async def aclose(self) -> None:
        if self._owns:
            await self._client.aclose()

    async def query(
        self,
        text: str,
        *,
        narrow_default: list[str] | None = None,
        narrow_named: list[str] | None = None,
        ntriples: bool = False,
    ) -> tuple[str, str]:
        data: dict[str, Any] = {"query": text}
        if narrow_default is not None:
            data[NARROW_DEFAULT] = narrow_default or [""]
        if narrow_named is not None:
            data[NARROW_NAMED] = narrow_named or [""]
        accept = (
            "application/n-triples" if ntriples else "application/sparql-results+json, text/turtle"
        )
        try:
            r = await self._client.post("/query", data=data, headers={"Accept": accept})
        except httpx.HTTPError as exc:
            raise OuterReadError(
                503, "outer_store.not_ready", "外側のストアに届きません（準備中かもしれません）"
            ) from exc
        if r.status_code != 200:
            code, message = "outer_door.error", "外側の戸口が断りました"
            try:
                detail = r.json()["detail"]
                code, message = str(detail["code"]), str(detail["message"])
            except (ValueError, KeyError, TypeError):
                pass
            raise OuterReadError(r.status_code, code, message)
        return r.text, r.headers.get("content-type", "")


class OuterStore:
    def __init__(
        self,
        client: OxigraphClient | None = None,
        *,
        transport: QueryTransport | None = None,
    ) -> None:
        if (client is None) == (transport is None):
            raise ValueError("client か transport のどちらか 1 つだけ")
        self.__client = client
        self.__transport = transport

    # -- 作り方 --------------------------------------------------------------------------------

    @classmethod
    def wrap(cls, client: OxigraphClient) -> OuterStore:
        """差し込まれたクライアントを外側として包む（直に問う）。**印は確かめない**（写す役・テスト）。"""
        return cls(client)

    @classmethod
    async def open(cls, url: str, *, config: OxigraphConfig | None = None) -> OuterStore:
        """URL から作り、外側の印を確かめる（**書かない**・直に問う・写す役だけが使う）。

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

    @classmethod
    def raw(cls, url: str) -> OuterStore:
        """URL の外側のストアへ直に問う（印は確かめない）。束の手元のストア（``asterism-agent serve``
        が起こす・戸口を持たない）専用。アプリの外側のストアには使わない（戸口越しで読む）。"""
        return cls(OxigraphClient(OxigraphConfig(base_url=url)))

    @classmethod
    def via_door(cls, url: str, *, client: httpx.AsyncClient | None = None) -> OuterStore:
        """外側の戸口（HTTP）越しに読む。外の部品はこれだけを使う。"""
        return cls(transport=HttpDoorTransport(url, client=client))

    @classmethod
    def over(cls, transport: QueryTransport) -> OuterStore:
        """差し込まれた転送の物（アプリの中の戸口など）越しに読む。"""
        return cls(transport=transport)

    @property
    def scoped(self) -> bool:
        """戸口越し（読み範囲を戸口が決める）か。``True`` のとき ``FROM`` は問いに書けない。"""
        return self.__transport is not None

    async def aclose(self) -> None:
        if self.__client is not None:
            await self.__client.aclose()
        if self.__transport is not None:
            await self.__transport.aclose()

    # -- 読む ----------------------------------------------------------------------------------

    async def ping(self) -> bool:
        if self.__client is not None:
            return await self.__client.ping()
        assert self.__transport is not None
        try:
            await self.__transport.query("ASK { ?s ?p ?o }")
        except OuterReadError:
            return False
        return True

    async def _via(self, query: str, *, ntriples: bool = False) -> str:
        assert self.__transport is not None
        text, default, named = split_dataset_clauses(query)
        body, _ctype = await self.__transport.query(
            text, narrow_default=default, narrow_named=named, ntriples=ntriples
        )
        return body

    async def sparql_select(self, query: str) -> dict[str, object]:
        if self.__client is not None:
            return await self.__client.sparql_select(query)
        body = await self._via(query)
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise OuterReadError(502, "outer_door.bad_body", "戸口の答えを読めません") from exc
        return data  # type: ignore[no-any-return]

    async def sparql_construct(self, query: str) -> str:
        if self.__client is not None:
            return await self.__client.sparql_construct(query)
        return await self._via(query)

    async def sparql_ask(self, query: str) -> bool:
        if self.__client is not None:
            return await ask_via_select(self.__client, query)
        data = await self.sparql_select(query)
        return bool(data.get("boolean", False))

    async def graph_triple_count(self, graph_iri: str) -> int:
        if self.__client is not None:
            return await self.__client.graph_triple_count(graph_iri)
        data = await self.sparql_select(
            "SELECT (COUNT(*) AS ?c) WHERE { GRAPH <" + graph_iri + "> { ?s ?p ?o } }"
        )
        results = data.get("results", {})
        bindings = results.get("bindings", []) if isinstance(results, dict) else []
        return int(bindings[0]["c"]["value"]) if bindings else 0

    # -- 読み範囲の一覧（戸口越しのときの、公開中の版の一覧） ------------------------------------

    async def scope_graphs(self) -> list[str]:
        """読み範囲の中の名前つきグラフの全部（``GRAPH ?g {}`` の全走査。戸口が範囲を決める）。"""
        data = await self.sparql_select("SELECT DISTINCT ?g WHERE { GRAPH ?g {} } ORDER BY ?g")
        results = data.get("results", {})
        bindings = results.get("bindings", []) if isinstance(results, dict) else []
        return [b["g"]["value"] for b in bindings if b.get("g", {}).get("type") == "uri"]

    async def canonical_graphs(self) -> list[str]:
        """公開中の版（と、ハブ・線）の名前。戸口越しでは、読み範囲の中の ``canonical/`` の物。"""
        return [g for g in await self.scope_graphs() if g.startswith(CANONICAL_GRAPH_BASE)]
