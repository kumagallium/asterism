"""読むだけの問いの範囲は、問いの文ではなく、ストアへ渡す引数で決まる。

* :func:`asterism.substrate.read_escape` が決める範囲（代役の読み手で）
* :class:`asterism.oxigraph_client.OxigraphClient` が、範囲を引数で送る形
* 本物の Oxigraph で、範囲の外のグラフが読めない事（``ASTERISM_OXIGRAPH_BIN`` が無ければ飛ばす）
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from asterism import substrate
from asterism.answer_tools import sparql_query
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from asterism.store_inner import InnerStore
from asterism.substrate import (
    CONTROL_GRAPH_IRI,
    STATUS_PREDICATE,
    STATUS_PROMOTED,
    VOID_READ_GRAPH,
    ReadScope,
    canonical_graph_iri,
    draft_graph_iri,
    read_escape,
    run_read_escape,
)

A = canonical_graph_iri("a")
B = canonical_graph_iri("b")
DRAFT = draft_graph_iri("d")


class _Fake:
    """公開中のグラフの一覧だけを答える読み手。範囲つきの口へ来た要求を覚える。"""

    def __init__(self, graphs: list[str], *, default_empty: bool | None = None) -> None:
        self.graphs = graphs
        self.default_empty = default_empty
        self.scoped: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
        self.plain: list[str] = []

    async def sparql_select(self, query: str) -> dict:
        if query == "ASK { ?s ?p ?o }" and self.default_empty is not None:
            return {"head": {}, "boolean": not self.default_empty}
        if CONTROL_GRAPH_IRI in query:
            return {
                "results": {"bindings": [{"g": {"type": "uri", "value": g}} for g in self.graphs]}
            }
        self.plain.append(query)
        return {"head": {"vars": []}, "results": {"bindings": []}}

    async def sparql_select_scoped(
        self, query: str, *, default_graphs: tuple[str, ...], named_graphs: tuple[str, ...]
    ) -> dict:
        self.scoped.append((query, tuple(default_graphs), tuple(named_graphs)))
        return {"head": {"vars": []}, "results": {"bindings": []}}


# --- 範囲を決める ---------------------------------------------------------------


async def test_the_scope_is_the_published_graphs_when_the_query_names_none() -> None:
    effective, scope = await read_escape(_Fake([A, B]), "SELECT ?s WHERE { ?s ?p ?o }")
    assert scope == ReadScope((A, B), (A, B))
    assert f"FROM <{A}>" in effective and f"FROM NAMED <{B}>" in effective


async def test_the_callers_from_becomes_the_scope_split_by_kind() -> None:
    q = f"SELECT ?s FROM <{A}> FROM NAMED <{B}> WHERE {{ ?s ?p ?o }}"
    effective, scope = await read_escape(_Fake([A, B]), q)
    assert effective == q
    assert scope == ReadScope((A,), (B,))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"<{A}> WHERE", (False, A)),
        (f"  \n NAMED\t<{A}>", (True, A)),
        (f"named<{A}>", (True, A)),
        (f"namedx <{A}>", None),
        ("ex:g WHERE", None),
        ("<> WHERE", None),
        ("<https://ex/a b>", None),
        ("<https://ex/unclosed", None),
        ("", None),
        (" " * 5000, None),
    ],
)
def test_from_target_reads_one_explicit_iri(text: str, expected: tuple[bool, str] | None) -> None:
    assert substrate._from_target("FROM" + text, 4) == expected


async def test_a_missing_kind_is_the_void_graph_never_an_absent_parameter() -> None:
    # FROM だけ・FROM NAMED だけの問いでも、両方の引数が必ず付く（付かない側は全部が見える）
    _, only_default = await read_escape(_Fake([A]), f"SELECT ?s FROM <{A}> WHERE {{ ?s ?p ?o }}")
    assert only_default == ReadScope((A,), (VOID_READ_GRAPH,))
    _, only_named = await read_escape(
        _Fake([A]), f"SELECT ?s FROM NAMED <{A}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}"
    )
    assert only_named == ReadScope((VOID_READ_GRAPH,), (A,))


async def test_a_caller_from_outside_the_readable_graphs_is_refused() -> None:
    with pytest.raises(ValueError, match="FROM/FROM NAMED may only reference"):
        await read_escape(_Fake([A]), f"SELECT ?s FROM NAMED <{DRAFT}> WHERE {{ ?s ?p ?o }}")


@pytest.mark.parametrize(
    "query",
    [
        "SELECT ?s WHERE { SERVICE <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        # 切り方がストアと同じと言い切れない形（``//`` の無い ``<…>``・行をまたぐ短い文字列）が
        # 在る問いは、文字列・コメントの中の語でも断る
        'SELECT ?s WHERE { ?s <urn:x:p> "in-service" }',
        "SELECT ?s WHERE { ?s ?p ?o FILTER(?a<?b&&?c>?d) } # service",
        "SELECT ?s WHERE { ?s ?p ?o FILTER(?a<?b)#>\n} # service",
        'SELECT ?s WHERE { ?s ?p "a\nservice" }',
        "SELECT ?s WHERE { ?s ?p ?o } # a\rSERVICE <http://127.0.0.1:1/q> { ?s ?p ?o }",
        "SELECT ?s WHERE { ?s ?p ?o FILTER(1<2)sErViCe<http://127.0.0.1:1/q>{ ?s ?p ?o } }",
        "SELECT ?s WHERE { ?s ?p trueSERVICE <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        "SELECT ?s WHERE { ?s ?p FALSEservice <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        "SELECT ?s WHERE { ?s ?p 1SERVICE <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        'SELECT ?s WHERE { ?s ?p "x"SERVICE <http://127.0.0.1:1/q> { ?s ?p ?o } }',
        "SELECT ?s WHERE { OPTIONAL{}SERVICESILENT <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        "SELECT ?s WHERE { \u017fERVICE <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        "SELECT ?s WHERE { SERV\u0130CE <http://127.0.0.1:1/q> { ?s ?p ?o } }",
        "SELECT ?s WHERE { SERV\u0131CE <http://127.0.0.1:1/q> { ?s ?p ?o } }",
    ],
)
async def test_a_run_the_store_may_read_as_service_is_refused(query: str) -> None:
    with pytest.raises(ValueError, match="SERVICE"):
        await read_escape(_Fake([A]), query)


@pytest.mark.parametrize(
    "query",
    [
        "PREFIX dcat: <http://www.w3.org/ns/dcat#> SELECT ?s WHERE { ?s a dcat:DataService }",
        "PREFIX dcat: <http://www.w3.org/ns/dcat#> SELECT ?s WHERE { ?s dcat:service ?o }",
        "PREFIX dcat: <http://www.w3.org/ns/dcat#> SELECT ?s WHERE { ?s dcat:accessService ?o }",
        "SELECT ?s WHERE { ?s <http://www.w3.org/ns/dcat#DataService> ?o }",
        "SELECT ?myService WHERE { ?myService ?p ?o }",
        # 値・コメント・IRI の中の語（切り方がストアと同じと言い切れる問い）
        'SELECT ?s WHERE { ?s ?p "customer service" }',
        "SELECT ?s WHERE { ?s ?p 'in-service' } # service",
        "SELECT ?s WHERE { ?s <https://example.org/service/1> ?o }",
        "SELECT ?s WHERE { ?s <http://schema.org/serviceType> ?o FILTER(?o < 3 && ?o > 1) }",
        'SELECT ?s WHERE { ?s ?p """a\nservice""" }',
    ],
)
async def test_names_and_values_that_contain_service_still_pass(query: str) -> None:
    # 名前の続きの「service」は、ストアも語として読まない（Oxigraph 0.5.13 で確かめた）
    _effective, scope = await read_escape(_Fake([A]), query)
    assert scope == ReadScope((A,), (A,))


async def test_nothing_published_and_an_empty_default_graph_is_the_void_scope() -> None:
    q = "SELECT ?s WHERE { ?s ?p ?o }"
    effective, scope = await read_escape(_Fake([], default_empty=True), q)
    assert effective == q
    assert scope == ReadScope((VOID_READ_GRAPH,), (VOID_READ_GRAPH,))


@pytest.mark.parametrize("default_empty", [False, None])
async def test_nothing_published_and_a_legacy_default_graph_reads_it_unscoped(
    default_empty: bool | None,
) -> None:
    # 空と確かめられないとき（移す前の古いストア・ASK に真偽を返さない読み手）は、今までどおり
    q = "SELECT ?s WHERE { ?s ?p ?o }"
    assert await read_escape(_Fake([], default_empty=default_empty), q) == (q, None)


@pytest.mark.parametrize(
    "query",
    [
        "ASKFROM <https://ex/g> { ?s ?p ?o }",
        "SELECT *FROM <https://ex/g> { ?s ?p ?o }",
        "SELECT ?s WHERE { ?s ?p trueGRAPH <https://ex/g> { ?s ?p ?o } }",
        'SELECT ?s WHERE { ?s <urn:x:p> "a graph" }',
        "SELECT ?s WHERE { ?s ?p ?o FILTER(?a<?b)#>\n} # from here",
    ],
)
async def test_the_legacy_default_graph_read_refuses_the_words_graph_and_from(query: str) -> None:
    # 範囲を引数で表せない読み方なので、語として読まれうる並びが在れば断る
    with pytest.raises(ValueError, match="FROM"):
        await read_escape(_Fake([], default_empty=False), query)


class _Plain:
    """範囲の引数を受けられない読み手（rdflib を使う代役と同じ形）。公開中のグラフは無い。"""

    async def sparql_select(self, query: str) -> dict:
        return {"results": {"bindings": []}}


async def test_a_reader_without_a_scoped_door_keeps_the_query_as_its_scope() -> None:
    q = 'SELECT ?s WHERE { ?s <https://ex/graph/wasDerivedFrom> "from a graph" }'
    assert await read_escape(_Plain(), q) == (q, None)
    with pytest.raises(ValueError, match="GRAPH patterns are disabled"):
        await read_escape(_Plain(), "SELECT ?s WHERE { GRAPH ?g { ?s ?p ?o } }")


@pytest.mark.parametrize(
    "q",
    [
        "PREFIX prov: <http://www.w3.org/ns/prov#> SELECT ?s WHERE { ?s prov:wasDerivedFrom ?o }",
        'SELECT ?s WHERE { ?s <https://ex/graph/1> "from a graph" } # from here',
    ],
)
async def test_the_legacy_default_graph_read_keeps_names_and_values(q: str) -> None:
    assert await read_escape(_Fake([], default_empty=False), q) == (q, None)


# --- 範囲つきで読む -------------------------------------------------------------


async def test_run_read_escape_sends_the_scope_to_a_reader_that_takes_one() -> None:
    fake = _Fake([A, B])
    effective, _ = await run_read_escape(fake, "SELECT ?s WHERE { ?s ?p ?o }")
    assert fake.scoped == [(effective, (A, B), (A, B))]
    assert fake.plain == []


async def test_the_legacy_default_graph_read_goes_through_the_plain_door() -> None:
    fake = _Fake([], default_empty=False)
    await run_read_escape(fake, "SELECT ?s WHERE { ?s ?p ?o }")
    assert fake.scoped == [] and fake.plain == ["SELECT ?s WHERE { ?s ?p ?o }"]


async def test_sparql_query_reads_through_the_scoped_door() -> None:
    fake = _Fake([A])
    out = await sparql_query("SELECT ?s WHERE { ?s ?p ?o }", fake)  # type: ignore[arg-type]
    assert [s[1:] for s in fake.scoped] == [((A,), (A,))]
    assert f"FROM <{A}>" in out["effective_query"]


async def test_the_declared_tools_the_shape_match_and_the_home_count_read_scoped() -> None:
    # どの呼び出し元も、素の口へ戻すと落ちる
    from asterism import shape_match, sky_view
    from asterism.query_tools import parse_query_tools, run_query_tool

    (tool,) = parse_query_tools(
        {"tools": [{"name": "t", "description": "d", "query": "SELECT ?s WHERE { ?s ?p ?o }"}]}
    )
    for call in (
        lambda c: run_query_tool(c, tool, {}),
        lambda c: shape_match._run_select(c, "SELECT ?s WHERE { ?s ?p ?o }"),
        lambda c: sky_view._count_triples(c),
    ):
        fake = _Fake([A])
        await call(fake)
        assert [s[1:] for s in fake.scoped] == [((A,), (A,))]
        assert fake.plain == []


async def test_the_outer_store_asked_directly_reads_scoped_and_the_door_does_not() -> None:
    # 束の手元のストア（直に問う作り方）は範囲を引数でも渡す。戸口越しは問いの文をそのまま渡す
    from asterism.store_outer import OuterStore

    direct = OuterStore.raw("http://127.0.0.1:1")
    try:
        assert callable(direct.sparql_select_scoped)
    finally:
        await direct.aclose()
    door = OuterStore.via_door("http://127.0.0.1:1")
    try:
        assert door.sparql_select_scoped is None
    finally:
        await door.aclose()


def test_the_real_inner_readers_take_a_scope() -> None:
    # 本物の内側の読み手が範囲つきの口を失うと、範囲は文の中の FROM だけに戻る
    assert callable(getattr(OxigraphClient, "sparql_select_scoped", None))
    assert callable(getattr(InnerStore, "sparql_select_scoped", None))


# --- 読み手が送る形 -------------------------------------------------------------


async def test_the_client_sends_the_scope_as_protocol_parameters_in_a_form_body() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["query_string"] = request.url.query
        seen["ctype"] = request.headers["content-type"]
        seen["form"] = parse_qsl(request.content.decode("ascii"))
        return httpx.Response(200, json={"head": {"vars": []}, "results": {"bindings": []}})

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    async with OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner) as client:
        await client.sparql_select_scoped(
            "SELECT ?s WHERE { ?s ?p ?o }", default_graphs=[A, B], named_graphs=[A]
        )
    assert seen["path"] == "/query" and seen["query_string"] == b""
    assert seen["ctype"] == "application/x-www-form-urlencoded"
    assert seen["form"] == [
        ("query", "SELECT ?s WHERE { ?s ?p ?o }"),
        ("default-graph-uri", A),
        ("default-graph-uri", B),
        ("named-graph-uri", A),
    ]


@pytest.mark.parametrize(("default", "named"), [([], [A]), ([A], []), ([], [])])
async def test_the_client_never_sends_a_scoped_read_without_both_kinds(
    default: list[str], named: list[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 呼ばれない
        raise AssertionError("an unscoped request reached the store")

    inner = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    async with OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner) as client:
        with pytest.raises(ValueError, match="at least one default and one named"):
            await client.sparql_select_scoped("ASK {}", default_graphs=default, named_graphs=named)


# --- 本物の Oxigraph ------------------------------------------------------------


def _oxigraph_binary() -> str | None:
    override = (os.environ.get("ASTERISM_OXIGRAPH_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else shutil.which(override)
    return shutil.which("oxigraph")


needs_oxigraph = pytest.mark.skipif(_oxigraph_binary() is None, reason="no oxigraph binary")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[OxigraphClient]:
    """公開中のグラフ 2 つ（a・b）と、未公開のグラフ 1 つを持つ、一時のストア。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [str(_oxigraph_binary()), "serve", "--location", str(tmp_path / "s"), "--bind", url[7:]],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = OxigraphClient(OxigraphConfig(base_url=url))
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                httpx.get(url + "/", timeout=0.5)
                break
            except httpx.HTTPError:
                assert time.monotonic() < deadline, "oxigraph did not start"
                time.sleep(0.1)
        await client.sparql_update(
            "INSERT DATA { "
            f'GRAPH <{A}> {{ <https://ex/a> <https://ex/p> "pub-a" . '
            f"<https://ex/a> <https://ex/k> <https://ex/j> }} "
            f'GRAPH <{B}> {{ <https://ex/j> <https://ex/p> "pub-b" }} '
            f'GRAPH <{DRAFT}> {{ <https://ex/d> <https://ex/p> "draft" }} '
            f"GRAPH <{CONTROL_GRAPH_IRI}> {{ "
            f'<{A}> <{STATUS_PREDICATE}> "{STATUS_PROMOTED}" . '
            f'<{B}> <{STATUS_PREDICATE}> "{STATUS_PROMOTED}" }} }}'
        )
        yield client
    finally:
        await client.aclose()
        proc.terminate()
        proc.wait(timeout=10)


