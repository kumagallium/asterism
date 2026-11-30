"""操作の目録（O0・``operation_catalog``・``operation_store``）。"""

from __future__ import annotations

from typing import Any

import pyoxigraph
import pytest

from asterism import operation_catalog as oc
from asterism import operation_store as ost
from asterism import relation_catalog, relation_store, substrate
from asterism.records_testing import testing_ticket as _testing_ticket

AT = "2026-11-30T00:00:00+00:00"


class _Store:
    """pyoxigraph の Store を OxigraphClient 風に包んだ偽のストア。"""

    def __init__(self) -> None:
        self.store = pyoxigraph.Store()
        self.updates = 0

    async def sparql_update(self, update: str) -> None:
        self.updates += 1
        self.store.update(update)

    async def sparql_select(self, query: str) -> dict:
        result = self.store.query(query, use_default_graph_as_union=True)
        names = [v.value for v in result.variables]
        bindings = []
        for solution in result:
            row: dict[str, Any] = {}
            for name in names:
                term = solution[name]
                if term is None:
                    continue
                kind = "uri" if isinstance(term, pyoxigraph.NamedNode) else "literal"
                row[name] = {"type": kind, "value": term.value}
            bindings.append(row)
        return {"results": {"bindings": bindings}}


class _Broken:
    async def sparql_select(self, query: str) -> dict:
        raise RuntimeError("store down")


# ---- コードの目録 -----------------------------------------------------------


def test_the_four_roads_are_the_rows() -> None:
    assert [o["name"] for o in oc.OPERATIONS] == [
        "source_list",
        "source_get",
        "source_knowledge",
        "source_add",
    ]
    assert oc.roles() == {
        "list": "source_list",
        "get": "source_get",
        "knowledge": "source_knowledge",
        "add": "source_add",
    }


def test_every_row_uses_the_closed_vocabularies() -> None:
    kinds = {k["name"] for k in oc.KINDS}
    for op in oc.OPERATIONS:
        assert ost.NAME_RE.match(op["name"])
        assert set(op["label"]) == set(op["sentence"]) == {"ja", "en"}
        assert op["direction"] in oc.DIRECTIONS
        assert op["target_server"] in oc.TARGET_SERVERS
        assert op["callers"] and set(op["callers"]) <= set(oc.CALLERS)
        assert op["builtin"] is True
        assert op["approval"] in oc.APPROVALS
        assert op["undo"] in oc.UNDOS
        used = set(op["input_kinds"]) | set(op["output_kinds"])
        used |= {a["kind"] for a in op["args"]} | {r["kind"] for r in op["returns"]}
        assert used <= kinds, op["name"]
        assert op["output_kinds"], op["name"]


def test_only_the_write_road_goes_home_and_cannot_be_undone() -> None:
    writes = [o for o in oc.OPERATIONS if o["direction"] == "write"]
    assert [o["name"] for o in writes] == ["source_add"]
    add = writes[0]
    assert add["target_server"] == "home" and add["callers"] == ["after_confirm"]
    assert add["approval"] == "pass" and add["undo"] == "none"
    for op in oc.OPERATIONS:
        if op["direction"] == "read":
            assert op["target_server"] == "source" and op["undo"] == "not_needed"
            assert op["approval"] == "each_time"


def test_no_server_or_tool_names_and_no_commands_in_the_catalog() -> None:
    # 相手は役で指す。Graphium の名前・起動コマンドの欄を目録に置かない。
    text = repr(oc.catalog_to_json()).lower()
    for word in ("graphium", "list_media", "add_material", "export_asterism", "command", "npx"):
        assert word not in text


def test_catalog_to_json_is_a_copy() -> None:
    oc.catalog_to_json()["operations"][0]["args"].clear()
    assert oc.OPERATIONS[0]["args"]


# ---- ストア -----------------------------------------------------------------


async def test_seed_then_read_round_trips() -> None:
    client = _Store()
    assert await ost.seed_builtin(client, at=AT) is True
    assert await ost.read_catalog(client) == oc.catalog_to_json()


async def test_seeding_is_idempotent() -> None:
    client = _Store()
    await ost.seed_builtin(client, at=AT)
    writes = client.updates
    assert await ost.seed_builtin(client, at="2026-12-01T00:00:00+00:00") is False
    assert client.updates == writes


