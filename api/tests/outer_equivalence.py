# ruff: noqa: E501
"""付け替えの前と後で、外側の口の答えが同じかを比べる道具（契約 §2.6）。

同じ作り物（公開中のデータセット 2 つ・語彙・ontology）を、前のコード（#881 の枝）と後のコードに
それぞれ作り、外側の口（``/api/sparql``・``/describe``・MCP の読む道具・持ち帰りの束）に同じ問いを
投げて、答えを正規化して JSON に書く。比べるのは ``api/tests/test_outer_equivalence.py``。

使い方（それぞれの worktree の venv で、このファイルのパスを渡して走らせる。**前の枝は読むだけ・
書き換えない**）::

    <前の枝>/api/.venv/bin/python <このファイル> --out old.json --inner <内側の URL> --work <作業の場所>
    <後の枝>/api/.venv/bin/python <このファイル> --out new.json --inner <内側の URL> \\
        --outer <外側の URL> --work <作業の場所>

``--outer`` を付けると「後」の形（アプリが外側を作り、外側の口が戸口越しに読む）、付けないと「前」。
どちらも内側の Oxigraph は本物（呼び手が起こす）。外側の Oxigraph も本物。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import re
import time
import zipfile
from pathlib import Path
from typing import Any

EX = "https://example.org/eq/"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
TOKEN = "eq-token"
AUTH = {"X-Asterism-Token": TOKEN}


def _ticket():  # type: ignore[no-untyped-def]
    from asterism import record_ticket as rt

    return rt.RecordTicket(kind=rt.TICKET_MACHINE, entry=rt.ENTRY_TEST)


async def seed(inner_url: str, registry_root: Path) -> dict[str, str]:
    """内側に作り物を置く。公開中 2 つ（A・B）。"""
    from asterism import substrate
    from asterism.oxigraph_client import OxigraphClient, OxigraphConfig

    from asterism_api import registry

    ids: dict[str, str] = {}
    c = OxigraphClient(OxigraphConfig(base_url=inner_url))
    try:
        for tag, n in (("alpha", 3), ("beta", 2)):
            did = registry.save_dataset(
                registry_root,
                tag,
                {
                    "diagram.md": "classDiagram\n  class Sample",
                    "model.yaml": "- Sample:",
                    "mie.yaml": "schema_info:\n  title: x",
                    "mapping.rml.ttl": "",
                },
                complete=True,
                warnings=[],
                traps=[],
                exit_code=0,
                created_at="2026-06-03T00:00:00+00:00",
            )["id"]
            ids[tag] = did
            key = substrate.canonical_graph_iri(did)
            vg = substrate.versioned_graph_iri(did, 1)
            body = []
            for i in range(n):
                s = f"{EX}{tag}/sample/{i}"
                body.append(f'<{s}> a <{EX}Sample> ; <{RDFS}label> "{tag} sample {i}" ; <{EX}value> {i * 1.5} ; <{EX}ofDataset> "{tag}" .')
            await c.sparql_update(f"INSERT DATA {{ GRAPH <{vg}> {{ {' '.join(body)} }} }}")
            await c.sparql_update(
                f"INSERT DATA {{ GRAPH <{substrate.ontology_graph_iri(did)}> {{ "
                f'<{EX}Sample> <{RDFS}label> "Sample ({tag})" . <{EX}value> <{RDFS}label> "value" }} }}'
            )
            await substrate.promote_to_canonical(c, key, vg, ticket=_ticket())
            registry.mark_promoted(
                registry_root,
                did,
                triples_promoted=n * 4,
                alignment={},
                promoted_at="2026-06-03T01:00:00+00:00",
                canonical_graph=key,
                live_graph=vg,
            )
        await c.sparql_update(
            f'INSERT DATA {{ GRAPH <{substrate.SHARED_VOCAB_GRAPH}> {{ <{EX}term/a> <{RDFS}label> "shared term a" . <{EX}term/b> <{RDFS}label> "shared term b" }} }}'
        )
        await seed_knowledge(c, inner_url, registry_root, ids)
    finally:
        await c.aclose()
    return ids


CLAIM = "https://example.org/eq/claim/1"
KN = "https://kumagallium.github.io/asterism/vocab/knowledge#"


async def seed_knowledge(c, inner_url: str, registry_root: Path, ids: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    """知識の問い ``kq_a`` が実際に答えを返す作り物。確定した線 1 本（粒界散乱が熱伝導率を下げる）と、
    その根拠が、**取り下げた知識の束の写し**の文（目印つき）を指す（C3: 外側の口では出ない）。"""
    import json as _json

    from asterism import shared_vocab as sv
    from asterism import substrate as sub
    from asterism.crosswalk_runtime import assert_alignment
    from asterism.records_testing import testing_ticket

    from asterism_api import registry

    T = sv.term_iri
    for slug, kind, label in (
        ("thermal_conductivity", "Property", "熱伝導率"),
        ("grain_boundary_scattering", "Class", "粒界散乱"),
    ):
        typ = "http://www.w3.org/1999/02/22-rdf-syntax-ns#Property" if kind == "Property" else RDFS + "Class"
        await c.sparql_update(
            f'INSERT DATA {{ GRAPH <{sub.SHARED_VOCAB_GRAPH}> {{ <{T(slug)}> a <{typ}> ; <{RDFS}label> "{label}"@ja }} }}'
        )
    # 取り下げた知識の束の写し（根拠の文を持つ）
    did = registry.save_dataset(
        registry_root,
        "knowledge-copy",
        {"diagram.md": "classDiagram\n  class Claim", "model.yaml": "- Claim:", "mie.yaml": "schema_info:\n  title: x", "mapping.rml.ttl": ""},
        complete=True, warnings=[], traps=[], exit_code=0, created_at="2026-06-03T00:00:00+00:00",
    )["id"]
    ids["knowledge"] = did
    key = sub.canonical_graph_iri(did)
    vg = sub.versioned_graph_iri(did, 1)
    await c.sparql_update(
        f'INSERT DATA {{ GRAPH <{vg}> {{ <{CLAIM}> a <{KN}Claim> ; <{RDFS}label> "LEAKMARK claim text about grain boundaries" }} }}'
    )
    await sub.promote_to_canonical(c, key, vg, ticket=testing_ticket())
    registry.mark_promoted(
        registry_root, did, triples_promoted=2, alignment={}, promoted_at="2026-06-03T01:00:00+00:00",
        canonical_graph=key, live_graph=vg,
    )
    mp = registry_root / did / "meta.json"
    meta = _json.loads(mp.read_text())
    meta.update({"source_kind": "json", "knowledge_source": {"title": "取り下げた写し"}, "status": "retracted"})
    mp.write_text(_json.dumps(meta))
    await sub.retract_canonical(c, key, invalidated_at="2026-06-04T00:00:00Z", ticket=testing_ticket())
    await assert_alignment(
        c, T("grain_boundary_scattering"), T("thermal_conductivity"), "lowers",
        at="2026-10-20T00:00:00+00:00", drafted_by="human", batch="b1", reason="粒が細かいほど",
        evidence=[CLAIM], ticket=testing_ticket(),
    )


def _settings(work: Path, inner: str, outer: str | None):  # type: ignore[no-untyped-def]
    from asterism_api.main import Settings

    env = {
        "CSV2RDF_DROP_ROOT": str(work / "csv"),
        "CSV2RDF_RDF_ROOT": str(work / "rdf"),
        "CSV2RDF_ERROR_ROOT": str(work / "errors"),
        "CSV2RDF_JOBS_LOG": str(work / "jobs.jsonl"),
        "CSV2RDF_REGISTRY_ROOT": str(work / "registry"),
        "CSV2RDF_OXIGRAPH_URL": inner,
        "CSV2RDF_SETTLE_S": "0.0",
        "ASTERISM_EXPOSE_RAW_SPARQL": "1",
        "ASTERISM_API_TOKEN": TOKEN,
    }
    if outer:
        env["ASTERISM_OUTER_STORE_URL"] = outer
    return Settings(env)


def _norm_bindings(data: dict[str, Any]) -> Any:
    if "boolean" in data:
        return {"boolean": data["boolean"]}
    rows = []
    for b in data.get("results", {}).get("bindings", []):
        rows.append(sorted((k, v.get("type"), v.get("value"), v.get("datatype", "")) for k, v in b.items()))
    return sorted(rows)


def _norm_turtle(text: str) -> list[str]:
    lines = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("@prefix") or ln.startswith("PREFIX"):
            continue
        lines.append(ln)
    return sorted(set(lines))


def queries(ids: dict[str, str]) -> list[str]:
    a = f"{EX}alpha/sample/0"
    return [
        "SELECT ?s ?l WHERE { ?s <" + RDFS + "label> ?l } ORDER BY ?s",
        f"SELECT ?s WHERE {{ ?s a <{EX}Sample> }} ORDER BY ?s",
        f"SELECT (COUNT(*) AS ?n) WHERE {{ ?s a <{EX}Sample> }}",
        f"SELECT ?s ?v WHERE {{ ?s <{EX}value> ?v FILTER(?v > 1) }} ORDER BY ?v",
        f"ASK {{ <{a}> ?p ?o }}",
        f"ASK {{ <{EX}nope> ?p ?o }}",
        f"SELECT ?p ?o WHERE {{ <{a}> ?p ?o }} ORDER BY ?p ?o",
        f"SELECT ?g (COUNT(*) AS ?n) WHERE {{ GRAPH ?g {{ ?s a <{EX}Sample> }} }} GROUP BY ?g ORDER BY ?g",
        "SELECT ?s ?l WHERE { GRAPH <https://kumagallium.github.io/asterism/graph/vocab/shared> { ?s <" + RDFS + "label> ?l } } ORDER BY ?s",
        f"SELECT ?s ?l WHERE {{ GRAPH <https://kumagallium.github.io/asterism/graph/ontology/{ids['alpha']}> {{ ?s <{RDFS}label> ?l }} }} ORDER BY ?s",
        f"CONSTRUCT {{ <{a}> ?p ?o }} WHERE {{ <{a}> ?p ?o }}",
        f"DESCRIBE <{a}>",
        f"SELECT ?s WHERE {{ {{ SELECT ?s WHERE {{ ?s a <{EX}Sample> }} LIMIT 2 }} }} ORDER BY ?s",
        f"SELECT ?s WHERE {{ ?s a <{EX}Sample> FILTER EXISTS {{ ?s <{EX}value> ?v }} }} ORDER BY ?s",
        f"SELECT ?s WHERE {{ VALUES ?s {{ <{a}> <{EX}beta/sample/1> }} ?s a <{EX}Sample> }} ORDER BY ?s",
    ]


async def collect(work: Path, inner: str, outer: str | None, ids: dict[str, str]) -> dict[str, Any]:
    from asterism.oxigraph_client import OxigraphClient, OxigraphConfig
    from fastapi.testclient import TestClient

    from asterism_api.main import build_app

    out: dict[str, Any] = {"sparql": {}, "describe": {}, "mcp": {}, "export": {}, "mie": {}}
    # togomcp の説明ファイル（登録簿の MIE を togomcp 向けに写す）。付け替えの前後で同じ形
    from asterism_api import togomcp_sync

    mie = (
        "schema_info:\n  title: x\nsparql_query_examples:\n"
        "  - title: plain\n    query: |\n      SELECT ?s WHERE { ?s a ?t } LIMIT 5\n"
        "  - title: author-scoped\n    query: |\n"
        "      SELECT ?s FROM <https://example.com/other> WHERE { ?s a ?t } LIMIT 5\n"
    )
    out["mie"]["projected"] = togomcp_sync.project_mie(
        mie,
        endpoint_url="http://oxigraph:7878/query",
        live_graph="https://kumagallium.github.io/asterism/graph/canonical/dataset-aaaaaaaa/v3",
    )
    app = build_app(_settings(work, inner, outer), start_watcher=False)
    a = f"{EX}alpha/sample/0"

    def run_http() -> None:
        with TestClient(app, headers=AUTH) as c:
            if outer:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    if c.get("/health").json().get("outer_store") == "ok":
                        break
                    time.sleep(0.3)
                else:
                    raise RuntimeError("outer store was not built")
            for q in queries(ids):
                r = c.post("/api/sparql", json={"query": q})
                if r.status_code != 200:
                    out["sparql"][q] = {"status": r.status_code}
                    continue
                ctype = r.headers.get("content-type", "")
                if "json" in ctype:
                    out["sparql"][q] = _norm_bindings(r.json())
                else:
                    out["sparql"][q] = _norm_turtle(r.text)
            for iri in (a, f"{EX}beta/sample/1", f"{EX}nope"):
                r = c.get("/describe", params={"iri": iri}, headers={"Accept": "text/turtle"})
                out["describe"][iri] = {"status": r.status_code, "body": _norm_turtle(r.text) if r.status_code == 200 else None}
                h = c.get("/describe", params={"iri": iri})
                out["describe"][iri + "#html"] = {
                    "status": h.status_code,
                    "has_label": "sample" in h.text,
                }
            r = c.post(
                "/api/subjects/export",
                json={
                    "subject": {"kind": "individual", "iri": a},
                    "cards": [{"card_id": "card-1", "tool": "subject_facts", "params": {"iri": a}}],
                    "share": "full",
                    "lang": "ja",
                },
            )
            if r.headers.get("content-type", "").startswith("application/zip"):
                with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                    names = sorted(zf.namelist())
                    facts = {}
                    for n in names:
                        if n.startswith("facts/"):
                            facts[n] = sorted(
                                ln.strip() for ln in zf.read(n).decode().splitlines() if ln.strip()
                            )
                    out["export"] = {"status": 200, "names": names, "facts": facts}
            else:
                out["export"] = {"status": r.status_code}

    await asyncio.to_thread(run_http)

    # MCP の読む道具（同じ読み手＝前は内側のクライアント・後は外側の戸口と同じ読み手）
    import fastmcp

    # 知識の問い（kq_a）を持つテーマ。実際に知識の問いを走らせる（空の答えでも found の形で比べる）
    from asterism import shared_vocab as sv
    from asterism_mcp.server import Settings as McpSettings
    from asterism_mcp.server import build_server

    themes = sv._dir(work / "registry") / "themes.json"
    themes.parent.mkdir(parents=True, exist_ok=True)
    sel = {
        "kq_a": {
            "mode": "knowledge",
            "op": "factors",
            "target_slug": "thermal_conductivity",
            "direction": "lowers",
            "title": "熱伝導率を下げるものは",
        }
    }
    themes.write_text(json.dumps({"themes": [{"id": "t1", "selections": sel}]}), encoding="utf-8")
    env = {"ASTERISM_EXPOSE_RAW_SPARQL": "1", "CSV2RDF_REGISTRY_ROOT": str(work / "registry")}
    mcp_settings = McpSettings(env)
    door = None
    if outer:
        from asterism_api.outer_door import DoorSettings, OuterDoor
        from asterism_api.outer_routes import reader_of

        door = OuterDoor(DoorSettings(outer_url=outer))
        server = build_server(mcp_settings, store=reader_of(door))
    else:
        client = OxigraphClient(OxigraphConfig(base_url=inner))
        server = build_server(mcp_settings, oxigraph_client=client)  # type: ignore[call-arg]
    import os

    os.environ["CSV2RDF_REGISTRY_ROOT"] = str(work / "registry")
    try:
        async with fastmcp.Client(server) as cl:
            tools = sorted(t.name for t in await cl.list_tools())
            out["mcp"]["tools"] = tools
            calls: list[tuple[str, dict]] = [
                ("schema_summary", {}),
                ("schema_summary", {"graph": f"https://kumagallium.github.io/asterism/graph/canonical/{ids['alpha']}/v1"}),
                ("provenance_of", {"iri": a}),
                ("provenance_of", {"iri": f"{EX}nope"}),
                ("template_curve_fetch", {"curve_iri": f"{EX}nope"}),
                ("list_relations", {}),
                ("list_operations", {}),
                ("list_sources", {}),
                ("list_metrics", {}),
                ("answer_knowledge_question", {"tool_name": "kq_none"}),
                ("answer_knowledge_question", {"tool_name": "kq_a"}),
                ("sparql_query", {"query": f"SELECT ?s WHERE {{ ?s a <{EX}Sample> }} ORDER BY ?s"}),
                ("sparql_query", {"query": f"SELECT ?s ?l WHERE {{ GRAPH <https://kumagallium.github.io/asterism/graph/ontology/{ids['alpha']}> {{ ?s <{RDFS}label> ?l }} }} ORDER BY ?s"}),
                ("find_datasets", {}),
            ]
            for name, args in calls:
                res = await cl.call_tool(name, args, raise_on_error=False)
                data = res.data
                out["mcp"][f"{name} {json.dumps(args, sort_keys=True)}"] = _scrub(data if data is not None else str(res.content))
    finally:
        if door is not None:
            await door.aclose()
    return out


_VOLATILE = re.compile(r"\d{4}-\d{2}-\d{2}T[\d:.+Z-]+")


def _scrub(v: Any) -> Any:
    """時刻など、走るたびに変わる物を落とす。"""
    if isinstance(v, dict):
        return {k: _scrub(x) for k, x in sorted(v.items()) if k not in ("generated_at", "created_at")}
    if isinstance(v, list):
        return [_scrub(x) for x in v]
    if isinstance(v, str):
        return _VOLATILE.sub("<time>", v)
    return v


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--inner", required=True)
    p.add_argument("--outer")
    p.add_argument("--work", required=True)
    args = p.parse_args()
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)

    async def go() -> dict[str, Any]:
        ids = await seed(args.inner, work / "registry")
        res = await collect(work, args.inner, args.outer, ids)
        # 作り物の ID は走るたびに違う: 答えの中の ID を、順番の名前に置き換える
        text = json.dumps(res, ensure_ascii=False, sort_keys=True)
        for tag, did in ids.items():
            text = text.replace(did, f"<{tag}-id>")
        return json.loads(text)  # type: ignore[no-any-return]

    result = asyncio.run(go())
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
