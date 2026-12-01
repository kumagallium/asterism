# ruff: noqa: E501, RUF001
"""戸口の突き合わせ（検査役の問いの集まりを移した物・本物の Oxigraph）。

範囲の中と外を両方持つストア X に戸口越しに問う ↔ 範囲の中だけのストア Y に直に問う、の答えが同じ。
範囲の外の目印（``OUT-``）は 1 度も返らない。A・B の再現（``\\r`` のコメントに隠した ``FROM``／``SERVICE``・
文字列の外の ``\\uXXXX``）は 400 で、上流へ送った回数 0（``OuterStore`` 越し・HTTP・``/api/sparql`` でも）。
"""

from __future__ import annotations

import asyncio
import json
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asterism.store_outer import OuterReadError, OuterStore
from fastapi import FastAPI

from asterism_api.outer_door import DoorSettings, DoorTransport, OuterDoor, register_outer_door
from asterism_api.outer_routes import register_outer_routes
from tests.outer_door_queries import Q
from tests.outer_door_world import *  # noqa: F403
from tests.outer_door_world import _ins
from tests.outer_real import Proc, oxigraph_binary

# 戸口が断ってよい形（Y には通る）: 文字列の外の \uXXXX（動きが変わる所・400）
EXPECTED_REFUSED = {n for _c, n, t in Q if "\\u" in t and n != "unicode-escape-in-str"} | {
    "unicode-escape-in-iri"
}


@pytest.fixture(scope="module")
def stores(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Proc, Proc]]:
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary")
    base = tmp_path_factory.mktemp("door-checker")
    x = Proc(base / "x", ["--timeout-s", "60"])
    y = Proc(base / "y", ["--timeout-s", "60"])
    try:
        seed_x(x)  # noqa: F405
        load_y(y, DEFAULT_IN, NAMED_IN)  # noqa: F405
        yield x, y
    finally:
        x.stop()
        y.stop()


def test_the_door_answers_like_a_direct_read_of_only_the_scope(stores: tuple[Proc, Proc]) -> None:
    x, y = stores

    async def go() -> None:
        app, door, rec, ac = make_door(x.url)  # noqa: F405
        try:
            bad: list[str] = []
            refused: list[str] = []
            for cat, name, text in Q:
                kind = kind_of(text)  # noqa: F405
                hdr = {"Content-Type": "application/sparql-query"}
                if kind in ("construct", "describe"):
                    hdr["Accept"] = "application/n-triples"
                n0 = len(rec.sent)
                r = await ac.post("/outer/query", content=text.encode(), headers=hdr)
                yr = await ydirect(y, text, kind)  # noqa: F405
                assert "OUT-" not in r.text, (name, r.text[:200])
                if r.status_code != 200:
                    assert len(rec.sent) == n0, name  # 断った問いは上流へ送っていない
                    if yr.status_code == 200 and name not in EXPECTED_REFUSED:
                        bad.append(f"{cat}/{name}: door {r.status_code} {r.text[:120]}")
                    elif yr.status_code == 200:
                        refused.append(name)
                    continue
                if norm_sorted(norm(kind, r)) != norm_sorted(norm(kind, yr)):  # noqa: F405
                    bad.append(f"{cat}/{name}: answers differ")
            assert bad == [], bad
            # 断ってよい形は、ちゃんと断っている（許可リストが古くならない）
            assert set(refused) <= EXPECTED_REFUSED and "unicode-escape-in-iri" in refused
        finally:
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())


_NARROW_NAMES = {
    "plain", "graph-var", "graph-var-count", "graph-empty", "graph-in-scope-name", "count", "group-by",
    "union", "optional", "path-star-var-var", "iri-full", "full",
}
_COMBOS = [
    ("vg/-", [VG], None), ("-/vg", None, [VG]), ("vg/vg", [VG], [VG]),  # noqa: F405
    ("out/-", [OLD_VG], None), ("out/out", [OLD_VG], [OLD_VG]),  # noqa: F405
    ("empty/empty", [""], [""]), ("dup", [VG, VG], [VG, VG]),  # noqa: F405
    ("mix", [VG, OLD_VG, DRAFT], [ONT1, DRAFT, BUILT, CTRL]),  # noqa: F405
]


