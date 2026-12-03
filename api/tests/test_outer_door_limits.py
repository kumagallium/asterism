# ruff: noqa: E501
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
from collections.abc import Callable
from types import SimpleNamespace

import httpx
import pytest
from asterism.sparql_canon import CanonError, canonicalize
from fastapi import FastAPI
from rdflib.plugins.sparql.parser import parseQuery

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

# 時間・負荷で判定する検査（CI では並べずに単独で走らせる段に置く）
pytestmark = pytest.mark.timing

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


def test_the_default_limits_are_split_by_caller() -> None:
    assert DEFAULT_MAX_QUERY_CHARS == 20_000  # 外から（鍵なしの /outer/query）
    assert outer_door.DEFAULT_MAX_QUERY_CHARS_INTERNAL == 200_000  # 中の呼び手（測って決めた）
    assert outer_door.DEFAULT_MAX_TOKENS_INTERNAL == 30_000
    st = DoorSettings(outer_url=None)
    assert st.max_query_chars < st.max_query_chars_internal and st.max_tokens < st.max_tokens_internal


def _best_of_three(fn: Callable[[], object]) -> float:
    """実時間の 3 回の最小値（ぶれを抑える）。"""
    best = float("inf")
    for _ in range(3):
        t0 = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t0)
    return best


def _door_read_seconds(n: int) -> float:
    q = _heavy(n)
    shape = inspect_query(q)
    return _best_of_three(lambda: apply_scope(q, shape, [VG], [VG]))


def _largest_heavy_within_the_limits() -> int:
    """既定の上限（長さ・字句の数・括弧の深さ）を通る、いちばん大きい ``_heavy`` の n（既定では 9＝約 6 KB）。"""
    n = 0
    while True:
        try:
            inspect_query(_heavy(n + 1))
        except DoorError:
            return n
        n += 1


BASE_N = 7  # 基準の問い（n=9 の 1/4 の長さ・同じ形）


def test_a_heavy_read_stays_in_proportion_to_the_length_at_the_limit() -> None:
    """上限いっぱいの最悪に近い問い（約 6 KB）の読みの重さを、機械の速さに依らない 2 つの比で固定する。

    実時間の固定の枠（「4 秒未満」）は、遅い機械で揺れた。同じ検査の中で測った基準との比で見る。
    (1) 長さに対して跳ねない: 上限いっぱいの読み ÷ 基準（長さ 1/4 の同じ形）の読み。理想は 4。
        実測 3.5〜4.7（負荷なし 3.8〜4.1・CPU を食うプロセス 8 本の下 3.5〜4.7）→ 6 未満。
        字句の数の上限を倍にすると、上限いっぱいが 1 段大きくなり約 8 で外れる。
    (2) 読みは 1 回: 戸口の読み ÷ rdflib の素の読み（同じ問い）。理想は 1。実測 0.96〜1.10（負荷つきを含む）→ 1.5 未満。
        読みを 2 回走らせると約 2 で外れる。"""
    n = _largest_heavy_within_the_limits()
    assert n >= BASE_N + 2, n  # 上限が今より狭まったら、基準の取り方を見直す
    assert len(_heavy(n)) < len(_heavy(BASE_N)) * 5, "上限が広がった"  # 基準は上限いっぱいの約 1/4
    big = _door_read_seconds(n)
    assert big / _door_read_seconds(BASE_N) < 6.0, (big, "長さに対して読みが跳ねた")
    q = _heavy(n)
    assert big / _best_of_three(lambda: parseQuery(q)) < 1.5, (big, "読みが 1 回より多い")


def test_a_heavy_read_does_not_block_other_requests() -> None:
    async def go() -> None:
        app, _sent, ac = _door_app()
        try:
            heavy = _heavy(9)
            t0 = time.perf_counter()
            await ac.post("/outer/query", content=heavy, headers=Q_HDR)  # 重い読み 1 本だけの時間（この機械での基準）
            one = time.perf_counter() - t0
            tasks = [asyncio.create_task(ac.post("/outer/query", content=heavy, headers=Q_HDR)) for _ in range(2)]
            await asyncio.sleep(0.2)  # 読みが走り始めた
            worst = 0.0
            during = 0  # 重い読みがまだ終わっていない間に返った、軽い要求の数
            for _ in range(8):
                t0 = time.perf_counter()
                r = await ac.get("/light")
                worst = max(worst, time.perf_counter() - t0)
                assert r.status_code == 200
                if not all(t.done() for t in tasks):
                    during += 1
                await asyncio.sleep(0.1)
            # 読みが同期で走ると、軽い要求は読み 1 本ぶん（one）近く待たされる。機械の速さに依らないよう one との比で見る
            assert worst < 0.25 * one, (worst, one)
            # 読みの間に軽い要求が通った。「8 本を投げ終えた時点で、読みがまだ終わっていない」とは
            # 見ない（読みを子へ出して 2 本が並んで走ると、約 1 秒で終わり、時機で落ちた）。
            assert during >= 1, during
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


# --- 呼び手で枠を分ける -------------------------------------------------------------------------


#: 外から通る最悪の問い（``_heavy(9)``）1 本の読みの、空いた機械での長さ（秒。実測 1.0〜1.3）。遅い機械では、
#: 検査の中で測った同じ問いの読みの長さがこれより長くなる。待ちの判定は、その比で伸ばす（機械の速さに依らない形）
HEAVY_READ_REFERENCE_S = 1.3


