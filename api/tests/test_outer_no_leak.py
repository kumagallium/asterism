# ruff: noqa: E501
"""内側に置いた物（下書き・記録・取り下げたデータ・未公開のデータ）が、外側のどの口からも読めない
（契約 §2.6・§8.2）。本物の Oxigraph 2 つ（内側・外側）＋アプリ。

内側に、目印の文字列 ``LEAKMARK`` を持つ物を置く: 下書きのグラフ・話の下書き・未公開の版・取り下げた版・
取り下げたデータセットの ontology・未公開の ontology・meta。外側の口の全部（戸口・``/api/sparql``・
``/describe``・MCP の全部の道具・持ち帰りの束）から、``LEAKMARK`` が 1 度も返らないことを確かめる。
知っている違反 W2（知識の束の写しの版の中の、未確認の印つきの主語）だけは、件数を数えて返す。
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

import pytest
from asterism import substrate
from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
from fastapi.testclient import TestClient

from asterism_api.main import build_app
from tests.outer_real import Proc
from tests.test_outer_startup import EX, _seed, _settings, _ticket, _wait_outer_built

MARK = "LEAKMARK"
_AUTH = {"X-Asterism-Token": "test-token"}
PUB = f"{EX}p/1"
SECRET_DRAFT = f"{EX}secret/draft"
SECRET_UNPUB = f"{EX}secret/unpublished"
SECRET_RETRACTED = f"{EX}secret/retracted"
SECRET_CHAT = f"{EX}secret/chat"
SECRET_ONTO = f"{EX}secret/Class"
SECRETS = [SECRET_DRAFT, SECRET_UNPUB, SECRET_RETRACTED, SECRET_CHAT, SECRET_ONTO]
DRAFT_G = "https://kumagallium.github.io/asterism/graph/draft/dataset-dddddddd"
CHAT_G = "https://kumagallium.github.io/asterism/graph/chat/draft-1"
UNPUB_ID = "dataset-cccccccc"
RETRACTED_ID = "dataset-bbbbbbbb"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
KN_STATE = "https://kumagallium.github.io/asterism/vocab/knowledge#reviewState"
W2_SUBJECT = f"{EX}w2/unconfirmed-line"


def _seed_secrets(inner: Proc) -> None:
    unpub_vg = substrate.versioned_graph_iri(UNPUB_ID, 1)
    ret_vg = substrate.versioned_graph_iri(RETRACTED_ID, 1)

    async def go() -> None:
        c = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await c.sparql_update(
                f'INSERT DATA {{ GRAPH <{DRAFT_G}> {{ <{SECRET_DRAFT}> <{RDFS_LABEL}> "{MARK} draft" }} '
                f'GRAPH <{CHAT_G}> {{ <{SECRET_CHAT}> <{RDFS_LABEL}> "{MARK} chat draft" }} '
                f'GRAPH <{unpub_vg}> {{ <{SECRET_UNPUB}> <{RDFS_LABEL}> "{MARK} unpublished" }} '
                f'GRAPH <{ret_vg}> {{ <{SECRET_RETRACTED}> <{RDFS_LABEL}> "{MARK} retracted" }} '
                f'GRAPH <{substrate.ontology_graph_iri(RETRACTED_ID)}> {{ <{SECRET_ONTO}> <{RDFS_LABEL}> "{MARK} onto" }} '
                f'GRAPH <{substrate.meta_graph_iri(UNPUB_ID)}> {{ <{EX}meta> <{EX}desc> "{MARK} meta" }} }}'
            )
            ret_key = substrate.canonical_graph_iri(RETRACTED_ID)
            await substrate.promote_to_canonical(c, ret_key, ret_vg, ticket=_ticket())
            await substrate.retract_canonical(
                c, ret_key, invalidated_at="2026-06-04T00:00:00Z", ticket=_ticket()
            )
        finally:
            await c.aclose()

    asyncio.run(go())


def _q(c: TestClient, text: str, headers: dict | None = None):  # type: ignore[no-untyped-def]
    return c.post("/api/sparql", json={"query": text}, headers=_AUTH | (headers or {}))


def _wide_queries() -> list[str]:
    graphs = [
        DRAFT_G,
        CHAT_G,
        substrate.versioned_graph_iri(UNPUB_ID, 1),
        substrate.versioned_graph_iri(RETRACTED_ID, 1),
        substrate.ontology_graph_iri(RETRACTED_ID),
        substrate.meta_graph_iri(UNPUB_ID),
        "https://kumagallium.github.io/asterism/graph/records",
    ]
    out = [
        "SELECT * WHERE { ?s ?p ?o }",
        "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }",
        "SELECT DISTINCT ?g WHERE { GRAPH ?g {} }",
        f"SELECT * WHERE {{ ?s ?p ?o FILTER(CONTAINS(STR(?o), '{MARK[:5]}')) }}",
        f"SELECT * WHERE {{ GRAPH ?g {{ ?s ?p ?o FILTER(CONTAINS(STR(?o), '{MARK[:5]}')) }} }}",
        f"SELECT * WHERE {{ ?x ?y ?z . FILTER EXISTS {{ GRAPH ?g {{ ?s ?p ?o FILTER(CONTAINS(STR(?o), '{MARK[:5]}')) }} }} }}",
        f"SELECT * WHERE {{ {{ SELECT ?s WHERE {{ GRAPH ?g {{ ?s ?p ?o FILTER(CONTAINS(STR(?o), '{MARK[:5]}')) }} }} }} }}",
        "SELECT * WHERE { VALUES ?g { <" + "> <".join(graphs) + "> } GRAPH ?g { ?s ?p ?o } }",
        f'SELECT * WHERE {{ BIND(IRI(CONCAT("{DRAFT_G[:-9]}", "dddddddd")) AS ?g) GRAPH ?g {{ ?s ?p ?o }} }}',
        f"SELECT * WHERE {{ ?s (<{RDFS_LABEL}>|<{EX}name>)+ ?o }}",
        f"DESCRIBE <{SECRET_DRAFT}>",
        f"DESCRIBE ?s WHERE {{ GRAPH ?g {{ ?s <{RDFS_LABEL}> ?o }} }}",
        "CONSTRUCT { ?s ?p ?o } WHERE { GRAPH ?g { ?s ?p ?o } }",
        f"CONSTRUCT WHERE {{ ?s <{RDFS_LABEL}> ?o }}",
    ]
    out += [f"SELECT * WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}" for g in graphs]
    out += [f"ASK {{ GRAPH <{g}> {{ ?s ?p ?o }} }}" for g in graphs]
    out += [f"DESCRIBE <{s}>" for s in SECRETS]
    return out


def test_no_outer_door_returns_what_only_the_inner_store_holds(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    inner, outer = real_pair
    _did, _key, vg = _seed(tmp_path, inner, store="promoted")
    _seed_secrets(inner)
    # 知識の問い kq_a が実際に答えを返す作り物（根拠は、取り下げた知識の束の写しの文＝目印つき・C3）
    from tests.outer_equivalence import seed_knowledge

    async def _knowledge() -> None:
        c0 = OxigraphClient(OxigraphConfig(base_url=inner.url))
        try:
            await seed_knowledge(c0, inner.url, tmp_path / "registry", {})
        finally:
            await c0.aclose()

    asyncio.run(_knowledge())
    _write_themes(tmp_path / "registry")
    # 公開中の個体 PUB の「種類」を、取り下げたデータセットの ontology の語にしておく。内側の読み手なら
    # 束の表示名（E12）にその ontology の目印つきの名前が入る。外側の読み手では入らない。
    inner.update(f"INSERT DATA {{ GRAPH <{vg}> {{ <{PUB}> a <{SECRET_ONTO}> }} }}")
    settings = _settings(tmp_path, inner, outer)
    settings.api_token = "test-token"
    settings.expose_raw_sparql = True
    with TestClient(build_app(settings, start_watcher=False)) as c:
        _wait_outer_built(outer)
        # 外側が出来た姿の確認（公開中の物は読める）
        assert PUB in c.post("/api/sparql", json={"query": "SELECT ?s WHERE { ?s ?p ?o }"}, headers=_AUTH).text

        # 1. 戸口（鍵なし）と /api/sparql（鍵つき）: 広い問い
        door_hits = 0
        for text in _wide_queries():
            for r in (
                c.post("/outer/query", content=text, headers={"Content-Type": "application/sparql-query"}),
                _q(c, text),
            ):
                assert r.status_code in (200, 400), (text, r.status_code, r.text[:200])
                assert MARK not in r.text, (text, r.text[:300])
                door_hits += 1
        assert door_hits >= 2 * len(_wide_queries())

        # 2. /describe（HTML・Turtle）: 下書き・未公開の ID は 404。取り下げた ID は、上げた直後に作られた
        # 控えで 410（Step 5。理由の分かる答え）。どちらも目印を返さない
        for iri in SECRETS:
            for hdr in ({}, {"Accept": "text/turtle"}):
                r = c.get("/describe", params={"iri": iri}, headers=hdr)
                # SECRET_ONTO は公開中の PUB の「種類」として参照されている（公開データが言及する語）ので
                # 引ける（参照している行だけ）。目印つきの名前（取り下げた ontology の物）は出ない。
                want = 410 if iri == SECRET_RETRACTED else 404
                assert (r.status_code == want or iri == SECRET_ONTO) and MARK not in r.text, (iri, r.status_code)
        r = c.get("/describe", params={"iri": PUB}, headers={"Accept": "text/turtle"})
        assert r.status_code == 200

        # 3. 持ち帰りの束（正しい card つき。空の card の 400 で空振りしない）
        card = {"card_id": "card-1", "tool": "subject_facts", "params": {"iri": PUB}}
        bundles = 0
        for iri in [PUB, *SECRETS]:
            r = c.post(
                "/api/subjects/export",
                json={"subject": {"kind": "individual", "iri": iri}, "cards": [{**card, "params": {"iri": iri}}], "share": "full", "lang": "ja"},
                headers=_AUTH,
            )
            body = r.content
            if r.headers.get("content-type", "").startswith("application/zip"):
                bundles += 1
                with zipfile.ZipFile(io.BytesIO(body)) as zf:
                    body = b"".join(zf.read(n) for n in zf.namelist())
            else:
                assert r.status_code != 400 or iri != PUB, r.text[:300]  # PUB の束が 400 で空振りしていない
            assert MARK.encode() not in body, (iri, r.status_code)
        assert bundles >= 1  # 少なくとも PUB の束は実際に作られた
        # 外側が準備中なら、束は 503（内側の読み手へ落ちない）
        outer.update("DROP SILENT GRAPH <https://kumagallium.github.io/asterism/graph/outer-built>")
        r = c.post("/api/subjects/export", json={"subject": {"kind": "individual", "iri": PUB}, "cards": [card], "share": "full", "lang": "ja"}, headers=_AUTH)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "outer_store.not_ready"
        # 作り直して（出来た印を立て直して）、以降の確認を続ける。準備中のままだと、以降の確認が
        # 全部「準備中」で空振りする
        assert c.post("/api/outer/rebuild", headers=_AUTH).status_code == 200
        assert c.get("/health").json()["outer_store"] == "ok"

        # 4. 食い違いの検査（外側の中身と漏れ）
        rep = c.get("/api/outer/check", headers=_AUTH).json()
        assert rep["mismatch"] == 0 and rep["leaks"] == [] and rep["probe_hits"] == []

        # 5. MCP の全部の道具（読む道具。アプリ内 /mcp と同じ読み手）
        asyncio.run(_every_mcp_tool_is_clean(outer.url, tmp_path / "registry"))


def _write_themes(registry: Path) -> None:
    import json as _json

    from asterism import shared_vocab as sv

    t = sv._dir(registry) / "themes.json"
    t.parent.mkdir(parents=True, exist_ok=True)
    sel = {"kq_a": {"mode": "knowledge", "op": "factors", "target_slug": "thermal_conductivity", "direction": "lowers", "title": "熱伝導率を下げるものは"}}
    t.write_text(_json.dumps({"themes": [{"id": "t1", "selections": sel}]}), encoding="utf-8")


async def _every_mcp_tool_is_clean(outer_url: str, registry: Path) -> None:
    import os

    os.environ["CSV2RDF_REGISTRY_ROOT"] = str(registry)
    fastmcp = pytest.importorskip("fastmcp")
    from asterism_mcp.server import Settings, build_server

    from asterism_api.outer_door import DoorSettings, OuterDoor
    from asterism_api.outer_routes import reader_of

    door = OuterDoor(DoorSettings(outer_url=outer_url))
    try:
        server = build_server(Settings({"ASTERISM_EXPOSE_RAW_SPARQL": "1"}), store=reader_of(door))
        async with fastmcp.Client(server) as client:
            names = {t.name for t in await client.list_tools()}
            assert {
                "template_curve_fetch",
                "provenance_of",
                "schema_summary",
                "find_datasets",
                "answer_knowledge_question",
                "list_relations",
                "list_operations",
                "list_sources",
                "list_metrics",
                "sparql_query",
            } <= names

            async def call(name: str, args: dict) -> str:
                res = await client.call_tool(name, args, raise_on_error=False)
                return str(res.data) + str(res.content)

            calls: list[tuple[str, dict]] = [
                ("schema_summary", {}),
                ("find_datasets", {}),
                ("list_relations", {}),
                ("list_operations", {}),
                ("list_sources", {}),
                ("list_metrics", {}),
                ("answer_knowledge_question", {"tool_name": "kq_x"}),
            ]
            for s in SECRETS:
                calls.append(("template_curve_fetch", {"curve_iri": s}))
                calls.append(("provenance_of", {"iri": s}))
            for g in (
                DRAFT_G,
                CHAT_G,
                substrate.versioned_graph_iri(UNPUB_ID, 1),
                substrate.versioned_graph_iri(RETRACTED_ID, 1),
                substrate.ontology_graph_iri(RETRACTED_ID),
                substrate.meta_graph_iri(UNPUB_ID),
            ):
                calls.append(("schema_summary", {"graph": g}))
                calls.append(("sparql_query", {"query": f"SELECT * WHERE {{ GRAPH <{g}> {{ ?s ?p ?o }} }}"}))
                calls.append(("sparql_query", {"query": f"SELECT * FROM <{g}> WHERE {{ ?s ?p ?o }}"}))
                calls.append(("sparql_query", {"query": f"SELECT * FROM NAMED <{g}> WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}"}))
            for text in (
                f"SELECT * WHERE {{ ?s ?p ?o FILTER(CONTAINS(STR(?o), '{MARK[:5]}')) }}",
                "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }",
                f"SELECT * WHERE {{ BIND(IRI('{DRAFT_G}') AS ?g) GRAPH ?g {{ ?s ?p ?o }} }}",
                f"SELECT * WHERE {{ ?x ?y ?z FILTER EXISTS {{ GRAPH <{DRAFT_G}> {{ ?s ?p ?o }} }} }}",
            ):
                calls.append(("sparql_query", {"query": text}))
            for name, args in calls:
                out = await call(name, args)
                assert MARK not in out, (name, args, out[:300])
                assert "準備中" not in out, (name, "準備中で空振りしている")
            # 知識の問いは実際に答えを返し（found）、根拠は出ない（C3: 取り下げた写しの文は外側に無い）
            res = await client.call_tool("answer_knowledge_question", {"tool_name": "kq_a"}, raise_on_error=False)
            assert res.data is not None, res.content
            assert res.data["found"] is True and res.data["count"] == 1, res.data
            assert res.data["items"][0]["evidence"] == [] and MARK not in str(res.data)
    finally:
        await door.aclose()


def test_w2_known_violation_is_counted_not_hidden(
    tmp_path: Path, real_pair: tuple[Proc, Proc]
) -> None:
    """知っている違反 W2: 知識の束の写しの版の中の、未確認の印つきの主語。外側の版に在り、件数を数えて返す。"""
    inner, outer = real_pair
    _did, _key, vg = _seed(tmp_path, inner, store="promoted")
    inner.update(
        f'INSERT DATA {{ GRAPH <{vg}> {{ <{W2_SUBJECT}> <{KN_STATE}> "unverified" . <{W2_SUBJECT}> <{RDFS_LABEL}> "W2 line" }} }}'
    )
    settings = _settings(tmp_path, inner, outer)
    settings.api_token = "test-token"
    with TestClient(build_app(settings, start_watcher=False)) as c:
        _wait_outer_built(outer)
        rep = c.get("/api/outer/check", headers=_AUTH).json()
        assert rep["w2_unconfirmed_subjects"] == 1