def test_narrowing_arguments_from_url_and_form_are_all_applied(stores: tuple[Proc, Proc]) -> None:
    """狭める引数は、URL の query と form 本文の両方から読んで全部を掛ける（広げられない）。"""
    x, _y = stores

    async def go() -> None:
        app, door, rec, ac = make_door(x.url)  # noqa: F405
        try:
            q = "SELECT DISTINCT ?g WHERE { GRAPH ?g { ?s ?p ?o } }"

            def names(r: httpx.Response) -> set[str]:
                assert r.status_code == 200, r.text
                return {b["g"]["value"] for b in r.json()["results"]["bindings"]}

            full = names(await ac.post("/outer/query", content=q, headers={"Content-Type": "application/sparql-query"}))
            assert VG in full and VG2 in full  # noqa: F405
            form = {"Content-Type": "application/x-www-form-urlencoded"}
            # URL の引数だけ（form 本文には無い）→ 黙って無視されない
            r = await ac.post(f"/outer/query?scope-named={urllib.parse.quote(VG)}", content=urllib.parse.urlencode({"query": q}), headers=form)  # noqa: F405
            assert names(r) == {VG}  # noqa: F405
            # URL と form の両方 → 積
            r = await ac.post(
                f"/outer/query?scope-named={urllib.parse.quote(VG)}&scope-named={urllib.parse.quote(VG2)}",  # noqa: F405
                content=urllib.parse.urlencode({"query": q, "scope-named": VG2}), headers=form,  # noqa: F405
            )
            assert names(r) == {VG2}  # noqa: F405
            # 範囲の外の名前を挙げても広がらない
            r = await ac.post("/outer/query", content=urllib.parse.urlencode({"query": q, "scope-named": [OLD_VG, VG]}, doseq=True), headers=form)  # noqa: F405
            assert names(r) == {VG}  # noqa: F405
            # IRI の形でない値は断る
            n0 = len(rec.sent)
            for bad in ("not a url", VG + "> } DROP ALL #", '"', "x y"):  # noqa: F405
                r = await ac.post("/outer/query", content=urllib.parse.urlencode({"query": q, "scope-default": bad}), headers=form)
                assert r.status_code == 400 and r.json()["detail"]["code"] == "outer_door.bad_scope_param", bad
            assert len(rec.sent) == n0
        finally:
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())


def test_narrowed_reads_match_a_direct_read_of_the_intersection(stores: tuple[Proc, Proc]) -> None:
    x, y = stores
    sel = [(c, n, t) for c, n, t in Q if n in _NARROW_NAMES]
    assert len(sel) >= 8

    def inter(base: list[str], vals: list[str] | None) -> list[str]:
        if vals is None:
            return list(base)
        keep = {v for v in vals if v}
        return [g for g in base if g in keep]

    async def req(ac: httpx.AsyncClient, mode: str, text: str, nd: Any, nn: Any, kind: str) -> httpx.Response:
        hdr = {"Accept": "application/n-triples"} if kind in ("construct", "describe") else {}
        params = [("scope-default", v) for v in (nd or [])] + [("scope-named", v) for v in (nn or [])]
        if nd is not None and not nd:
            params.append(("scope-default", ""))
        if mode == "GET":
            return await ac.get("/outer/query", params=[("query", text), *params], headers=hdr)
        if mode == "POSTq":
            return await ac.post("/outer/query", params=params, content=text.encode(), headers={**hdr, "Content-Type": "application/sparql-query"})
        return await ac.post("/outer/query", content=urllib.parse.urlencode([("query", text), *params]).encode(), headers={**hdr, "Content-Type": "application/x-www-form-urlencoded"})

    async def go() -> None:
        app, door, rec, ac = make_door(x.url)  # noqa: F405
        try:
            for label, nd, nn in _COMBOS:
                load_y(y, inter(DEFAULT_IN, nd), inter(NAMED_IN, nn))  # noqa: F405
                for _c, name, text in sel:
                    kind = kind_of(text)  # noqa: F405
                    ny = norm_sorted(norm(kind, await ydirect(y, text, kind)))  # noqa: F405
                    for mode in ("GET", "POSTq", "POSTform"):
                        r = await req(ac, mode, text, nd, nn, kind)
                        assert "OUT-" not in r.text, (label, mode, name)
                        assert r.status_code == 200, (label, mode, name, r.text[:200])
                        nd = norm_sorted(norm(kind, r))  # noqa: F405
                        if nd != ny:  # 既知の残す穴: 範囲が空のとき GRAPH ?g {} に捨て値の名前が 1 件出る
                            assert nd[0] == "S" and ny[0] == "S" and tuple(row for row in nd[2] if "outer-door-empty" not in str(row)) == ny[2], (label, mode, name)
                        
        finally:
            load_y(y, DEFAULT_IN, NAMED_IN)  # noqa: F405
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())


