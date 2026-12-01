# ruff: noqa: E501
"""``/describe``（と ``outer_routes`` の全部の出口）は、要求の値・ストアから読んだ値を必ず逃がす（CodeQL py/reflective-xss）。

悪い入力の表 × 出口（HTML の成功・400・404・503・502／Turtle・JSON・``format=`` と ``Accept``）で、
返事に生の ``<script``・属性を抜けた形が現れず、``Content-Type`` が宣言どおりで、``nosniff`` が付くことを固定する。
"""

from __future__ import annotations

import html
import re
from pathlib import Path

import httpx
import pytest
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api import describe as describe_mod
from asterism_api import registry
from asterism_api.main import Settings, build_app
from tests.outer_stub import scripted_door

CANON = "https://kumagallium.github.io/asterism/graph/canonical/dataset-x/v1"
ONTO = "https://kumagallium.github.io/asterism/graph/ontology/dataset-x"
ENT = "https://example.test/ent?x=1'onmouseover='ZZ(1)"
ONT_NS = "https://example.test/onto#"

BAD = [
    '"><script>ZZ(1)</script>',
    "' onmouseover=ZZ(1) x='",
    "javascript:ZZ(1)",
    "</title><script>ZZ(1)</script>",
    "a\n>b",
    "> . <https://x/> <https://y/> <https://z/> .",
    "a\x00b",
]
NOSNIFF = "nosniff"


def _breakout(body: str) -> list[str]:
    """属性を抜けた形・生のスクリプトの形を拾う。"""
    hits: list[str] = []
    if re.search(r"<script>\s*ZZ", body, re.I):
        hits.append("raw <script>")
    if re.search(r"""['"]\s*on\w+\s*=\s*['"]""", body, re.I):
        hits.append("attribute breakout")
    if re.search(r"""href\s*=\s*["']?\s*javascript:""", body, re.I):
        hits.append("javascript: href")
    if "</title><script" in body.lower():
        hits.append("title breakout")
    return hits


def _uri(v: str) -> dict[str, str]:
    return {"type": "uri", "value": v}


def _lit(v: str) -> dict[str, str]:
    return {"type": "literal", "value": v}


def _sel(rows: list[dict]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"head": {"vars": []}, "results": {"bindings": rows}},
        headers={"Content-Type": "application/sparql-results+json"},
    )


def _handler(hostile: str, *, empty: bool = False):  # type: ignore[no-untyped-def]
    """ストアから読んだ値に悪い文字列が入っている台本。"""

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.content.decode()
        if q.lstrip().startswith("CONSTRUCT"):
            body = "" if (empty or f"<{ENT}>" not in q) else f'<{ENT}> <https://schema.org/name> "{hostile.replace(chr(34), "")}" .\n'
            return httpx.Response(200, text=body, headers={"Content-Type": "text/turtle"})
        if "VALUES ?lp" in q:
            return _sel([{"t": _uri(f"{ONT_NS}p"), "l": _lit(hostile)}, {"t": _uri(ENT), "l": _lit(hostile)}])
        if empty:
            return _sel([])
        if f"<{ENT}> ?p ?o" in q:
            return _sel(
                [
                    {"p": _uri("http://www.w3.org/1999/02/22-rdf-syntax-ns#type"), "o": _uri(f"{ONT_NS}Class'onmouseover='ZZ(1)"), "g": _uri(CANON)},
                    {"p": _uri("http://www.w3.org/2000/01/rdf-schema#label"), "o": _lit(hostile), "g": _uri(CANON)},
                    {"p": _uri(f"{ONT_NS}p"), "o": _lit(hostile), "g": _uri(CANON)},
                    {"p": _uri(f"{ONT_NS}link"), "o": _uri("https://example.test/t?a='onmouseover='ZZ(1)"), "g": _uri(CANON)},
                    {"p": _uri(f"{ONT_NS}lang"), "o": {"type": "literal", "value": hostile, "xml:lang": "ja'onmouseover='ZZ(1)"}, "g": _uri(CANON)},
                ]
            )
        if f"?s ?p <{ENT}>" in q:
            return _sel([{"s": _uri("https://example.test/s?a='onmouseover='ZZ(1)"), "p": _uri(f"{ONT_NS}p"), "g": _uri(CANON)}])
        return _sel([])

    return handler


def _client(tmp: Path, hostile: str = BAD[0], *, built: bool = True, empty: bool = False, name: str = "x") -> TestClient:
    settings = Settings(
        {
            "CSV2RDF_DROP_ROOT": str(tmp / "csv"),
            "CSV2RDF_RDF_ROOT": str(tmp / "rdf"),
            "CSV2RDF_ERROR_ROOT": str(tmp / "errors"),
            "CSV2RDF_JOBS_LOG": str(tmp / "jobs.jsonl"),
            "CSV2RDF_REGISTRY_ROOT": str(tmp / "registry"),
            "CSV2RDF_OXIGRAPH_URL": "http://test",
            "CSV2RDF_SETTLE_S": "0.0",
        }
    )
    inner = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204)), base_url="http://test")
    oxi = OxigraphClient(OxigraphConfig(base_url="http://test"), client=inner)
    door = scripted_door(_handler(hostile, empty=empty), live=[CANON], ontology=[ONTO], built=built)
    # 登録簿に、悪い名前のデータセット（出どころの欄に出る）
    registry.save_dataset(
        Path(settings.registry_root), name=name, artifacts={}, created_at="2026-01-01T00:00:00Z",
        complete=True, warnings=[], exit_code=0, traps={},
    )
    return TestClient(build_app(settings, oxigraph_client=oxi, start_watcher=False, outer_door=door))


