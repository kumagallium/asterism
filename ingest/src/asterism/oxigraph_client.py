"""Thin async HTTP client for Oxigraph SPARQL endpoint.

Used by the Phase 2 watcher / upload API:

- ``POST /store?default`` (or ``?graph=<URI>``) with ``Content-Type:
  text/turtle`` puts a Turtle payload into the default graph (or a named
  graph), per the SPARQL 1.1 Graph Store Protocol. We default to the *default
  graph* so that GRAPH-less SPARQL — the MIE example queries and the Phase 1
  smoke tests — see the data; passing a ``graph_iri`` opts into a named graph.
  Existing IRI-keyed triples are deduplicated by Oxigraph's set semantics so
  re-running the same ingest is safe (the only delta is a new
  ``sd:IngestionActivity``).
- ``ASK { ?s ?p ?o }`` is used for liveness.

Retries: Oxigraph itself is usually local, so failures are typically "server
not up yet". We do up to 3 retries with exponential backoff (200ms, 400ms,
800ms). If all retries fail we propagate the exception to the caller, which
is responsible for logging it into the jobs jsonl.
"""
from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlencode

import httpx

from asterism import loopback_auth

DEFAULT_TIMEOUT_S: Final[float] = 30.0
# A Graph Store ``POST /store`` for an ingest can carry a large Turtle payload
# (a sizable subset materializes to many MB). The default 30s write/read timeout
# is too short for those, so the store POST gets a much longer write/read budget
# (connect still uses the short default, so a down Oxigraph fails fast).
DEFAULT_STORE_TIMEOUT_S: Final[float] = 300.0
DEFAULT_RETRIES: Final[int] = 3
DEFAULT_BACKOFF_S: Final[float] = 0.2


@dataclass(frozen=True)
class OxigraphConfig:
    base_url: str = "http://localhost:7878"
    timeout_s: float = DEFAULT_TIMEOUT_S
    store_timeout_s: float = DEFAULT_STORE_TIMEOUT_S
    retries: int = DEFAULT_RETRIES
    backoff_s: float = DEFAULT_BACKOFF_S