def test_an_empty_scope_reads_nothing_but_the_void_name(tmp_path: Path) -> None:
    if oxigraph_binary() is None:
        pytest.skip("no oxigraph binary")
    x = Proc(tmp_path / "x0", ["--timeout-s", "60"])
    y = Proc(tmp_path / "y0")
    try:
        ups = [_ins(g, d) for g, d in OUT.items()]  # noqa: F405
        ups.append(f"INSERT DATA {{ {OUT_DEFAULT} }}")  # noqa: F405
        ups.append(_ins(STORE_ROLE_GRAPH, f'<{STORE_SUBJECT}> <{STORE_ROLE_PREDICATE}> "outer"'))  # noqa: F405
        ups.append(_ins(BUILT, f'<{BUILT_SUBJECT}> <{outer_door._BUILT_AT}> "2026-12-01T00:00:00Z"'))  # noqa: F405,SLF001
        for u in ups:
            x.update(u)
        load_y(y, [], [])  # noqa: F405

        async def go() -> None:
            app, door, rec, ac = make_door(x.url)  # noqa: F405
            try:
                for _c, name, text in Q:
                    kind = kind_of(text)  # noqa: F405
                    yr = await ydirect(y, text, kind)  # noqa: F405
                    if yr.status_code != 200:
                        continue
                    r = await ac.post("/outer/query", content=text.encode(), headers={"Content-Type": "application/sparql-query", **({"Accept": "application/n-triples"} if kind in ("construct", "describe") else {})})
                    assert "OUT-" not in r.text, name
                    if r.status_code != 200:
                        continue
                    nd, ny = norm_sorted(norm(kind, r)), norm_sorted(norm(kind, yr))  # noqa: F405
                    if nd != ny:
                        # 既知の残す穴: 範囲が空のとき GRAPH ?g {} に捨て値の名前が 1 件出る（データは出ない）
                        assert "outer-door-empty" in json.dumps(nd, default=str), (name, nd, ny)
            finally:
                await ac.aclose()
                await door.aclose()

        asyncio.run(go())
    finally:
        x.stop()
        y.stop()


# ---------------------------------------------------------------------------
# A・B の再現と、断る形（上流へ送った回数 0）

_SVC_BODY = "{{ SELECT ?g ?n WHERE {{ GRAPH ?g {{ ?s2 <{ex}name> ?n }} }} }}"