def _values(out: dict) -> set[str]:
    return {cell["value"] for row in out["rows"] for cell in row.values() if cell}


@needs_oxigraph
async def test_real_store_reads_every_published_graph_and_joins_across_them(
    store: OxigraphClient,
) -> None:
    # 範囲の引数を複数並べても、全部が効く（1 つしか効かなければ、ここで落ちる）
    out = await sparql_query("SELECT ?o WHERE { ?s <https://ex/p> ?o }", store)
    assert _values(out) == {"pub-a", "pub-b"}
    joined = await sparql_query(
        "SELECT ?o WHERE { <https://ex/a> <https://ex/k> ?j . ?j <https://ex/p> ?o }", store
    )
    assert _values(joined) == {"pub-b"}
    named = await sparql_query("SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }", store)
    assert _values(named) == {A, B}


@needs_oxigraph
async def test_real_store_a_callers_from_narrows_the_read(store: OxigraphClient) -> None:
    out = await sparql_query(f"SELECT ?o FROM <{B}> WHERE {{ ?s <https://ex/p> ?o }}", store)
    assert _values(out) == {"pub-b"}


@needs_oxigraph
async def test_real_store_the_scope_parameters_outrank_the_query_text(
    store: OxigraphClient,
) -> None:
    # 問いの文が何を名指ししても、読めるのは引数で渡したグラフだけ（範囲づけの土台）
    for text in (
        f"SELECT ?o FROM <{DRAFT}> WHERE {{ ?s ?p ?o }}",
        f"SELECT ?o FROM NAMED <{DRAFT}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}",
        f"SELECT ?o WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }}",
        f"SELECT ?o WHERE {{ GRAPH <{CONTROL_GRAPH_IRI}> {{ ?s ?p ?o }} }}",
    ):
        raw = await store.sparql_select_scoped(text, default_graphs=[A], named_graphs=[A])
        got = {b["o"]["value"] for b in raw["results"]["bindings"]}  # type: ignore[index]
        expected = set() if "GRAPH <" in text else {"pub-a", "https://ex/j"}
        assert got == expected, text