def _check(r: httpx.Response, *, kind: str) -> None:
    assert r.headers.get("x-content-type-options") == NOSNIFF, (kind, r.status_code)
    ctype = r.headers["content-type"].lower()
    if kind == "html":
        assert ctype.startswith("text/html") and "charset=utf-8" in ctype
    elif kind == "turtle":
        assert ctype.startswith("text/turtle") and "charset=utf-8" in ctype
    elif kind == "json":
        assert ctype.startswith("application/json")
    if kind == "turtle":
        # データの文字列に ``<script>`` が在っても、Turtle は text/turtle と宣言され nosniff が付く。
        # 悪い値は文字列リテラルの中にだけ在り、``<…>`` の IRI を抜けていない
        for line in r.text.splitlines():
            if line.strip():
                assert re.fullmatch(r'<[^<>"\s]+> <[^<>"\s]+> ("[^\n]*"|<[^<>"\s]+>) \.', line.strip()), line
        return
    assert not _breakout(r.text), (kind, _breakout(r.text), r.text[:300])


@pytest.mark.parametrize("bad", BAD)
def test_bad_request_values_are_escaped_or_refused_on_every_exit(tmp_path: Path, bad: str) -> None:
    with _client(tmp_path) as c:
        # iri に悪い値: HTML（400 のページ）・Turtle（format=・Accept の両方）
        r = c.get("/describe", params={"iri": bad})
        assert r.status_code == 400
        _check(r, kind="html")
        for hdr, params in (({}, {"format": "ttl"}), ({"Accept": "text/turtle"}, {}), ({"Accept": "application/n-triples"}, {})):
            r = c.get("/describe", params={"iri": bad, **params}, headers=hdr)
            assert r.status_code == 400
            _check(r, kind="json")
        # lang に悪い値: 知らない言語は ja（要求の値は HTML に入らない）
        r = c.get("/describe", params={"iri": ENT, "lang": bad})
        assert r.status_code == 200
        _check(r, kind="html")
        assert 'lang="ja"' in r.text and bad not in r.text
        # Accept-Language に悪い値
        r = c.get("/describe", params={"iri": ENT}, headers={"Accept-Language": bad.replace("\n", " ").replace("\x00", "")})
        _check(r, kind="html")
        # 有効だが悪い文字を含む IRI の引き（属性・Turtle を抜ける形）
        for tail in ("'onmouseover='ZZ(1)", "%22%3E%3Cscript%3EZZ(1)%3C/script%3E", "#<x>"):
            iri = f"https://example.test/unknown?{tail}"
            r = c.get("/describe", params={"iri": iri})
            _check(r, kind="html")
            r = c.get("/describe", params={"iri": iri, "format": "ttl"})
            assert r.status_code in (400, 404)
            _check(r, kind="json")


def test_not_ready_and_upstream_error_pages_are_safe(tmp_path: Path) -> None:
    with _client(tmp_path, built=False) as c:
        for bad in BAD:
            r = c.get("/describe", params={"iri": ENT, "lang": bad})
            assert r.status_code == 503
            _check(r, kind="html")
            assert "準備中" in r.text and bad not in r.text
            r = c.get("/describe", params={"iri": ENT, "format": "ttl", "lang": bad})
            assert r.status_code == 503
            _check(r, kind="json")
        r = c.post("/api/sparql", json={"query": "ASK { ?s ?p ?o }"})
        assert r.status_code == 503
        _check(r, kind="json")
    # 上流の誤り（502）
    from asterism_api.main import build_app as _b  # noqa: F401

    with _client(tmp_path / "e") as c:
        c.app.state.outer_door._client._transport = httpx.MockTransport(lambda r: httpx.Response(500, text="<script>ZZ(1)</script>"))  # type: ignore[attr-defined]
        r = c.get("/describe", params={"iri": ENT})
        assert r.status_code in (502, 503)
        _check(r, kind="html")
        assert "<script>ZZ" not in r.text


