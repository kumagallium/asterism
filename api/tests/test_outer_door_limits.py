# ruff: noqa: E501, RUF001
"""戸口の読みの重さ・上限・FROM の位置・符号化できない文字・字句の決まりの名指しの検査。

* rdflib の読みはイベントループの外（専用のスレッド）で走る。最悪の入力の間も、別の軽い要求が待たされない
* 1 つの ``{}`` に文が数百本在る正当な問いが通る（スタックと再帰の上限を上げた専用のスレッド）
* 長さ・字句の数・括弧の深さの上限を超えた問いは、上流へ送らずに断る
* ``FROM`` は射影のあと・``WHERE``（か最初の群れ）の前だけ
* 孤立サロゲートは 400
* IRI・短い文字列・コメントの決まりを緩める変異が落ちる（字句の単体）
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from asterism.sparql_canon import CanonError, canonicalize
from fastapi import FastAPI

from asterism_api import outer_door
from asterism_api.outer_door import (
    DEFAULT_MAX_QUERY_CHARS,
    DoorError,
    DoorSettings,
    OuterDoor,
    apply_scope,
    inspect_query,
    register_outer_door,
)
from asterism_api.outer_routes import register_outer_routes
from tests.test_outer_door import KEY, VG, _b

EX = "https://example.test/"


def _door_app(**kw: object) -> tuple[FastAPI, list[str], httpx.AsyncClient]:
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
    app = FastAPI()
    app.state.outer_door = OuterDoor(DoorSettings(outer_url="http://stub", **kw), client=client)  # type: ignore[arg-type]
    register_outer_door(app)
    register_outer_routes(app, SimpleNamespace(expose_raw_sparql=True, registry_root=".", iri_base="https://x/"), write_auth=[])  # type: ignore[arg-type]

    @app.get("/light")
    async def light() -> dict[str, bool]:
        return {"ok": True}

    ac = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://door")
    return app, sent, ac


def _heavy(n: int) -> str:
    """同じ式を何重にも入れ子にした、rdflib にとって最悪に近い入力（n=9 で約 6 KB）。"""
    e = "?o"
    for i in range(n):
        e = f"IF(?o={i},{e},{e})"
    return f"SELECT * WHERE {{ ?s ?p ?o BIND({e} AS ?x) }}"


Q_HDR = {"Content-Type": "application/sparql-query"}


def test_the_default_length_limit_keeps_the_worst_read_near_two_seconds() -> None:
    assert DEFAULT_MAX_QUERY_CHARS == 8000
    n = 9
    q = _heavy(n)
    assert len(q) <= DEFAULT_MAX_QUERY_CHARS
    shape = inspect_query(q)
    t0 = time.perf_counter()
    apply_scope(q, shape, [VG], [VG])
    assert time.perf_counter() - t0 < 4.0  # 約 2 秒（余裕を見て 4 秒）。上限を倍にすると外れる


def test_a_heavy_read_does_not_block_other_requests() -> None:
    async def go() -> None:
        app, _sent, ac = _door_app()
        try:
            heavy = _heavy(9)
            tasks = [asyncio.create_task(ac.post("/outer/query", content=heavy, headers=Q_HDR)) for _ in range(2)]
            await asyncio.sleep(0.2)  # 読みが走り始めた
            worst = 0.0
            for _ in range(8):
                t0 = time.perf_counter()
                r = await ac.get("/light")
                worst = max(worst, time.perf_counter() - t0)
                assert r.status_code == 200
                await asyncio.sleep(0.1)
            assert worst < 0.3, worst  # 読みが同期で走ると、ここが秒単位で待たされる
            assert not all(t.done() for t in tasks)  # 読みの間に軽い要求が通った（読みはまだ終わっていない）
            await asyncio.gather(*tasks)
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())


def test_hundreds_of_statements_in_one_group_pass() -> None:
    q = "SELECT * WHERE { " + " ".join(f"?s <{EX}p{i}> ?o{i} ." for i in range(300)) + " }"
    assert len(q) <= DEFAULT_MAX_QUERY_CHARS * 2

    async def go() -> None:
        app, sent, ac = _door_app(max_query_chars=40_000)
        try:
            r = await ac.post("/outer/query", content=q, headers=Q_HDR)
            assert r.status_code == 200, r.text[:200]
            assert len(sent) == 1
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())


def test_queries_over_the_limits_are_refused_without_going_upstream() -> None:
    async def go() -> None:
        app, sent, ac = _door_app(max_tokens=60, max_depth=8)
        try:
            cases = {
                "too long": ("SELECT * WHERE { ?s ?p ?o } #" + "x" * (DEFAULT_MAX_QUERY_CHARS + 10), 413, "query_too_long"),
                "too many tokens": ("SELECT * WHERE { " + " ".join(f"?s ?p ?o{i} ." for i in range(30)) + " }", 400, "too_complex"),
                "too deep": ("SELECT * WHERE " + "{ " * 12 + "?s ?p ?o" + " }" * 12, 400, "too_complex"),
            }
            for name, (text, status, code) in cases.items():
                r = await ac.post("/outer/query", content=text, headers=Q_HDR)
                assert r.status_code == status and r.json()["detail"]["code"] == f"outer_door.{code}", name
            assert sent == []
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())


def test_the_parse_queue_is_bounded_and_answers_429() -> None:
    async def go() -> None:
        app, _sent, ac = _door_app(parse_workers=1, parse_queue=0)
        try:
            heavy = _heavy(9)
            rs = await asyncio.gather(*[ac.post("/outer/query", content=heavy, headers=Q_HDR) for _ in range(4)])
            codes = sorted(r.status_code for r in rs)
            assert 429 in codes and 200 in codes, codes
            assert all(r.json()["detail"]["code"] == "outer_door.busy" for r in rs if r.status_code == 429)
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())


# --- D2: FROM の位置 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * WHERE { ?s ?p ?o } FROM <https://x/g>",
        "SELECT * WHERE { ?s ?p ?o } ORDER BY ?s FROM <https://x/g>",
        "SELECT * WHERE { ?s ?p ?o } LIMIT 1 FROM NAMED <https://x/g>",
        "ASK { ?s ?p ?o } FROM <https://x/g>",
        "CONSTRUCT { ?s ?p ?o } WHERE { ?s ?p ?o } FROM <https://x/g>",
        "DESCRIBE <https://x/a> ORDER BY ?x FROM <https://x/g>",
        "DESCRIBE ?s WHERE { ?s ?p ?o } FROM <https://x/g>",
        "SELECT * WHERE { ?s ?p ?o } VALUES ?s { <https://x/a> } FROM <https://x/g>",
    ],
)
def test_from_after_the_body_is_refused(text: str) -> None:
    with pytest.raises(DoorError) as ei:
        inspect_query(text)
    assert ei.value.code == "outer_door.dataset_clause_not_allowed"


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * FROM <https://x/g> WHERE { ?s ?p ?o }",
        "SELECT * FROM <https://x/g> FROM NAMED <https://x/h> { ?s ?p ?o }",
        "ASK FROM <https://x/g> { ?s ?p ?o }",
        "CONSTRUCT { ?s ?p ?o } FROM <https://x/g> WHERE { ?s ?p ?o }",
        "CONSTRUCT FROM <https://x/g> WHERE { ?s ?p ?o }",
        "DESCRIBE <https://x/a> FROM <https://x/g>",
        "DESCRIBE <https://x/a> FROM <https://x/g> ORDER BY ?x",
        "DESCRIBE ?s FROM <https://x/g> WHERE { ?s ?p ?o }",
    ],
)
def test_from_in_the_grammatical_place_is_taken(text: str) -> None:
    shape = inspect_query(text)
    assert shape.user_default is not None or shape.user_named is not None


# --- D3: 符号化できない文字 ---------------------------------------------------------------------


def test_a_lone_surrogate_is_a_400_not_a_500() -> None:
    async def go() -> None:
        app, sent, ac = _door_app()
        try:
            raw = '{"query": "SELECT * WHERE { ?s ?p \\"\\ud800\\" }"}'
            r = await ac.post("/api/sparql", content=raw, headers={"Content-Type": "application/json"})
            assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.unsupported_syntax"
            assert sent == []
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())
    with pytest.raises(CanonError):
        canonicalize("SELECT * WHERE { ?s ?p \"\ud800\" }")


# --- D4: 字句の決まりを緩める変異が落ちる -------------------------------------------------------


def _kinds(text: str) -> list[tuple[str, str]]:
    return [(t.kind, t.text) for t in canonicalize(text).tokens if t.kind != "ws"]


def test_an_iri_cannot_contain_a_space_a_quote_or_braces() -> None:
    # 空白を含む「<…>」は IRI でなく、演算子の `<` と `>`
    k = _kinds("FILTER(?a < ?b && ?c > 1)")
    assert ("punct", "<") in k and not [x for x in k if x[0] == "iri"]
    # `"` を含む「<…>」は IRI でない（中の文字列が文字列として読まれる）
    k = _kinds('FILTER(?a<"x">1)')
    assert not [x for x in k if x[0] == "iri"] and [x for x in k if x[0] == "str"] == [("str", '"x"')]
    # `{`・`}` を含む「<…>」は IRI でない
    k = _kinds("SELECT * WHERE { ?a<{ }>1 }")
    assert not [x for x in k if x[0] == "iri"]
    k = _kinds("FILTER(?a<|?b>1)")
    assert not [x for x in k if x[0] == "iri"]
    # 正しい IRI は IRI
    assert ("iri", "<https://x/a#b?c=d>") in _kinds("?s <https://x/a#b?c=d> ?o")


def test_a_short_string_cannot_hold_a_raw_newline() -> None:
    for q in ('SELECT "a\nb"', "SELECT 'a\nb'"):
        with pytest.raises(CanonError):
            canonicalize(q)
    # 長い文字列なら改行を持てる（正準形では \n に書き直す）
    assert canonicalize('SELECT """a\nb"""').text == 'SELECT "a\\nb"'


def test_a_comment_ends_before_the_newline_and_keeps_it() -> None:
    assert canonicalize("SELECT # c\n*").text == "SELECT \n*"
    assert canonicalize("SELECT * # c").text == "SELECT * "
    assert canonicalize("a # c\nb").text == "a \nb"


def test_named_forms_that_look_like_keywords_or_operators() -> None:
    """``?where``・``?from`` の変数・``DESCRIBE … VALUES``・1 行の ``<`` 演算子は、正しい位置に範囲が付く。"""
    from rdflib.plugins.sparql.parser import parseQuery

    cases = {
        "var-where": "SELECT ?where WHERE { ?s <https://x/p> ?where }",
        "var-WHERE-upper": "SELECT ?WHERE WHERE { ?s <https://x/p> ?WHERE }",
        "dollar-where": "SELECT $where WHERE { ?s <https://x/p> $where }",
        "var-from": "SELECT ?from WHERE { ?s <https://x/p> ?from }",
        "describe-values": "DESCRIBE <https://x/a> VALUES ?x { <https://x/a> }",
        "lt-oneline": "SELECT ?s (?v<5 AS ?a) WHERE { ?s <https://x/p> ?v FILTER(?v<30) }",
        "lt-proj-no-where": "SELECT ?s (?v<5 AS ?a) { ?s <https://x/p> ?v }",
    }
    for name, text in cases.items():
        shape = inspect_query(text)
        out = apply_scope(text, shape, [VG], [VG])
        form = parseQuery(out)[1]
        got = [str(c["default"]) for c in form["datasetClause"] if "default" in c]
        assert got == [VG], name
        clause_at = out.index("FROM <")
        if name.startswith("describe"):
            assert clause_at < out.index("VALUES"), name  # 解の修飾の前
        else:
            # 射影（変数・式）のあと・本体（最初の WHERE か {）の前
            assert "{" not in out[:clause_at], name
        assert shape.user_default is None