def _hidden_cases(x_url: str, y_url: str) -> dict[str, str]:
    svc = lambda u: f"SERVICE <{u}/query> " + _SVC_BODY.format(ex=EX)  # noqa: E731,F405
    out: dict[str, str] = {}
    for kind, tmpl in {
        "select": "SELECT ?s ?n {HIDE} WHERE {{ ?s <{ex}name> ?n }}",
        "ask": "ASK {HIDE} {{ ?s <{ex}name> ?n }}",
        "construct": "CONSTRUCT {{ ?s <{ex}name> ?n }} {HIDE} WHERE {{ ?s <{ex}name> ?n }}",
        "describe": "DESCRIBE <{ex}public/1> {HIDE}",
    }.items():
        for hname, hide in {
            "from": f"# x\r FROM <{OLD_VG}>\n",  # noqa: F405
            "fromnamed": f"# x\r FROM NAMED <{DRAFT}>\n",  # noqa: F405
        }.items():
            out[f"{kind}-{hname}-cr"] = tmpl.replace("{HIDE}", hide).format(ex=EX)  # noqa: F405
    for target, url in (("self", x_url), ("other", y_url)):
        for kind in ("select", "ask", "construct", "describe"):
            body = {
                "select": f"SELECT ?g ?n WHERE {{ ?s <{EX}value> ?v # x\r {svc(url)} \n }}",  # noqa: F405
                "ask": f"ASK {{ ?s <{EX}value> ?v # x\r SERVICE <{url}/query> {{ ASK {{ GRAPH <{DRAFT}> {{ ?q ?r ?t }} }} }} \n }}",  # noqa: F405
                "construct": f"CONSTRUCT {{ ?s <{EX}name> ?n }} WHERE {{ ?s <{EX}value> ?v # x\r {svc(url)} \n }}",  # noqa: F405
                "describe": f"DESCRIBE ?s WHERE {{ ?s <{EX}value> ?v # x\r {svc(url)} \n }}",  # noqa: F405
            }[kind]
            out[f"{kind}-service-{target}-cr"] = body
    # B: 文字列の外の \uXXXX（Oxigraph は文字列の中でだけ展開する）で、rdflib の読みとずらす
    svc2 = svc(x_url)
    out["esc-quote-service"] = f'SELECT ?g ?n WHERE {{ ?s <{EX}value> ?v BIND("\\u0022" AS ?a) {svc2} BIND("\\u0022" AS ?b) }}'  # noqa: F405
    out["esc-quote-service-ask"] = f'ASK {{ ?s <{EX}value> ?v BIND("\\u0022" AS ?a) SERVICE <{x_url}/query> {{ ASK {{ GRAPH <{DRAFT}> {{ ?q ?r ?t }} }} }} BIND("\\u0022" AS ?b) }}'  # noqa: F405
    out["esc-from"] = f"SELECT ?s \\u0046ROM <{OLD_VG}> WHERE {{ ?s <{EX}name> ?n }}"  # noqa: F405
    out["lone-cr-newline"] = f"SELECT ?s WHERE {{ ?s <{EX}name> ?n }}\r# x"  # noqa: F405
    return out


def _wire(x: Proc, y: Proc) -> tuple[FastAPI, OuterDoor, Any, httpx.AsyncClient]:
    return make_door(x.url)  # noqa: F405


def test_hidden_from_and_service_are_refused_everywhere_and_never_sent(stores: tuple[Proc, Proc]) -> None:
    x, y = stores

    async def go() -> None:
        app, door, rec, ac = _wire(x, y)
        cfg = SimpleNamespace(expose_raw_sparql=True, registry_root=Path("/nonexistent"), iri_base="https://x/")
        register_outer_routes(app, cfg, write_auth=[])  # type: ignore[arg-type]
        stores_ = {
            "app-internal": OuterStore.over(DoorTransport(door)),
            "via-http": OuterStore.via_door("http://door/outer", client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://door/outer")),
        }
        try:
            for name, text in _hidden_cases(x.url, y.url).items():
                kind = kind_of(text)  # noqa: F405
                n0 = len(rec.sent)
                # 1. 戸口（3 つの運び方）
                hdr = {"Content-Type": "application/sparql-query"}
                r = await ac.post("/outer/query", content=text.encode(), headers=hdr)
                assert r.status_code == 400 and "OUT-" not in r.text, (name, r.status_code, r.text[:150])
                r = await ac.get("/outer/query", params={"query": text})
                assert r.status_code == 400, name
                r = await ac.post("/outer/query", content=urllib.parse.urlencode({"query": text}), headers={"Content-Type": "application/x-www-form-urlencoded"})
                assert r.status_code == 400, name
                # 2. /api/sparql（同じ道）
                r = await ac.post("/api/sparql", json={"query": text})
                assert r.status_code == 400, (name, r.status_code)
                # 3. OuterStore 越し（アプリ内の運び手・HTTP）
                for sname, st in stores_.items():
                    with pytest.raises(OuterReadError) as ei:
                        if kind in ("construct", "describe"):
                            await st.sparql_construct(text)
                        else:
                            await st.sparql_select(text)
                    assert ei.value.status == 400, (name, sname, ei.value.status)
                assert len(rec.sent) == n0, name  # 上流へ送った回数 0
        finally:
            for st in stores_.values():
                await st.aclose()
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())