class OxigraphClient:
    """Async client. Construct once per process and reuse the HTTPX pool."""

    def __init__(
        self,
        config: OxigraphConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config or OxigraphConfig()
        # Injectable client lets tests pass an httpx.MockTransport.
        # ``auth``: このプロセスが起こしたストア（loopback の子）へは、起動ごとの合言葉を付ける。
        # 宛先の出どころが登録と同じときだけ付く（asterism.loopback_auth）。差し込まれた
        # クライアントには付けない。
        self._client = client or httpx.AsyncClient(
            base_url=self.config.base_url,
            timeout=self.config.timeout_s,
            auth=loopback_auth.BearerAuth(),
            mounts=loopback_auth.DIRECT_MOUNTS,
        )
        self._owns_client = client is None
        #: 外側へ書くクライアント（外側へ書く型が立てる）。実行時の見張りの対象外
        self._outer_role = False

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> OxigraphClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def ping(self) -> bool:
        """Returns True if Oxigraph responds to a trivial ASK."""
        try:
            r = await self._client.post(
                "/query",
                content="ASK { ?s ?p ?o }",
                headers={
                    "Content-Type": "application/sparql-query",
                    "Accept": "application/sparql-results+json",
                },
            )
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def post_turtle(
        self, turtle_path: Path | str, graph_iri: str | None = None
    ) -> int:
        """POST a Turtle file and return bytes uploaded.

        ``graph_iri=None`` (the default) targets the default graph; a non-None
        value targets that named graph. Raises ``httpx.HTTPError`` after
        exhausting retries.
        """
        path = Path(turtle_path)
        payload = path.read_bytes()
        return await self.post_turtle_bytes(payload, graph_iri)

    def _watching(self) -> bool:
        return not self._outer_role and os.environ.get("ASTERISM_ASSERT_OUTER_MARKS") == "1"

    def _watch(self, targets: list[str]) -> None:
        """実行時の見張り（環境変数 ASTERISM_ASSERT_OUTER_MARKS=1 のときだけ）。外側へ写す小さい
        グラフへ、
        印の関数を通らずに書く製品の書き手を見つける。試験が直に流す書き込みは対象外。"""
        if self._outer_role or os.environ.get("ASTERISM_ASSERT_OUTER_MARKS") != "1":
            return
        import sys

        from asterism import outer_marks

        f = sys._getframe(2)
        skip = ("oxigraph_client.py", "store_inner.py", "store_copy.py", "store_outer.py")
        while f is not None and f.f_code.co_filename.endswith(skip):
            f = f.f_back  # type: ignore[assignment]
        if f is not None and "/tests/" in f.f_code.co_filename:
            return
        outer_marks.assert_marked(targets)

    async def post_turtle_bytes(
        self, payload: bytes, graph_iri: str | None = None
    ) -> int:
        if graph_iri is not None and self._watching():
            self._watch([graph_iri])
        # SPARQL 1.1 Graph Store Protocol indirect graph identification:
        # ``?default`` (a valueless flag) targets the default graph, while
        # ``?graph=<uri>`` targets a named graph.
        if graph_iri is None:
            url = "/store?default"
            params: dict[str, str] | None = None
        else:
            url = "/store"
            params = {"graph": graph_iri}
        last_exc: Exception | None = None
        for attempt in range(self.config.retries):
            try:
                r = await self._client.post(
                    url,
                    params=params,
                    content=payload,
                    headers={"Content-Type": "text/turtle; charset=utf-8"},
                    # Large ingest payloads need a generous write/read budget;
                    # keep connect/pool on the short default (fail fast if down).
                    timeout=httpx.Timeout(
                        self.config.timeout_s,
                        read=self.config.store_timeout_s,
                        write=self.config.store_timeout_s,
                    ),
                )
                # Oxigraph returns 200 (graph existed, triples merged) or
                # 201 (graph created). Treat both as success.
                if r.status_code in (200, 201, 204):
                    return len(payload)
                raise httpx.HTTPStatusError(
                    f"unexpected status {r.status_code}: {r.text[:200]}",
                    request=r.request,
                    response=r,
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.config.retries - 1:
                    await asyncio.sleep(self.config.backoff_s * (2**attempt))
        assert last_exc is not None
        raise last_exc

    async def sparql_select(self, query: str) -> dict[str, object]:
        """Run a SPARQL SELECT and return the parsed SPARQL-Results JSON.

        Raises ``httpx.HTTPStatusError`` if Oxigraph returns non-2xx.
        """
        r = await self._client.post(
            "/query",
            content=query,
            headers={
                "Content-Type": "application/sparql-query",
                "Accept": "application/sparql-results+json",
            },
        )
        r.raise_for_status()
        # mypy: ``r.json()`` is typed as Any; explicit cast keeps callers honest.
        return r.json()  # type: ignore[no-any-return]

    async def sparql_select_scoped(
        self,
        query: str,
        *,
        default_graphs: Sequence[str],
        named_graphs: Sequence[str],
    ) -> dict[str, object]:
        """Run a SELECT/ASK whose RDF dataset is fixed by the caller, not by the query.

        The graphs travel as SPARQL-protocol parameters (``default-graph-uri`` /
        ``named-graph-uri``) in a form body. Oxigraph gives them precedence over any
        ``FROM`` / ``FROM NAMED`` in the query text, and ``GRAPH`` ranges over the named
        ones only — so the read scope does not depend on how the query text is lexed.

        Both lists must be non-empty: a request with no dataset parameter would read
        every graph in the store, so an empty scope is refused here instead of sent
        (the caller names a non-existent graph for "nothing").
        """
        if not default_graphs or not named_graphs:
            raise ValueError("scoped read needs at least one default and one named graph")
        form: list[tuple[str, str]] = [("query", query)]
        form += [("default-graph-uri", g) for g in default_graphs]
        form += [("named-graph-uri", g) for g in named_graphs]
        r = await self._client.post(
            "/query",
            content=urlencode(form).encode("ascii"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/sparql-results+json",
            },
        )
        r.raise_for_status()
        return r.json()  # type: ignore[no-any-return]

    async def sparql_construct(self, query: str) -> str:
        """Run a SPARQL CONSTRUCT and return the graph serialized as Turtle.

        Same read-only ``/query`` endpoint as :meth:`sparql_select`; only the
        Accept header differs (Oxigraph serializes the result graph in the
        requested RDF format). Raises ``httpx.HTTPStatusError`` on non-2xx.
        """
        r = await self._client.post(
            "/query",
            content=query,
            headers={
                "Content-Type": "application/sparql-query",
                "Accept": "text/turtle",
            },
        )
        r.raise_for_status()
        return r.text

    async def sparql_update(self, update: str) -> None:
        """Run a SPARQL 1.1 Update (INSERT/DELETE/MOVE/DROP/...) against ``/update``.

        Internal write path — NOT the read-only ``/api/sparql`` relay. Used by the
        human-gated promote (MOVE) and the ingest clean-slate / retract (DROP).
        Graph-level updates on a large graph (a multi-million-triple draft DROP or
        a promote MOVE) can take far longer than the default 30s, so this uses the
        generous ``store_timeout_s`` read/write budget (connect stays short — a
        down Oxigraph fails fast). Raises ``httpx.HTTPStatusError`` on non-2xx.
        """
        if self._watching():  # 環境変数が無ければ、更新の文を走査しない（何も足さない）
            from asterism import outer_marks as _om

            self._watch(sorted(_om.update_targets(update)))
        r = await self._client.post(
            "/update",
            content=update,
            headers={"Content-Type": "application/sparql-update"},
            timeout=httpx.Timeout(
                self.config.timeout_s,
                read=self.config.store_timeout_s,
                write=self.config.store_timeout_s,
            ),
        )
        r.raise_for_status()

    async def graph_triple_count(self, graph_iri: str) -> int:
        """Return number of triples currently stored in ``graph_iri``."""
        query = (
            "SELECT (COUNT(*) AS ?c) WHERE { GRAPH <" + graph_iri + "> { ?s ?p ?o } }"
        )
        data = await self.sparql_select(query)
        results = data.get("results", {}) if isinstance(data, dict) else {}
        bindings = results.get("bindings", []) if isinstance(results, dict) else []
        if not bindings:
            return 0
        return int(bindings[0]["c"]["value"])
