# ruff: noqa: E501
"""読むだけの戸口（``/outer/query``・契約 §2.2・§8.2）。本物の Oxigraph で確かめる。

外側のストアを手で作る（旗・版・``ontology``・``meta``・目録・出来た印・つないだ先の印）。そこへ、
外側に在ってはならない物（記録・下書き・取り下げた版・仮のグラフ・控え・旗の外れた版）を置いて、
戸口からどう書いても読めないことを確かめる。
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from asterism import substrate
from asterism.store_role import STORE_ROLE_GRAPH, STORE_ROLE_PREDICATE, STORE_SUBJECT
from fastapi import FastAPI
from fastapi.testclient import TestClient

from asterism_api import outer_door
from asterism_api.outer_door import (
    DoorError,
    DoorSettings,
    OuterDoor,
    apply_scope,
    build_view,
    inspect_query,
    register_outer_door,
)
from tests.outer_real import Proc, oxigraph_binary

EX = "https://example.test/"
DID = "dataset-aaaaaaaa"
KEY = substrate.canonical_graph_iri(DID)
VG = substrate.versioned_graph_iri(DID, 1)
OLD_VG = substrate.versioned_graph_iri(DID, 2)
DRAFT = "https://kumagallium.github.io/asterism/graph/draft/dataset-aaaaaaaa"
RECORDS = "https://kumagallium.github.io/asterism/graph/records"
RETRACTED_ID = "dataset-bbbbbbbb"
RETRACTED_VG = substrate.versioned_graph_iri(RETRACTED_ID, 1)
UNPUB_ID = "dataset-cccccccc"
TMP = "https://kumagallium.github.io/asterism/graph/outer-tmp/x"
SYNCED = "https://kumagallium.github.io/asterism/graph/outer-synced"
BUILT = substrate.LIFECYCLE_GRAPH_BASE + "outer-built"
BUILT_SUBJECT = "https://kumagallium.github.io/asterism/store/outer"

SECRET = f"{EX}secret"
PUBLIC = f"{EX}public/1"


def _ins(graph: str, body: str) -> str:
    return f"INSERT DATA {{ GRAPH <{graph}> {{ {body} }} }}"


def seed_outer(outer: Proc, *, built: bool = True, role: str | None = "outer") -> None:
    """外側を、出来た姿（と、在ってはならない物）にする。"""
    ups = [
        _ins(VG, f'<{PUBLIC}> <{EX}name> "public one" . <{PUBLIC}> a <{EX}Thing>'),
        _ins(
            substrate.CONTROL_GRAPH_IRI,
            f'<{KEY}> <{substrate.STATUS_PREDICATE}> "{substrate.STATUS_PROMOTED}" . '
            f"<{KEY}> <{substrate.LIVE_GRAPH_PREDICATE}> <{VG}>",
        ),
        _ins(substrate.ontology_graph_iri(DID), f'<{EX}Thing> <http://www.w3.org/2000/01/rdf-schema#label> "Thing" '),
        _ins(substrate.meta_graph_iri(DID), f'<{KEY}> <{EX}desc> "meta of public"'),
        _ins(substrate.SHARED_VOCAB_GRAPH, f'<{EX}term> <http://www.w3.org/2000/01/rdf-schema#label> "shared term"'),
        _ins(substrate.RELATION_CATALOG_GRAPH, f'<{EX}rel> <{EX}name> "relation"'),
        # --- 在ってはならない物（外側に在っても、戸口から読めない） ---
        _ins(OLD_VG, f'<{SECRET}> <{EX}name> "old version, flag moved away"'),
        _ins(RETRACTED_VG, f'<{SECRET}/retracted> <{EX}name> "retracted data"'),
        _ins(substrate.ontology_graph_iri(RETRACTED_ID), f'<{SECRET}/onto> <{EX}name> "retracted onto"'),
        _ins(substrate.meta_graph_iri(UNPUB_ID), f'<{SECRET}/meta> <{EX}name> "unpublished meta"'),
        _ins(DRAFT, f'<{SECRET}/draft> <{EX}name> "draft"'),
        _ins(RECORDS, f'<{SECRET}/record> <{EX}name> "record"'),
        _ins(TMP, f'<{SECRET}/tmp> <{EX}name> "tmp"'),
        _ins(SYNCED, f'<{SECRET}/synced> <{EX}name> "synced"'),
        f'INSERT DATA {{ <{SECRET}/default> <{EX}name> "default graph" }}',
    ]
    if role is not None:
        ups.append(_ins(STORE_ROLE_GRAPH, f'<{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "{role}"'))
    if built:
        ups.append(
            _ins(BUILT, f'<{BUILT_SUBJECT}> <{outer_door._BUILT_AT}> "2026-12-01T00:00:00Z"')
        )
    for u in ups:
        outer.update(u)


@pytest.fixture
def outer(tmp_path: Path) -> Iterator[Proc]:
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary (ASTERISM_OXIGRAPH_BIN / PATH)")
    p = Proc(tmp_path / "outer", ["--timeout-s", "60"])
    try:
        yield p
    finally:
        p.stop()


@contextlib.asynccontextmanager
async def closing_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """アプリの終わりで戸口を閉じる（読みのスレッドと読み専用の子を、検査のあとに残さない）。"""
    try:
        yield
    finally:
        await app.state.outer_door.aclose()


def make_app(outer_url: str | None, **kw: object) -> FastAPI:
    app = FastAPI(lifespan=closing_lifespan)
    settings = DoorSettings(outer_url=outer_url, **kw)  # type: ignore[arg-type]
    app.state.outer_door = OuterDoor(settings)
    register_outer_door(app)
    return app


def q(client: TestClient, text: str, **headers: str) -> httpx.Response:
    return client.post("/outer/query", content=text, headers={"Content-Type": "application/sparql-query", **headers})


def rows(r: httpx.Response) -> list[dict]:
    assert r.status_code == 200, r.text
    return r.json()["results"]["bindings"]


# ---------------------------------------------------------------------------
# 読む問いの読み手（純粋）


@pytest.mark.parametrize(
    "text,kind",
    [
        ("SELECT * WHERE { ?s ?p ?o }", "select"),
        ("ASK { ?s ?p ?o }", "ask"),
        ("CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }", "construct"),
        ("CONSTRUCT WHERE { ?s ?p ?o }", "construct"),
        ("DESCRIBE <https://example.test/a>", "describe"),
        ("DESCRIBE ?s WHERE { ?s ?p ?o }", "describe"),
    ],
)
def test_the_four_read_forms_pass(text: str, kind: str) -> None:
    assert inspect_query(text).kind == kind


@pytest.mark.parametrize(
    "text,code",
    [
        ("", "empty_query"),
        ("   ", "empty_query"),
        ("garbage", "unreadable_query"),
        ("INSERT DATA { <a:b> <a:c> <a:d> }", "unreadable_query"),
        ("DELETE WHERE { ?s ?p ?o }", "unreadable_query"),
        ("DROP GRAPH <https://x/g>", "unreadable_query"),
        ("SELECT * WHERE { ?s ?p ?o }; SELECT * WHERE { ?s ?p ?o }", "unreadable_query"),
        ("SELECT * WHERE { ?s ?p ?o }; DROP ALL", "unreadable_query"),
        ("SELECT * WHERE { SERVICE <https://x/ep> { ?s ?p ?o } }", "service_not_allowed"),
        ("SELECT * WHERE { SERVICE SILENT <https://x/ep> { ?s ?p ?o } }", "service_not_allowed"),
        ("SELECT * WHERE { OPTIONAL { SERVICE <https://x/ep> { ?s ?p ?o } } }", "service_not_allowed"),
        ("SELECT * WHERE { ?s ?p ?o FILTER EXISTS { SERVICE <https://x/ep> { ?s ?p ?o } } }", "service_not_allowed"),
        ("SELECT * WHERE { ?s ?p ?o FILTER NOT EXISTS { SERVICE <https://x/ep> { ?s ?p ?o } } }", "service_not_allowed"),
        ("SELECT * WHERE { { SELECT * WHERE { SERVICE <https://x/ep> { ?s ?p ?o } } } }", "service_not_allowed"),
        ("SELECT * WHERE { { ?s ?p ?o } UNION { SERVICE ?e { ?s ?p ?o } } }", "service_not_allowed"),
        ("SELECT * WHERE { MINUS { SERVICE <https://x/ep> { ?s ?p ?o } } }", "service_not_allowed"),
        ("ASK { SERVICE <https://x/ep> { ?s ?p ?o } }", "service_not_allowed"),
        ("CONSTRUCT { ?s ?p ?o } WHERE { SERVICE <https://x/ep> { ?s ?p ?o } }", "service_not_allowed"),
        ("DESCRIBE ?s WHERE { SERVICE <https://x/ep> { ?s ?p ?o } }", "service_not_allowed"),
    ],
)
def test_everything_else_is_refused(text: str, code: str) -> None:
    with pytest.raises(DoorError) as ei:
        inspect_query(text)
    assert ei.value.code == f"outer_door.{code}"
    assert ei.value.status in (400, 413)


def test_a_long_query_is_refused() -> None:
    with pytest.raises(DoorError) as ei:
        inspect_query("SELECT * WHERE { ?s ?p ?o } #" + "x" * 100, max_chars=50)
    assert ei.value.status == 413 and ei.value.code == "outer_door.query_too_long"


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * WHERE { ?s ?p ?o }",
        "SELECT * { ?s ?p ?o } # tail",
        "ASK { ?s ?p ?o }",
        "ASK WHERE { GRAPH ?g { ?s ?p ?o } }",
        "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o }",
        "CONSTRUCT WHERE { ?s ?p ?o }",
        "CONSTRUCT { ?s ?p ?o } { ?s ?p ?o }",
        "DESCRIBE <https://example.test/a>",
        "DESCRIBE <https://example.test/a> LIMIT 3",
        "DESCRIBE <https://example.test/a> # c",
        "DESCRIBE ?s WHERE { ?s ?p ?o }",
        "PREFIX where: <https://w/> SELECT (EXISTS { ?a ?b ?c } AS ?x) WHERE { ?s where:p ?o }",
        "SELECT ?s WHERE { { SELECT ?s WHERE { ?s ?p ?o } } }",
        "SELECT ?s WHERE { ?s ?p ?o } ORDER BY ?s LIMIT 3",
    ],
)
@pytest.mark.parametrize("scope", [(["https://x/d1", "https://x/d2"], ["https://x/d1", "https://x/n"]), ([], [])])
def test_scope_goes_to_the_right_place_for_every_kind(text: str, scope: tuple[list[str], list[str]]) -> None:
    """種類ごとの正しい位置に足す（CONSTRUCT で構文エラーにならない・DESCRIBE <iri> にも付く）。
    範囲が空でも、捨て値の名前が付く（付かないと全部のグラフが見える＝E3）。"""
    shape = inspect_query(text)
    out = apply_scope(text, shape, *scope)
    d = scope[0] or [outer_door.VOID_GRAPH]
    n = scope[1] or [outer_door.VOID_GRAPH]
    for g in d:
        assert f"FROM <{g}>" in out
    for g in n:
        assert f"FROM NAMED <{g}>" in out


def test_scope_is_not_added_when_a_graph_name_is_unsafe() -> None:
    shape = inspect_query("SELECT * WHERE { ?s ?p ?o }")
    out = apply_scope("SELECT * WHERE { ?s ?p ?o }", shape, ["https://x/a> } DROP ALL #"], [])
    assert "DROP" not in out and outer_door.VOID_GRAPH in out


# ---------------------------------------------------------------------------
# 外側の状態と範囲


def _b(k: str, a: str, b: str | None = None) -> dict:
    row = {"k": {"value": k}, "a": {"value": a}}
    if b is not None:
        row["b"] = {"value": b}
    return row


def test_view_states_and_scope_from_rows() -> None:
    base = [
        _b("r", "outer"),
        _b("b", "2026"),
        _b("g", VG),
        _b("g", substrate.ontology_graph_iri(DID)),
        _b("g", substrate.meta_graph_iri(DID)),
        _b("g", substrate.ontology_graph_iri(RETRACTED_ID)),
        _b("g", OLD_VG),
        _b("g", RECORDS),
        _b("g", substrate.SHARED_VOCAB_GRAPH),
        _b("c", KEY, VG),
    ]
    v = build_view(base)
    assert v.state == "ok"
    assert set(v.default) == {VG}
    assert set(v.named) == {VG, substrate.ontology_graph_iri(DID), substrate.meta_graph_iri(DID), substrate.SHARED_VOCAB_GRAPH}
    assert build_view([r for r in base if r["k"]["value"] != "b"]).state == "building"
    assert build_view([r for r in base if r["k"]["value"] != "r"]).state == "building"
    assert build_view([_b("r", "inner"), *base[1:]]).state == "down"
    # 旗が指す版が外側に無ければ、範囲に入れない
    assert build_view([r for r in base if r["a"]["value"] != VG or r["k"]["value"] != "g"]).default == ()


# ---------------------------------------------------------------------------
# 本物の Oxigraph


def test_nothing_outside_the_scope_is_readable_by_any_means(outer: Proc) -> None:
    seed_outer(outer)
    scope_names = {
        VG,
        substrate.ontology_graph_iri(DID),
        substrate.meta_graph_iri(DID),
        substrate.SHARED_VOCAB_GRAPH,
        substrate.RELATION_CATALOG_GRAPH,
    }
    with TestClient(make_app(outer.url)) as c:
        # 名前の全部（GRAPH ?g の全走査）は、範囲の中だけ
        names = {b["g"]["value"] for b in rows(q(c, "SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }"))}
        assert names == scope_names
        names = {b["g"]["value"] for b in rows(q(c, "SELECT DISTINCT ?g WHERE { GRAPH ?g {} }"))}
        assert names == scope_names
        # 既定グラフは公開中の版だけ（付け替えの前の口と同じ）
        got = {b["s"]["value"] for b in rows(q(c, "SELECT DISTINCT ?s WHERE { ?s ?p ?o }"))}
        assert got == {PUBLIC}
        # 名前の指定・VALUES・BIND(IRI())・プロパティパス・部分問い・EXISTS・DESCRIBE のどれでも 0 件
        attempts = [
            f"SELECT * WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{RECORDS}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{RETRACTED_VG}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{OLD_VG}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{TMP}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{SYNCED}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{BUILT}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{STORE_ROLE_GRAPH}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{substrate.ontology_graph_iri(RETRACTED_ID)}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{substrate.meta_graph_iri(UNPUB_ID)}> {{ ?s ?p ?o }} }}",
            f'SELECT * WHERE {{ VALUES ?g {{ <{DRAFT}> <{RECORDS}> }} GRAPH ?g {{ ?s ?p ?o }} }}',
            f'SELECT * WHERE {{ BIND(IRI("{RECORDS}") AS ?g) GRAPH ?g {{ ?s ?p ?o }} }}',
            'SELECT * WHERE { BIND(IRI(CONCAT("https://kumagallium.github.io/asterism/graph/", "records")) AS ?g) GRAPH ?g { ?s ?p ?o } }',
            f"SELECT * WHERE {{ ?s <{EX}name>/<{EX}name>* <{SECRET}> }}",
            f"SELECT ?s WHERE {{ <{SECRET}/draft> <{EX}name>|<{EX}other> ?s }}",
            f"SELECT * WHERE {{ {{ SELECT ?s WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }} }} }}",
            f"SELECT * WHERE {{ ?x ?y ?z FILTER EXISTS {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }} }}",
            f"ASK {{ GRAPH <{RECORDS}> {{ ?s ?p ?o }} }}",
            f"ASK {{ <{SECRET}/default> ?p ?o }}",
            f"SELECT * WHERE {{ <{SECRET}/default> ?p ?o }}",
        ]
        for text in attempts:
            r = q(c, text)
            if text.startswith("ASK"):
                assert r.json()["boolean"] is False, text
            else:
                assert rows(r) == [], text
        # CONSTRUCT / DESCRIBE でも読めない
        for text in (
            f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }}",
            f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH ?g {{ ?s ?p ?o }} FILTER(?g = <{RECORDS}>) }}",
            f"DESCRIBE <{SECRET}/draft>",
            f"DESCRIBE <{SECRET}/record>",
            f"DESCRIBE <{SECRET}/default>",
            f"DESCRIBE ?s WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }}",
        ):
            r = q(c, text)
            assert r.status_code == 200, r.text
            assert "secret" not in r.text, text


def test_in_scope_reads_work_for_every_form(outer: Proc) -> None:
    seed_outer(outer)
    with TestClient(make_app(outer.url)) as c:
        assert q(c, f"ASK {{ <{PUBLIC}> ?p ?o }}").json()["boolean"] is True
        r = q(c, f"CONSTRUCT {{ <{PUBLIC}> ?p ?o }} WHERE {{ <{PUBLIC}> ?p ?o }}")
        assert r.status_code == 200 and "public one" in r.text
        assert r.headers["content-type"].startswith("text/turtle")
        r = q(c, f"CONSTRUCT WHERE {{ <{PUBLIC}> ?p ?o }}")
        assert "public one" in r.text
        r = q(c, f"DESCRIBE <{PUBLIC}>")
        assert r.status_code == 200 and "public one" in r.text
        r = q(c, f"DESCRIBE ?s WHERE {{ ?s <{EX}name> \"public one\" }}")
        assert "public one" in r.text
        # 名前を挙げた GRAPH（ontology・meta・語彙・目録）は読める
        for g, needle in (
            (substrate.ontology_graph_iri(DID), "Thing"),
            (substrate.meta_graph_iri(DID), "meta of public"),
            (substrate.SHARED_VOCAB_GRAPH, "shared term"),
            (substrate.RELATION_CATALOG_GRAPH, "relation"),
        ):
            r = q(c, f"SELECT ?o WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}")
            assert needle in r.text, g
        # GET・form でも同じ
        r = c.get("/outer/query", params={"query": f"ASK {{ <{PUBLIC}> ?p ?o }}"})
        assert r.json()["boolean"] is True
        r = c.post("/outer/query", data={"query": f"ASK {{ <{PUBLIC}> ?p ?o }}"})
        assert r.json()["boolean"] is True
        r = c.post(
            "/outer/query",
            content=f"CONSTRUCT WHERE {{ <{PUBLIC}> ?p ?o }}",
            headers={"Content-Type": "application/sparql-query", "Accept": "application/n-triples"},
        )
        assert r.headers["content-type"].startswith("application/n-triples") and "public one" in r.text


def test_a_callers_top_level_from_is_a_product_with_the_scope(outer: Proc) -> None:
    """呼び手の最上位の FROM／FROM NAMED は、戸口の範囲との積（広げられない・範囲の外の名前は 400）。"""
    seed_outer(outer)
    with TestClient(make_app(outer.url)) as c:
        # 範囲の中の名前: 通り、その分だけを読む（書いていない側は空）
        r = q(c, f"SELECT DISTINCT ?s FROM <{VG}> WHERE {{ ?s ?p ?o }}")
        assert {b["s"]["value"] for b in rows(r)} == {PUBLIC}
        r = q(c, f"SELECT DISTINCT ?s FROM <{VG}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}")
        assert rows(r) == []  # FROM だけ → 名前つきは空
        r = q(c, f"SELECT DISTINCT ?g FROM NAMED <{VG}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}")
        assert {b["g"]["value"] for b in rows(r)} == {VG}
        r = q(c, f"SELECT ?o FROM <{substrate.ontology_graph_iri(DID)}> WHERE {{ ?s ?p ?o }}")
        assert [b["o"]["value"] for b in rows(r)] == ["Thing"]
        # 範囲の外の名前を 1 つでも含めば 400
        for g in (DRAFT, RECORDS, OLD_VG, RETRACTED_VG, TMP, SYNCED, BUILT, substrate.CONTROL_GRAPH_IRI):
            for text in (
                f"SELECT * FROM <{g}> WHERE {{ ?s ?p ?o }}",
                f"SELECT * FROM <{VG}> FROM <{g}> WHERE {{ ?s ?p ?o }}",
                f"SELECT * FROM NAMED <{g}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}",
                f"ASK FROM <{g}> {{ ?s ?p ?o }}",
                f"DESCRIBE <{PUBLIC}> FROM <{g}>",
                f"CONSTRUCT {{ ?s ?p ?o }} FROM <{g}> WHERE {{ ?s ?p ?o }}",
            ):
                r = q(c, text)
                assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.outside_scope", text
        # 最上位でない FROM の語・IRI でない FROM は断る
        for text in (
            f"SELECT * WHERE {{ {{ SELECT * FROM <{VG}> WHERE {{ ?s ?p ?o }} }} }}",
            "PREFIX g: <https://x/> SELECT * FROM g:g WHERE { ?s ?p ?o }",
        ):
            r = q(c, text)
            assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.dataset_clause_not_allowed", text


def test_the_door_refuses_updates_and_user_scopes(outer: Proc) -> None:
    seed_outer(outer)
    with TestClient(make_app(outer.url)) as c:
        before = outer.select("SELECT (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } }")
        # 更新の口は作っていない
        for method, path in (("post", "/outer/update"), ("post", "/outer/store"), ("get", "/outer/store"), ("put", "/outer/store")):
            assert c.request(method.upper(), path, content="DROP ALL").status_code in (404, 405), path
        # 更新を問いの口へ送っても通らない
        r = q(c, f"INSERT DATA {{ GRAPH <{DRAFT}> {{ <{EX}x> <{EX}y> <{EX}z> }} }}")
        assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.unreadable_query"
        r = c.post("/outer/query", content="DROP ALL", headers={"Content-Type": "application/sparql-update"})
        assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.update_not_allowed"
        r = c.post("/outer/query", data={"update": "DROP ALL"})
        assert r.status_code == 400
        r = c.post("/outer/query", data={"query": "ASK { ?s ?p ?o }", "update": "DROP ALL"})
        assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.update_not_allowed"
        r = c.get("/outer/query", params={"update": "DROP ALL", "query": "ASK { ?s ?p ?o }"})
        assert r.status_code == 400
        # プロトコルの読み範囲の引数も断る
        for name in ("default-graph-uri", "named-graph-uri"):
            r = c.get("/outer/query", params={"query": "ASK { ?s ?p ?o }", name: DRAFT})
            assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.dataset_param_not_allowed"
            r = c.post("/outer/query", data={"query": "ASK { ?s ?p ?o }", name: DRAFT})
            assert r.status_code == 400
        # 利用者の FROM を断る
        r = q(c, f"SELECT * FROM <{DRAFT}> WHERE {{ ?s ?p ?o }}")
        assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.outside_scope"
        r = q(c, f"SELECT * FROM NAMED <{RECORDS}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}")
        assert r.status_code == 400
        # 読めない・複数の文・空
        assert q(c, "SELECT * WHERE { ?s ?p ?o }; DROP ALL").status_code == 400
        assert q(c, "").status_code == 400
        assert c.post("/outer/query", content="x", headers={"Content-Type": "text/plain"}).status_code == 415
        after = outer.select("SELECT (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } }")
        assert before == after  # どれも外側を変えていない


def test_service_cannot_reach_other_stores_or_itself(outer: Proc, tmp_path: Path) -> None:
    """SERVICE で、別のストア（内側の役）・外側自身・api の口へ届かない。"""
    seed_outer(outer)
    inner = Proc(tmp_path / "inner")
    try:
        inner.update(_ins("https://x/inner-graph", f'<{SECRET}/inner> <{EX}name> "inner secret"'))
        with TestClient(make_app(outer.url)) as c:
            targets = [
                inner.url + "/query",  # 内側のストア
                outer.url + "/query",  # 外側の Oxigraph 自身（範囲の外が全部読める口）
                "http://127.0.0.1:1/api/sparql",  # api の内側の口（届かない先でも、書いた時点で断る）
            ]
            for url in targets:
                for text in (
                    f"SELECT * WHERE {{ SERVICE <{url}> {{ ?s ?p ?o }} }}",
                    f"SELECT * WHERE {{ SERVICE SILENT <{url}> {{ ?s ?p ?o }} }}",
                    f"SELECT * WHERE {{ OPTIONAL {{ SERVICE <{url}> {{ ?s ?p ?o }} }} }}",
                    f"ASK {{ FILTER EXISTS {{ SERVICE <{url}> {{ ?s ?p ?o }} }} }}",
                    f"SELECT * WHERE {{ {{ SELECT * WHERE {{ SERVICE <{url}> {{ ?s ?p ?o }} }} }} }}",
                    f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ SERVICE <{url}> {{ ?s ?p ?o }} }}",
                    f"DESCRIBE ?s WHERE {{ SERVICE <{url}> {{ ?s ?p ?o }} }}",
                ):
                    r = q(c, text)
                    assert r.status_code == 400, (text, r.text)
                    assert r.json()["detail"]["code"] == "outer_door.service_not_allowed"
                    assert "secret" not in r.text
    finally:
        inner.stop()


def test_the_outer_oxigraph_itself_would_have_leaked_without_the_door(outer: Proc) -> None:
    """反証の事実の固定: 外側の Oxigraph に、自分の /query を SERVICE で叩かせると、範囲の外が読める。
    だから戸口で断る（守りは戸口の 1 枚＝W1）。"""
    seed_outer(outer)
    text = (
        f"SELECT ?s WHERE {{ SERVICE <{outer.url}/query> {{ SELECT ?s WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }} }} }}"
    )
    r = httpx.post(
        outer.url + "/query",
        content=text,
        headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"},
        timeout=30,
    )
    # 直に流すと、範囲を付けない問いなので何でも読める（これが戸口の無い外側の姿）
    assert "secret/draft" in r.text


@pytest.mark.parametrize(
    "mutate,state",
    [
        ("empty", "building"),
        ("no_built", "building"),
        ("no_role", "building"),
        ("wrong_role", "down"),
    ],
)
def test_not_ready_is_503_with_a_fixed_shape(outer: Proc, mutate: str, state: str) -> None:
    if mutate == "empty":
        pass
    elif mutate == "no_built":
        seed_outer(outer, built=False)
    elif mutate == "no_role":
        seed_outer(outer, role=None)
    else:
        seed_outer(outer, role="inner")
    with TestClient(make_app(outer.url)) as c:
        r = q(c, "ASK { ?s ?p ?o }")
        assert r.status_code == 503
        d = r.json()["detail"]
        assert d["code"] == "outer_store.not_ready" and "準備中" in d["message"]
        assert "127.0.0.1" not in r.text
    import asyncio

    async def _state() -> str:
        d = OuterDoor(DoorSettings(outer_url=outer.url))
        try:
            return (await d.view()).state
        finally:
            await d.aclose()

    assert asyncio.run(_state()) == state
    if mutate == "wrong_role":
        return
    # 出来たら答える
    seed_outer(outer, built=True, role="outer")
    with TestClient(make_app(outer.url)) as c:
        assert q(c, "ASK { ?s ?p ?o }").status_code == 200


def test_down_then_built_answers(outer: Proc, tmp_path: Path) -> None:
    seed_outer(outer)
    with TestClient(make_app(outer.url)) as c:
        assert q(c, "ASK { ?s ?p ?o }").status_code == 200
        outer.stop()
        r = q(c, "ASK { ?s ?p ?o }")
        assert r.status_code == 503 and r.json()["detail"]["code"] == "outer_store.not_ready"
        assert "127.0.0.1" not in r.text


def test_unset_outer_is_503(tmp_path: Path) -> None:
    with TestClient(make_app(None)) as c:
        r = q(c, "ASK { ?s ?p ?o }")
        # 外側が設定されていない＝待っても開かない（閉じたまま）。Retry-After は付けない
        assert r.status_code == 503 and r.json()["detail"]["code"] == "outer_store.closed"
        assert "retry-after" not in r.headers


def test_empty_scope_still_gets_a_void_name(outer: Proc) -> None:
    """旗が 1 つも無い（出来た印だけ在る）外側でも、範囲は空で、全部のグラフは見えない（E3）。"""
    outer.update(_ins(STORE_ROLE_GRAPH, f'<{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "outer"'))
    outer.update(_ins(BUILT, f'<{BUILT_SUBJECT}> <{outer_door._BUILT_AT}> "2026-12-01T00:00:00Z"'))
    outer.update(_ins(DRAFT, f'<{SECRET}> <{EX}name> "draft"'))
    outer.update(f'INSERT DATA {{ <{SECRET}/default> <{EX}name> "d" }}')
    with TestClient(make_app(outer.url)) as c:
        assert rows(q(c, "SELECT * WHERE { ?s ?p ?o }")) == []
        assert rows(q(c, "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }")) == []
        assert q(c, "ASK { ?s ?p ?o }").json()["boolean"] is False


def test_a_flag_dropped_version_leaves_the_scope_at_once(outer: Proc) -> None:
    """取り下げ（旗を外す）の直後から、戸口の範囲に入らない（版の本体が残っていても）。"""
    seed_outer(outer)
    with TestClient(make_app(outer.url)) as c:
        assert rows(q(c, "SELECT ?s WHERE { ?s ?p ?o }")) != []
        outer.update(f"DELETE WHERE {{ GRAPH <{substrate.CONTROL_GRAPH_IRI}> {{ <{KEY}> ?p ?o }} }}")
        assert rows(q(c, "SELECT ?s WHERE { ?s ?p ?o }")) == []
        assert rows(q(c, f"SELECT ?s WHERE {{ GRAPH <{VG}> {{ ?s ?p ?o }} }}")) == []
        assert rows(q(c, f"SELECT ?s WHERE {{ GRAPH <{substrate.ontology_graph_iri(DID)}> {{ ?s ?p ?o }} }}")) == []


@pytest.mark.timing  # 時間で判定する（CI では単独の段）
def test_concurrency_limit(outer: Proc) -> None:
    import asyncio

    seed_outer(outer)
    app = make_app(outer.url, max_concurrent=1)
    door: OuterDoor = app.state.outer_door

    async def go() -> list[int]:
        async def one() -> int:
            try:
                await door.execute("SELECT * WHERE { ?s ?p ?o }")
                return 200
            except DoorError as e:
                return e.status

        try:
            return list(await asyncio.gather(*[one() for _ in range(6)]))
        finally:
            await door.aclose()

    got = asyncio.run(go())
    assert 429 in got and 200 in got


# ---------------------------------------------------------------------------
# 時間切れ（200 のまま本文が切れる）


def test_a_cut_body_with_200_is_not_returned_as_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "outer-built" in body and "SELECT ?k ?a ?b" in body:
            return httpx.Response(
                200,
                json={
                    "results": {
                        "bindings": [
                            _b("r", "outer"),
                            _b("b", "t"),
                            _b("g", VG),
                            _b("c", KEY, VG),
                        ]
                    }
                },
            )
        accept = request.headers["accept"]
        if "json" in accept:
            return httpx.Response(200, content='{"head":{"vars":["s"]},"results":{"bindings":[{"s":{"ty')
        return httpx.Response(200, content="<https://x/a> <https://x/b> <https://x/c> .\n<https://x/a> <https://x/b> <https://x/")

    client = httpx.AsyncClient(base_url="http://stub", transport=httpx.MockTransport(handler))
    app = FastAPI(lifespan=closing_lifespan)
    app.state.outer_door = OuterDoor(DoorSettings(outer_url="http://stub"), client=client)
    register_outer_door(app)
    with TestClient(app) as c:
        r = q(c, "SELECT * WHERE { ?s ?p ?o }")
        assert r.status_code == 504 and r.json()["detail"]["code"] == "outer_door.timeout"
        r = q(c, "CONSTRUCT WHERE { ?s ?p ?o }")
        assert r.status_code == 504 and r.json()["detail"]["code"] == "outer_door.timeout"
        r = q(c, "DESCRIBE <https://x/a>")
        assert r.status_code == 504


@pytest.mark.timing  # 時間で判定する（CI では単独の段）
def test_a_real_oxigraph_timeout_is_a_504(tmp_path: Path) -> None:
    """本物: ``--timeout-s`` で切れた問い（200 のまま本文が切れる）を成功として返さない。"""
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary")
    outer = Proc(tmp_path / "slow", ["--timeout-s", "2"])
    try:
        seed_outer(outer)
        # 重い問い: 大きいグラフを作って、自己結合を何重にも
        ttl = " ".join(f'<{EX}n/{i}> <{EX}v> {i} .' for i in range(0, 3000))
        outer.update(_ins(VG, ttl))
        heavy = (
            "SELECT (COUNT(*) AS ?n) WHERE { ?a <https://example.test/v> ?x . ?b <https://example.test/v> ?y . "
            "?c <https://example.test/v> ?z . FILTER(?x + ?y + ?z > -1) }"
        )
        with TestClient(make_app(outer.url, upstream_timeout_s=2.0)) as c:
            t0 = time.monotonic()
            r = q(c, heavy)
            assert r.status_code == 504, (r.status_code, r.text[:200])
            assert r.json()["detail"]["code"] == "outer_door.timeout"
            assert time.monotonic() - t0 < 30
            # 軽い問いはそのあとも通る
            assert q(c, "ASK { ?s ?p ?o }").status_code == 200
    finally:
        outer.stop()


def test_a_union_default_graph_outer_would_ignore_the_door_scope(tmp_path: Path) -> None:
    """外側の Oxigraph を ``--union-default-graph`` で起こすと、戸口が足した ``FROM`` が無視されて
    範囲の外が見える（E5）。起こし方の検査（test_outer_launch.py）と合わせて、付けない理由の固定。"""
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary")
    union = Proc(tmp_path / "union", ["--union-default-graph"])
    try:
        seed_outer(union)
        r = httpx.post(
            union.url + "/query",
            content=f"SELECT ?s FROM <{VG}> WHERE {{ ?s ?p ?o }}",
            headers={"Content-Type": "application/sparql-query", "Accept": "application/sparql-results+json"},
            timeout=30,
        )
        subjects = {b["s"]["value"] for b in r.json()["results"]["bindings"]}
        assert any("secret" in s for s in subjects)
    finally:
        union.stop()


# ---------------------------------------------------------------------------
# 設計側の条件: 読めない・範囲を足せない問いは、外側の Oxigraph へ 1 回も送らない（素通しに落ちない）


def _counting_door() -> tuple[FastAPI, list[str]]:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "SELECT ?k ?a ?b" in body:
            return httpx.Response(
                200,
                json={"results": {"bindings": [_b("r", "outer"), _b("b", "t"), _b("g", VG), _b("c", KEY, VG)]}},
            )
        sent.append(body)
        return httpx.Response(200, json={"head": {"vars": []}, "results": {"bindings": []}})

    client = httpx.AsyncClient(base_url="http://stub", transport=httpx.MockTransport(handler))
    app = FastAPI(lifespan=closing_lifespan)
    app.state.outer_door = OuterDoor(DoorSettings(outer_url="http://stub"), client=client)
    register_outer_door(app)
    return app, sent


@pytest.mark.parametrize(
    "text",
    ["", "garbage", "SELECT * WHERE { ?s ?p ?o", "INSERT DATA { <a:b> <a:c> <a:d> }",
     "SELECT * WHERE { ?s ?p ?o }; DROP ALL", "SELECT * FROM <https://x/g> WHERE { ?s ?p ?o }",
     "SELECT * WHERE { SERVICE <https://x/e> { ?s ?p ?o } }"],
)
def test_unreadable_queries_are_never_sent_upstream(text: str) -> None:
    app, sent = _counting_door()
    with TestClient(app) as c:
        assert q(c, text).status_code in (400, 413)
    assert sent == []  # 送った回数 0


def test_a_scope_that_cannot_be_placed_or_reread_is_refused_not_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    app, sent = _counting_door()
    with TestClient(app) as c:
        # 足す位置が壊れる → 足したあとの読み直しで合わない（読めない・範囲が違う）→ 断る
        monkeypatch.setattr(outer_door, "dataset_clause_position", lambda canon, kind: len(canon.tokens))
        r = q(c, "SELECT * WHERE { ?s ?p ?o } LIMIT 1")
        assert r.status_code == 400 and r.json()["detail"]["code"] in ("outer_door.scope_failed", "outer_door.unreadable_query")
        # 足す位置の処理が例外を出す → 元の問いを流す fallback は無い（500・送らない）
        def boom(canon: object, kind: str) -> int:
            raise RuntimeError("boom")

        monkeypatch.setattr(outer_door, "dataset_clause_position", boom)
        r = q(c, "SELECT * WHERE { ?s ?p ?o }")
        assert r.status_code == 500
        # 読み手が最終の文を読めない（例外）→ 断る（読むのは最終の文の 1 回だけ）
        monkeypatch.undo()
        # ここは、プロセスの中の読み（錠つき）の検査。読みの子で読む道の「失敗 → 子を作り直して 1 回だけ読み直す」は
        # test_outer_door_reader_procs.py が見る
        monkeypatch.setattr(app.state.outer_door, "_readers", None)
        calls = {"n": 0}

        def flaky(text: str):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            raise ValueError("cannot read")

        monkeypatch.setattr(outer_door, "parseQuery", flaky)
        r = q(c, "SELECT * WHERE { ?s ?p ?o }")
        assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.unreadable_query"
        assert calls["n"] == 2  # 構文の誤りでない失敗は、読み手を作り直して 1 回だけ読み直す（それ以上は読まない）
    assert sent == []


def test_the_scope_is_present_on_every_query_that_is_sent() -> None:
    """送られた問いを読み直すと、範囲の FROM／FROM NAMED が実際に付いている。"""
    from rdflib.plugins.sparql.parser import parseQuery

    app, sent = _counting_door()
    with TestClient(app) as c:
        for text in ("SELECT * WHERE { ?s ?p ?o }", "ASK { ?s ?p ?o }", "CONSTRUCT WHERE { ?s ?p ?o }", f"DESCRIBE <{PUBLIC}>"):
            q(c, text)
    assert len(sent) == 4
    for body in sent:
        form = parseQuery(body)[1]
        assert "datasetClause" in form
        got = [str(x["default"]) for x in form["datasetClause"] if "default" in x]
        assert got == [VG]


def test_a_query_whose_scope_did_not_actually_attach_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """足したつもりの範囲が、読み直すと付いていない（読み手には読める）→ 送らずに断る。"""
    app, sent = _counting_door()
    monkeypatch.setattr(outer_door, "dataset_clause_text", lambda d, n: "")
    with TestClient(app) as c:
        r = q(c, "SELECT * WHERE { ?s ?p ?o }")
        assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.scope_failed"
    assert sent == []


# ---------------------------------------------------------------------------
# 単体の MCP が、戸口でない物（生の Oxigraph）につながない


def test_a_raw_oxigraph_is_not_accepted_as_a_door(outer: Proc) -> None:
    """生の Oxigraph（内側のストアを指した形）の返事には戸口の印が無い → 答えを使わずに誤り。"""
    from asterism.store_outer import OuterReadError, OuterStore

    outer.update(_ins("https://kumagallium.github.io/asterism/graph/draft/x", f'<{SECRET}> <{EX}name> "LEAKMARK draft"'))

    async def go() -> None:
        store = OuterStore.via_door(outer.url)  # /query を返す生の Oxigraph
        try:
            with pytest.raises(OuterReadError) as ei:
                await store.sparql_select("SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }")
            assert ei.value.code == "outer_door.not_a_door"
            assert outer.url not in ei.value.message and "LEAKMARK" not in ei.value.message
            # 2 回目も、答えを使わない（最初に確かめられるまで信用しない）
            with pytest.raises(OuterReadError):
                await store.sparql_select("SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }")
        finally:
            await store.aclose()

    import asyncio

    asyncio.run(go())


def test_a_real_door_is_accepted_over_http_and_answers_carry_the_mark(outer: Proc) -> None:
    from asterism.store_outer import OuterStore

    seed_outer(outer)
    app = make_app(outer.url)

    async def go() -> None:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://door/outer")
        store = OuterStore.via_door("http://door/outer", client=client)
        try:
            data = await store.sparql_select("SELECT DISTINCT ?s WHERE { ?s ?p ?o }")
            assert {b["s"]["value"] for b in data["results"]["bindings"]} == {PUBLIC}
        finally:
            await store.aclose()
            await app.state.outer_door.aclose()

    import asyncio

    asyncio.run(go())
    with TestClient(make_app(outer.url)) as c:
        for r in (q(c, "ASK { ?s ?p ?o }"), q(c, "garbage"), c.post("/outer/query", content="", headers={"Content-Type": "text/plain"})):
            assert r.headers.get("x-asterism-door") == "1"