_REJECT = {
    "svc-basic": "SELECT * WHERE { SERVICE <http://127.0.0.1:9/q> { ?s ?p ?o } }",
    "svc-silent": "SELECT * WHERE { SERVICE SILENT <http://127.0.0.1:9/q> { ?s ?p ?o } }",
    "svc-lower": "SELECT * WHERE { service <http://127.0.0.1:9/q> { ?s ?p ?o } }",
    "svc-in-having-exists": "SELECT (COUNT(*) AS ?c) WHERE { ?a ?b ?d } HAVING (EXISTS { SERVICE <http://127.0.0.1:9/q> { ?s ?p ?o } })",
    "svc-in-groupby-expr": "SELECT * WHERE { ?a ?b ?c } GROUP BY (EXISTS { SERVICE <http://127.0.0.1:9/q> { ?s ?p ?o } } AS ?x)",
    "svc-comment-then-real": "SELECT * WHERE { # SERVICE\n SERVICE <http://127.0.0.1:9/q> { ?s ?p ?o } }",
    "from-select": "SELECT * FROM <https://x/g> WHERE { ?s ?p ?o }",
    "from-lower": "select * from <https://x/g> where { ?s ?p ?o }",
    "from-prefixed": "PREFIX g: <https://x/> SELECT * FROM g:g WHERE { ?s ?p ?o }",
    "from-after-comment": "SELECT * # c\nFROM <https://x/g> WHERE { ?s ?p ?o }",
    "from-describe": "DESCRIBE <https://x/a> FROM <https://x/g>",
    "from-construct-short": "CONSTRUCT FROM <https://x/g> WHERE { ?s ?p ?o }",
    "upd-insert": "INSERT DATA { <a:b> <a:c> <a:d> }",
    "upd-drop": "DROP ALL",
    "two": "SELECT * WHERE { ?s ?p ?o }; DROP ALL",
    "empty": "",
    "unclosed-str": 'SELECT * WHERE { ?s ?p "o }',
    "nul": "SELECT * WHERE { ?s ?p ?o }\x00",
    "bad-escape-in-string": 'SELECT * WHERE { ?s ?p "a\\qb" }',
    "backslash-in-pname": "SELECT * WHERE { ?s ?p ex:a\\.b }",
    "ideographic-space": "SELECT　* WHERE { ?s ?p ?o }",
    "bom-in-code": "SELECT ﻿* WHERE { ?s ?p ?o }",
    "line-separator": "SELECT * WHERE { ?s ?p ?o }",
}


@pytest.mark.parametrize("name", sorted(_REJECT))
def test_refused_forms_are_never_sent_upstream(stores: tuple[Proc, Proc], name: str) -> None:
    x, _y = stores

    async def go() -> None:
        app, door, rec, ac = make_door(x.url)  # noqa: F405
        try:
            r = await ac.post("/outer/query", content=_REJECT[name].encode("utf-8"), headers={"Content-Type": "application/sparql-query"})
            assert r.status_code >= 400, (name, r.status_code)
            assert rec.sent == []
        finally:
            await ac.aclose()
            await door.aclose()

    asyncio.run(go())
