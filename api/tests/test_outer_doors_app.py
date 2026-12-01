# ruff: noqa: E501
"""外側の口（``/outer/query``・``/api/sparql``・``/describe``）の付け替え。本物の Oxigraph 2 つ（内側・外側）。

内側に、外側に出してはならない物（下書き・未確認・記録・取り下げた版・未公開）を置き、
外側のどの口からも読めないことと、外側が出来るまで 503 になることを確かめる。
"""

from __future__ import annotations

from pathlib import Path

from asterism import substrate
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import _seed, _settings, _wait_outer_built

EX = "https://example.org/t/"
_AUTH = {"X-Asterism-Token": "test-token"}
DRAFT = "https://kumagallium.github.io/asterism/graph/draft/dataset-zzzzzzzz"
RECORDS = "https://kumagallium.github.io/asterism/graph/records"


def _app(tmp: Path, inner: Proc, outer: Proc | None):  # type: ignore[no-untyped-def]
    s = _settings(tmp, inner, outer)
    s.api_token = "test-token"
    s.expose_raw_sparql = True
    return build_app(s, start_watcher=False)


def _rows(r) -> list[dict]:  # type: ignore[no-untyped-def]
    assert r.status_code == 200, r.text
    return r.json()["results"]["bindings"]


def test_every_outer_door_reads_only_the_outer_store(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _did, _key, vg = _seed(tmp_path, inner, store="promoted")
    # 内側にだけ在る物（外側に出してはならない）
    inner.update(
        f'INSERT DATA {{ GRAPH <{DRAFT}> {{ <{EX}secret/draft> <{EX}name> "draft only" }} '
        f'GRAPH <{RECORDS}> {{ <{EX}secret/record> <{EX}name> "record only" }} }}'
    )
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        assert c.get("/health").json()["outer_store"] == "ok"
        # 鍵なしの戸口
        r = c.post(
            "/outer/query",
            content="SELECT ?s ?n WHERE { ?s <https://example.org/t/p/name> ?n }",
            headers={"Content-Type": "application/sparql-query"},
        )
        assert r.status_code == 200 and len(_rows(r)) == 2
        # /api/sparql: SELECT・ASK・CONSTRUCT（H29）・DESCRIBE
        q = lambda text: c.post("/api/sparql", json={"query": text}, headers=_AUTH)  # noqa: E731
        assert len(_rows(q("SELECT ?s WHERE { ?s ?p ?o }"))) >= 2
        assert q("ASK { ?s ?p ?o }").json()["boolean"] is True
        r = q(f"CONSTRUCT {{ <{EX}p/1> ?p ?o }} WHERE {{ <{EX}p/1> ?p ?o }}")
        assert r.status_code == 200 and '"a"' in r.text
        r = q(f"DESCRIBE <{EX}p/1>")
        assert r.status_code == 200 and '"a"' in r.text
        # 内側にだけ在る物は、どの書き方でも読めない
        for text in (
            f"SELECT * WHERE {{ GRAPH <{DRAFT}> {{ ?s ?p ?o }} }}",
            f"SELECT * WHERE {{ GRAPH <{RECORDS}> {{ ?s ?p ?o }} }}",
            "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } FILTER(CONTAINS(STR(?g), 'draft') || CONTAINS(STR(?g), 'records')) }",
            f"SELECT * WHERE {{ <{EX}secret/draft> ?p ?o }}",
        ):
            assert _rows(q(text)) == [], text
        for text in (f"DESCRIBE <{EX}secret/draft>", f"DESCRIBE <{EX}secret/record>"):
            assert "only" not in q(text).text
        # 利用者の FROM・SERVICE・更新は断る
        assert q(f"SELECT * FROM <{DRAFT}> WHERE {{ ?s ?p ?o }}").status_code == 400
        assert q(f"SELECT * WHERE {{ SERVICE <{inner.url}/query> {{ ?s ?p ?o }} }}").status_code == 400
        assert q("DROP ALL").status_code == 400
        # /describe（鍵なし）: 公開中の版の ID は引け、内側にだけ在る ID は 404
        r = c.get("/describe", params={"iri": f"{EX}p/1"}, headers={"Accept": "text/turtle"})
        assert r.status_code == 200 and "a" in r.text
        r = c.get("/describe", params={"iri": f"{EX}secret/draft"}, headers={"Accept": "text/turtle"})
        assert r.status_code == 404
        r = c.get("/describe", params={"iri": f"{EX}secret/draft"})
        assert r.status_code == 404 and "draft only" not in r.text
        # 範囲の確認: 旗が指す版だけ
        names = {b["g"]["value"] for b in _rows(q("SELECT DISTINCT ?g WHERE { GRAPH ?g {} }"))}
        assert vg in names and DRAFT not in names and RECORDS not in names
        assert substrate.CONTROL_GRAPH_IRI not in names


def test_outer_doors_answer_503_until_the_outer_store_is_built(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        # 出来た印を消す（作っている途中の外側と同じ姿）
        outer.update(
            "DROP SILENT GRAPH <https://kumagallium.github.io/asterism/graph/outer-built>"
        )
        assert c.get("/health").json()["outer_store"] == "building"
        r = c.post(
            "/outer/query",
            content="ASK { ?s ?p ?o }",
            headers={"Content-Type": "application/sparql-query"},
        )
        assert r.status_code == 503 and r.json()["detail"]["code"] == "outer_store.not_ready"
        r = c.post("/api/sparql", json={"query": "ASK { ?s ?p ?o }"}, headers=_AUTH)
        assert r.status_code == 503
        assert c.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 503
        assert c.get("/describe", params={"iri": f"{EX}p/1"}, headers={"Accept": "text/turtle"}).status_code == 503
        # 内側の口（画面）は動く
        assert c.get("/health").status_code == 200
        # 外側を止める → down・503
        outer.stop()
        assert c.get("/health").json()["outer_store"] == "down"
        r = c.post("/api/sparql", json={"query": "ASK { ?s ?p ?o }"}, headers=_AUTH)
        assert r.status_code == 503 and "127.0.0.1" not in r.text


def test_without_an_outer_url_the_outer_doors_are_503(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, _outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, None)) as c:
        assert c.get("/health").json()["outer_store"] == "unset"
        assert c.post("/outer/query", content="ASK { ?s ?p ?o }", headers={"Content-Type": "application/sparql-query"}).status_code == 503
        assert c.post("/api/sparql", json={"query": "ASK { ?s ?p ?o }"}, headers=_AUTH).status_code == 503
        # 内側へは読みに行かない（内側にデータが在っても答えない）
        assert c.get("/describe", params={"iri": f"{EX}p/1"}).status_code == 503


def test_the_key_check_route_does_not_touch_the_outer_store(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, _outer = real_pair
    with TestClient(_app(tmp_path, inner, None)) as c:  # 外側が無くても、鍵の合否だけを返す
        assert c.get("/api/auth/check").status_code == 401
        assert c.get("/api/auth/check", headers=_AUTH).status_code == 200


def test_health_shows_only_a_fixed_word_for_a_sync_failure(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _seed(tmp_path, inner, store="promoted")
    with TestClient(_app(tmp_path, inner, outer)) as c:
        _wait_outer_built(outer)
        mirror = c.app.state.outer_mirror  # type: ignore[attr-defined]
        for detail, word in (
            (f"ConnectError: all connection attempts failed {outer.url}", "unreachable"),
            ("hub: HTTPStatusError http://x", "hub_failed"),
            ("ValueError: /Users/someone/secret/path", "copy_failed"),
        ):
            mirror.last_error = detail
            body = c.get("/health").json()
            assert body["outer_sync_error"] == word
            assert "/" not in str(body["outer_sync_error"]) and "http" not in str(body)
            # 詳しい文は鍵つきの口だけ
            assert c.get("/api/outer/check", headers=_AUTH).json()["sync_error_detail"] == detail
        mirror.last_error = None
        assert c.get("/health").json()["outer_sync_error"] is None