@needs_oxigraph
@pytest.mark.parametrize(
    "text",
    [
        # 語の判定（``_glued_keyword_in``）が「語として読まれない」と置いている並び。ストアの版を
        # 上げて読み方が変わったら、ここが落ちる（構文エラーでなくなる）
        "PREFIX ex: <https://ex/> SELECT * WHERE { ?s ?p ex:SERVICE <https://ex/u> { ?a ?b ?c } }",
        "PREFIX ex: <https://ex/> SELECT * WHERE { ?s ?p ex:aSERVICE <https://ex/u> { ?a ?b ?c } }",
        "SELECT * WHERE { ?s ?p ?oSERVICE <https://ex/u> { ?a ?b ?c } }",
        'SELECT * WHERE { ?s ?p "x"@enSERVICE <https://ex/u> { ?a ?b ?c } }',
        "SELECT * WHERE { ?s ?p ?o . \\u0053ERVICE <https://ex/u> { ?a ?b ?c } }",
        "SELECT ?oFROM <https://ex/g> WHERE { ?s ?p ?o }",
        "SELECT * WHERE { ?s ?p ?oGRAPH <https://ex/g> { ?a ?b ?c } }",
        # ``//`` を含む ``<…>`` は、比較の式としては読めない（``_exact_view`` の前提）
        "SELECT * WHERE { ?s ?p ?o FILTER(?o <https://ex/u> 3) }",
    ],
)
async def test_real_store_the_runs_the_keyword_check_lets_through_are_syntax_errors(
    store: OxigraphClient, text: str
) -> None:
    with pytest.raises(httpx.HTTPStatusError) as err:
        await store.sparql_select_scoped(
            text, default_graphs=[VOID_READ_GRAPH], named_graphs=[VOID_READ_GRAPH]
        )
    assert err.value.response.status_code == 400


@needs_oxigraph
async def test_real_store_the_void_scope_reads_nothing(store: OxigraphClient) -> None:
    raw = await store.sparql_select_scoped(
        "SELECT ?o WHERE { { ?s ?p ?o } UNION { GRAPH ?g { ?s ?p ?o } } }",
        default_graphs=[VOID_READ_GRAPH],
        named_graphs=[VOID_READ_GRAPH],
    )
    assert raw["results"]["bindings"] == []  # type: ignore[index]


@needs_oxigraph
async def test_real_store_with_nothing_published_reads_nothing(store: OxigraphClient) -> None:
    await store.sparql_update(f"DROP GRAPH <{CONTROL_GRAPH_IRI}>")
    assert await substrate.canonical_graphs(store) == []
    out = await sparql_query("SELECT ?o WHERE { ?s ?p ?o }", store)
    assert out["rows"] == []
    with pytest.raises(ValueError, match="GRAPH patterns are disabled"):
        await sparql_query("SELECT ?o WHERE { GRAPH ?g { ?s ?p ?o } }", store)