async def test_a_changed_catalog_replaces_the_builtin_rows(monkeypatch) -> None:
    client = _Store()
    await ost.seed_builtin(client, at=AT)
    changed = oc.catalog_to_json()
    changed["operations"] = changed["operations"][:3]
    monkeypatch.setattr(oc, "catalog_to_json", lambda: changed)
    assert await ost.seed_builtin(client, at=AT) is True
    assert [o["name"] for o in (await ost.read_catalog(client))["operations"]] == [
        "source_list",
        "source_get",
        "source_knowledge",
    ]


async def test_the_two_catalogs_do_not_mix() -> None:
    client = _Store()
    await relation_store.seed_builtin(client, at=AT, ticket=_testing_ticket())
    before = await relation_store.read_catalog(client)
    await ost.seed_builtin(client, at=AT)
    assert await relation_store.read_catalog(client) == before == relation_catalog.catalog_to_json()
    assert await ost.read_catalog(client) == oc.catalog_to_json()
    assert substrate.OPERATION_CATALOG_GRAPH != substrate.RELATION_CATALOG_GRAPH
    # 関係の種まきをやり直しても、操作の目録は残る
    await relation_store.seed_builtin(client, at=AT, ticket=_testing_ticket())
    assert await ost.read_catalog(client) == oc.catalog_to_json()


def test_bad_names_and_special_fields_are_refused() -> None:
    with pytest.raises(ValueError):
        ost.catalog_triples({"operations": [{"name": "Bad-Name"}]})
    with pytest.raises(ValueError):
        ost.catalog_triples({"operations": [{"name": "ok", "iri": "http://e.test/x"}]})
    with pytest.raises(ValueError):
        ost.catalog_triples({"operations": [{"name": "ok", "value": "x", "builtin": True}]})


async def test_seed_rejects_a_bad_timestamp() -> None:
    with pytest.raises(ValueError):
        await ost.seed_builtin(_Store(), at="yesterday")


# ---- 読む口 -----------------------------------------------------------------


async def test_listing_reads_the_store() -> None:
    client = _Store()
    await ost.seed_builtin(client, at=AT)
    out = await ost.listing(client)
    assert out["source"] == "store"
    assert {k: out[k] for k in ("operations", "kinds")} == oc.catalog_to_json()


@pytest.mark.parametrize("client", [None, _Store(), _Broken()])
async def test_listing_falls_back_to_code(client) -> None:
    out = await ost.listing(client)
    assert out["source"] == "code"
    assert out["operations"] == oc.catalog_to_json()["operations"]


async def test_a_malformed_read_back_falls_back_to_code(monkeypatch) -> None:
    async def bad(client: Any) -> dict:
        return {"operations": [{"label": "no name"}], "kinds": []}

    monkeypatch.setattr(ost, "read_catalog", bad)
    assert (await ost.listing(_Store()))["source"] == "code"


async def test_a_partly_seeded_store_falls_back_to_code(monkeypatch) -> None:
    client = _Store()
    partial = oc.catalog_to_json()
    partial["operations"] = partial["operations"][:2]
    nt = ost.catalog_triples(partial, at=AT).serialize(format="nt")
    await client.sparql_update(f"INSERT DATA {{ GRAPH <{ost.CATALOG_GRAPH}> {{\n{nt}\n}} }}")
    out = await ost.listing(client)
    assert out["source"] == "code" and len(out["operations"]) == 4


def test_every_entry_is_builtin() -> None:
    cat = oc.catalog_to_json()
    assert all(e["builtin"] is True for e in cat["operations"] + cat["kinds"])


async def test_reseeding_drops_old_child_nodes_even_without_the_builtin_field(monkeypatch) -> None:
    # 行の builtin の欄が無くても、種まきの置き換えで古い子の節（引数）が残らない
    def strip(cat: dict) -> dict:
        for section in ("operations", "kinds"):
            for e in cat[section]:
                e.pop("builtin", None)
        return cat

    full = oc.catalog_to_json
    monkeypatch.setattr(oc, "catalog_to_json", lambda: strip(full()))
    client = _Store()
    await ost.seed_builtin(client, at=AT)

    def fewer() -> dict:
        cat = strip(full())
        cat["operations"][0]["args"] = cat["operations"][0]["args"][:1]
        return cat

    monkeypatch.setattr(oc, "catalog_to_json", fewer)
    assert await ost.seed_builtin(client, at=AT) is True
    assert len((await ost.read_catalog(client))["operations"][0]["args"]) == 1
    assert await ost.seed_builtin(client, at=AT) is False