def test_an_external_flood_does_not_make_internal_callers_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """外から最悪の入力を枠いっぱいに投げている間も、アプリの中の呼び手の問いが普通の速さで返る。
    検査の速さのための差し替えをせず、製品の読みの子の組み（外と中で別の集まり・外の子は優先度を下げる）を使う。"""
    from asterism.store_outer import OuterStore

    from tests.conftest import PRODUCT_MAKE_READERS

    monkeypatch.setattr(outer_door, "_make_readers", PRODUCT_MAKE_READERS)

    from asterism_api.outer_door import DoorTransport

    async def go() -> None:
        app, _sent, ac = _door_app()
        door: OuterDoor = app.state.outer_door
        inner = OuterStore.over(DoorTransport(door))
        try:
            await inner.sparql_select("SELECT ?s WHERE { ?s ?p ?o } LIMIT 1")  # 中の子を起こしておく（起動は最初の読みのとき）
            heavy = _heavy(9)
            t0 = time.perf_counter()
            await ac.post("/outer/query", content=heavy, headers=Q_HDR)
            one = time.perf_counter() - t0  # 同じ機械・同じ負荷での、外の読み 1 本の長さ
            flood = [asyncio.create_task(ac.post("/outer/query", content=heavy, headers=Q_HDR)) for _ in range(10)]
            await asyncio.sleep(0.3)  # 外向きの枠（同時 2・待ち 8）がいっぱい
            r = await ac.post("/outer/query", content=heavy, headers=Q_HDR)
            assert r.status_code == 429  # 外向きの枠は埋まっている
            worst = 0.0
            for _ in range(5):
                t0 = time.perf_counter()
                data = await inner.sparql_select("SELECT ?s WHERE { ?s ?p ?o } LIMIT 1")  # アプリの中の呼び手
                worst = max(worst, time.perf_counter() - t0)
                assert "results" in data
            # 外の読みは外用の子、中の読みは中用の子で走る（別のプロセス）。外が枠いっぱいでも、中は待たない
            # （4b の約束 0.5 秒未満。読みを同時に 1 本にしていた間は 2.5 秒に緩めていた）
            # 機械が遅いほど、外の読み 1 本も長くなる。待ちの上限は、空いた機械の 0.5 秒を、読み 1 本の長さの比で伸ばす
            # （枠をただ大きくするのではない。待ちが外の読みの長さに比例するなら＝錠・集まりの共有、この比でも落ちる）
            limit = 0.5 * max(1.0, one / HEAVY_READ_REFERENCE_S)
            assert worst < limit, (worst, limit, one)
            assert not all(t.done() for t in flood)  # 外の読みはまだ走っている間に返った
            rs = await asyncio.gather(*flood)
            assert any(x.status_code == 429 for x in rs)
        finally:
            await inner.aclose()
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())


def test_internal_callers_may_send_a_thousand_iris_but_external_ones_are_limited() -> None:
    vals = " ".join(f"<https://kumagallium.github.io/asterism/graph/canonical/dataset-abcdef12/resource/sample/{i:05d}>" for i in range(1000))
    q = f"SELECT ?s ?p ?o WHERE {{ VALUES ?s {{ {vals} }} ?s ?p ?o }}"
    assert len(q) > DEFAULT_MAX_QUERY_CHARS

    async def go() -> None:
        app, sent, ac = _door_app()
        try:
            # 中（/api/sparql・アプリ内の運び手）は通る
            r = await ac.post("/api/sparql", json={"query": q})
            assert r.status_code == 200, r.text[:200]
            assert len(sent) == 1
            # 外（/outer/query）は長さの上限で断る・上流へ送らない
            r = await ac.post("/outer/query", content=q, headers=Q_HDR)
            assert r.status_code == 413 and r.json()["detail"]["code"] == "outer_door.query_too_long"
            assert len(sent) == 1
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())


def test_the_label_query_for_four_hundred_terms_passes_inside() -> None:
    """``/describe`` の label 引き（IRI 400 個・約 39,000 文字）は、中の呼び手として通る。"""
    from asterism_api import describe

    terms = [f"https://kumagallium.github.io/asterism/graph/canonical/dataset-abcdef12/resource/sample/{i:05d}" for i in range(400)]
    q = describe.label_query(terms, None)
    assert len(q) > DEFAULT_MAX_QUERY_CHARS * 1.5
    inspect_query(q, max_chars=outer_door.DEFAULT_MAX_QUERY_CHARS_INTERNAL, max_tokens=outer_door.DEFAULT_MAX_TOKENS_INTERNAL)
    with pytest.raises(DoorError):
        inspect_query(q, max_chars=DEFAULT_MAX_QUERY_CHARS)


def test_internal_callers_have_their_own_token_limit() -> None:
    """字句が 6,000 を超えても（IRI 4,000 個で約 8,000 字句）、中の呼び手は通り、外は 400 `too_complex`。"""
    vals = " ".join(f"<a:{i}>" for i in range(4000))
    q = f"SELECT ?s WHERE {{ VALUES ?s {{ {vals} }} }}"

    async def go() -> None:
        app, sent, ac = _door_app(max_query_chars=200_000)  # 長さでなく字句の上限を見る
        try:
            r = await ac.post("/outer/query", content=q, headers=Q_HDR)
            assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.too_complex"
            assert sent == []
            r = await ac.post("/api/sparql", json={"query": q})
            assert r.status_code == 200, r.text[:200]
            assert len(sent) == 1
        finally:
            await ac.aclose()
            await app.state.outer_door.aclose()

    asyncio.run(go())