@pytest.mark.parametrize("hostile", BAD)
def test_values_read_from_the_store_are_escaped_in_html(tmp_path: Path, hostile: str) -> None:
    with _client(tmp_path, hostile, name=hostile.replace("\x00", "")) as c:
        r = c.get("/describe", params={"iri": ENT})
        assert r.status_code == 200, r.text[:200]
        _check(r, kind="html")
        # 逃がした形で、値そのものは出ている（消していない）
        probe = hostile.replace("\x00", "")
        if "\n" not in probe and "script" in probe:
            assert html.escape(probe) in r.text or html.escape(probe, quote=False) in r.text
        # 属性（title・data-copy・href）の中の IRI も逃がされ、href は /describe?iri= の相対で、スキームを持たない
        for m in re.finditer(r'href="([^"]*)"', r.text):
            assert not m.group(1).lower().startswith(("javascript:", "data:")), m.group(1)


def test_turtle_exit_is_declared_and_never_inlines_a_bad_iri(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        for hdr, params in (({}, {"format": "ttl"}), ({"Accept": "text/turtle"}, {})):
            r = c.get("/describe", params={"iri": ENT, **params}, headers=hdr)
            assert r.status_code == 200
            _check(r, kind="turtle")
    # 移った ID の Turtle: ``<…>`` を抜ける文字を含む IRI は書かない
    out = describe_mod.moved_turtle("https://example.test/a", ["https://example.test/b", "https://x/> . <https://y/> <https://z/> <https://w/", "https://x/a b"])
    assert out == f"<https://example.test/a> <{describe_mod.ID_MOVED_PREDICATE}> <https://example.test/b> .\n"
    with pytest.raises(ValueError):
        describe_mod.moved_turtle("https://x/> . <https://y/", ["https://example.test/b"])
    assert not describe_mod.valid_iri("https://x/> . <https://y/> <https://z/> .")
    assert not describe_mod.valid_iri('https://x/"a')
    assert not describe_mod.valid_iri("https://x/a\x00b")


def test_moved_and_not_found_pages_escape_their_values() -> None:
    page = describe_mod.render_moved(
        "https://example.test/old?a='onmouseover='ZZ(1)",
        ['https://example.test/new?b="onmouseover="ZZ(1)', "javascript:ZZ(1)"],
        lang='ja"><script>ZZ(1)</script>',
    )
    assert not _breakout(page)
    assert 'lang="ja"' in page
    page = describe_mod.render_not_found("https://example.test/x'onmouseover='ZZ(1)", 3, lang="en'><script>ZZ(1)</script>")
    assert not _breakout(page)
    assert 'lang="ja"' in page  # 知らない言語は ja


def test_json_exits_carry_nosniff_and_are_json(tmp_path: Path) -> None:
    with _client(tmp_path) as c:
        c.headers.update({"X-Asterism-Token": "t"})
        r = c.get("/api/auth/check")
        assert r.headers.get("x-content-type-options") == NOSNIFF
        r = c.post("/api/sparql", json={"query": "garbage <script>ZZ(1)</script>"})
        assert r.status_code in (400, 401, 503)
        _check(r, kind="json")
        r = c.post("/outer/query", content='SELECT * WHERE { ?s ?p "<script>ZZ(1)</script>" } ', headers={"Content-Type": "application/sparql-query"})
        assert r.headers.get("x-content-type-options") == NOSNIFF
        r = c.post("/outer/query", content="garbage", headers={"Content-Type": "application/sparql-query"})
        assert r.status_code == 400 and r.headers.get("x-content-type-options") == NOSNIFF


def test_render_html_escapes_quotes_in_iris_and_values_directly() -> None:
    """ストアの IRI・値に引用符が入っていても（問いの側が断る形でも）、描画の関数は属性を抜けさせない。"""
    q = 'https://example.test/e"onmouseover="ZZ(1)'
    t = 'https://example.test/Class"onmouseover="ZZ(1)'
    data = {
        "graphs": [CANON],
        "outbound": [
            {"p": _uri("http://www.w3.org/1999/02/22-rdf-syntax-ns#type"), "o": _uri(t), "g": _uri(CANON)},
            {"p": _uri("http://www.w3.org/2000/01/rdf-schema#label"), "o": _lit('"><script>ZZ(1)</script>'), "g": _uri(CANON)},
            {"p": _uri('https://example.test/p"onmouseover="ZZ(1)'), "o": _uri('https://example.test/o"onmouseover="ZZ(1)'), "g": _uri(CANON)},
            {"p": _uri("https://example.test/q"), "o": {"type": "literal", "value": "v", "xml:lang": 'ja"onmouseover="ZZ(1)'}, "g": _uri(CANON)},
        ],
        "inbound": [{"s": _uri('https://example.test/s"onmouseover="ZZ(1)'), "p": _uri("https://example.test/p"), "g": _uri(CANON)}],
        "out_truncated": False,
        "in_truncated": False,
        "label": '"><script>ZZ(1)</script>',
        "labels": {},
        "types": [t],
    }
    for lang in ("ja", "en", '"><script>ZZ(1)</script>'):
        page = describe_mod.render_html(q, data, lang=lang, moved_from='https://example.test/old"onmouseover="ZZ(1)', iri_base="https://example.test/")
        assert not _breakout(page), (lang, _breakout(page))
        assert 'lang="' + describe_mod.canon_lang(lang) + '"' in page
